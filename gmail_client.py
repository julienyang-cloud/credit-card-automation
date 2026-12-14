import base64
import email.utils
import os
import re
import sys
from html.parser import HTMLParser
from datetime import datetime, timedelta

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

import config


def _is_interactive():
    """排程執行（pythonw）時不開瀏覽器等使用者授權，避免卡住。

    也可用環境變數 CREDIT_CARD_UNATTENDED=1 強制非互動。
    """
    if os.environ.get('CREDIT_CARD_UNATTENDED') == '1':
        return False
    return sys.stdout is not None


def _save_credentials(creds):
    """以 JSON 儲存授權（不用 pickle，避免反序列化風險）。"""
    os.makedirs(os.path.dirname(config.TOKEN_FILE), exist_ok=True)
    with open(config.TOKEN_FILE, 'w', encoding='utf-8') as f:
        f.write(creds.to_json())
    try:
        os.chmod(config.TOKEN_FILE, 0o600)
    except OSError:
        pass


def get_gmail_service():
    creds = None
    if os.path.exists(config.TOKEN_FILE):
        try:
            creds = Credentials.from_authorized_user_file(
                config.TOKEN_FILE, config.SCOPES)
        except (ValueError, OSError) as e:
            print(f'token 檔無法讀取（{e}），將重新授權。')

    if creds and creds.valid:
        return build('gmail', 'v1', credentials=creds)

    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
        except RefreshError as e:
            raise RuntimeError(
                'Gmail 授權已失效（refresh token 過期或被撤銷）。\n'
                '請開一個有主控台的視窗，手動執行一次：\n'
                '    venv\\Scripts\\python.exe run_monthly.py --force\n'
                f'原始錯誤：{e}') from e
        _save_credentials(creds)
        return build('gmail', 'v1', credentials=creds)

    if not _is_interactive():
        raise RuntimeError(
            '找不到可用的 Gmail 授權，且目前是非互動執行（排程）。\n'
            '請先手動執行一次 run_now.bat，在瀏覽器完成授權後再讓排程接手。')

    flow = InstalledAppFlow.from_client_secrets_file(
        config.CREDENTIALS_FILE, config.SCOPES)
    creds = flow.run_local_server(port=0)
    _save_credentials(creds)
    return build('gmail', 'v1', credentials=creds)

def get_all_attachments(parts, attachments, _depth=0):
    """遞迴收集 PDF 附件（副檔名不分大小寫，例如 .PDF）。"""
    if _depth > getattr(config, 'MAX_MIME_DEPTH', 20):
        return
    for part in parts:
        if 'parts' in part:
            get_all_attachments(part['parts'], attachments, _depth + 1)
        elif part.get('filename') and part['filename'].lower().endswith('.pdf'):
            attachments.append(part)


# 非帳單的附件關鍵字（例如台新同時寄「繳款單」）
NON_STATEMENT_HINTS = ('slip', 'payment', '繳款', 'terms', '注意事項')


def choose_statement(attachments):
    """在多個 PDF 中挑出帳單本體：先排除繳款單等，再取檔案最小的。"""
    if not attachments:
        return None
    candidates = [a for a in attachments
                  if not any(h in a['filename'].lower()
                             for h in NON_STATEMENT_HINTS)]
    pool = candidates or attachments
    return min(pool, key=lambda a: int(a.get('body', {}).get('size', 0)))

class _HTMLToText(HTMLParser):
    """將 HTML 轉為純文字（僅用標準庫，不需要額外套件）。"""

    # 這些標籤結束後應該換行
    BLOCK_TAGS = {
        'p', 'div', 'br', 'tr', 'table', 'ul', 'ol', 'li', 'h1', 'h2',
        'h3', 'h4', 'h5', 'h6', 'section', 'article', 'header', 'footer',
        'blockquote', 'pre', 'hr',
    }
    SKIP_TAGS = {'script', 'style', 'head', 'title'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.chunks = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP_TAGS:
            self._skip_depth += 1
        elif tag in self.BLOCK_TAGS:
            self.chunks.append('\n')
        elif tag in ('td', 'th'):
            self.chunks.append(' ')

    def handle_endtag(self, tag):
        if tag in self.SKIP_TAGS:
            if self._skip_depth > 0:
                self._skip_depth -= 1
        elif tag in self.BLOCK_TAGS:
            self.chunks.append('\n')

    def handle_data(self, data):
        if self._skip_depth == 0 and data:
            self.chunks.append(data)

    def get_text(self):
        raw = ''.join(self.chunks)
        # 壓縮空白但保留換行結構
        lines = []
        for line in raw.splitlines():
            line = re.sub(r'[ \t\u00a0\u3000]+', ' ', line).strip()
            if line:
                lines.append(line)
        return '\n'.join(lines)


def html_to_text(html):
    """HTML -> 純文字。"""
    parser = _HTMLToText()
    parser.feed(html)
    parser.close()
    return parser.get_text()


def _get_part_data(service, message_id, part):
    """取得 part 的內容；大型內文只有 attachmentId，需要另外下載。"""
    body = part.get('body', {})
    data = body.get('data')
    if data:
        return base64.urlsafe_b64decode(data).decode('utf-8', errors='replace')

    att_id = body.get('attachmentId')
    if att_id and service and message_id:
        fetched = service.users().messages().attachments().get(
            userId='me', messageId=message_id, id=att_id).execute()
        return base64.urlsafe_b64decode(fetched['data']).decode('utf-8', errors='replace')
    return ''


def _collect_parts(payload, mime_type, found, _depth=0):
    """遞迴收集指定 mimeType 的所有 part。"""
    if _depth > getattr(config, 'MAX_MIME_DEPTH', 20):
        return found
    if payload.get('mimeType') == mime_type:
        found.append(payload)
    for child in payload.get('parts', []) or []:
        _collect_parts(child, mime_type, found, _depth + 1)
    return found


def get_email_body(payload, service=None, message_id=None):
    """取得郵件內文。

    優先使用 text/plain；若不存在（例如國泰只有 HTML），
    則改用 text/html 並轉為純文字。
    """
    plain_parts = _collect_parts(payload, 'text/plain', [])
    if plain_parts:
        text = ''.join(_get_part_data(service, message_id, p) for p in plain_parts)
        if text.strip():
            return text

    html_parts = _collect_parts(payload, 'text/html', [])
    html = ''.join(_get_part_data(service, message_id, p) for p in html_parts)
    if html.strip():
        return html_to_text(html)

    return ''

def _shift(date_str, days):
    """日期加減天數，格式 YYYY/MM/DD。"""
    day = datetime.strptime(date_str, '%Y/%m/%d') + timedelta(days=days)
    return day.strftime('%Y/%m/%d')


# 附件檔名來自信件內容，不可直接當路徑用
_UNSAFE_FILENAME = re.compile(r'[^\w.\- ()]+')


def _safe_filename(filename, fallback='statement.pdf'):
    """只取檔名本身，濾掉路徑與特殊字元，避免寫到 downloads 之外。"""
    name = os.path.basename(str(filename).replace('\\', '/'))
    name = _UNSAFE_FILENAME.sub('_', name).strip(' .')
    if not name.lower().endswith('.pdf'):
        return fallback
    return name[:120] or fallback


def _header_value(payload, name):
    """取得第一個同名標頭（不分大小寫），沒有回傳 ''。"""
    for header in payload.get('headers', []) or []:
        if str(header.get('name', '')).lower() == name.lower():
            return str(header.get('value', ''))
    return ''


def _sender_matches(payload, expected_sender):
    """From 標頭的地址必須與設定寄件者完全相同（忽略顯示名稱與大小寫）。"""
    addresses = [addr.strip().lower()
                 for _name, addr in email.utils.getaddresses(
                     [_header_value(payload, 'From')]) if addr]
    return expected_sender.strip().lower() in addresses


# 傳輸層驗證通過的 token（dkim=pass / spf=pass / dmarc=pass）
_TRANSPORT_PASS = re.compile(r'\b(?:dkim|spf|dmarc)=pass\b', re.IGNORECASE)
_TRANSPORT_ANY = re.compile(r'\b(?:dkim|spf|dmarc)=(?:pass|fail|neutral|softfail|none|temperror|permerror)\b',
                            re.IGNORECASE)


def _transport_authenticated(payload):
    """依 Authentication-Results 判断傳輸層驗證結果。

    回傳 True（任一 pass）/ False（有結果但無一 pass）/ None（標頭不存在，無法判斷）。
    """
    header = _header_value(payload, 'Authentication-Results')
    if not header:
        return None
    if _TRANSPORT_PASS.search(header):
        return True
    return False if _TRANSPORT_ANY.search(header) else None


def _is_verified_statement(msg, expected_sender):
    """信件通過寄件者驗證才採用：From 精確匹配，且傳輸層驗證未全軍覆沒。

    Authentication-Results 不存在時僅以 From 精確匹配把關並記錄警告，
    避免誤殺 Gmail 未附此標頭的正常銀行信件；但顯示名稱偽冒一律不過。
    """
    payload = msg.get('payload', {}) or {}
    if not _sender_matches(payload, expected_sender):
        return False
    transport = _transport_authenticated(payload)
    if transport is False:
        return False
    if transport is None:
        print(f'警告：信件無 Authentication-Results 標頭，僅以 From 精確匹配採用（{expected_sender}）。')
    return True


def download_latest_statement(service, bank_name):
    """回傳 dict：found（有無信件）、pdf_path（無附件時為 None）、body（郵件內文）。"""
    start_date = config.STATEMENT_START
    end_date = config.STATEMENT_END
    bank_config = config.BANK_CONFIG[bank_name]
    sender = bank_config['sender']
    keyword = bank_config.get('subject', '信用卡').replace(' ', '')

    # 樂天、富邦的帳單信沒有附件，加了 has:attachment 反而找不到信。
    # Gmail 的 after:/before: 都不含當日，所以各放寬一天，
    # 讓區間真正涵蓋「前月 22 日 ~ 本月 21 日」。
    query = f"from:{sender} {keyword}"
    if bank_config.get('has_attachment', True):
        query += " has:attachment"
    query += (f" after:{_shift(start_date, -1)}"
              f" before:{_shift(end_date, 1)}")
    print(f"[{bank_name}] 搜尋區間 {start_date} ~ {end_date}")
    print(f"[{bank_name}] 搜尋指令: {query}")
    
    results = service.users().messages().list(userId='me', q=query).execute()
    messages = results.get('messages', [])
    if not messages:
        return {'found': False, 'pdf_path': None, 'body': ''}

    # 依寄達時間由新到舊逐封驗證，取第一封通過寄件者驗證的信件；
    # 搜尋結果的排序不保證，偽冒信（顯示名稱仿冒、DKIM/SPF 全失敗）一律略過。
    def _internal_date(item):
        try:
            return int(item.get('internalDate') or 0)
        except (TypeError, ValueError):
            return 0

    msg = None
    rejected = 0
    for candidate in sorted(messages, key=_internal_date, reverse=True)[:10]:
        fetched = service.users().messages().get(
            userId='me', id=candidate['id'], format='full').execute()
        if _is_verified_statement(fetched, sender):
            msg = fetched
            selected_id = candidate['id']
            break
        rejected += 1
        print(f"[{bank_name}] 略過未通過寄件者驗證的信件 id={candidate['id']}")
    if msg is None:
        print(f"[{bank_name}] 區間內 {len(messages)} 封信皆未通過寄件者驗證，拒絕採用。")
        return {'found': False, 'pdf_path': None, 'body': ''}

    # 獲取郵件內文（沒有 text/plain 時會自動改用 HTML）
    body = get_email_body(msg['payload'], service=service, message_id=selected_id)

    attachments = []
    if 'parts' in msg['payload']:
        get_all_attachments(msg['payload']['parts'], attachments)

    best_attachment = choose_statement(attachments)
    if best_attachment is None:
        return {'found': True, 'pdf_path': None, 'body': body}

    # 附件大小與格式檢查：標示大小已超限、或下載內容非 PDF，一律拒絕落地
    max_bytes = getattr(config, 'MAX_ATTACHMENT_BYTES', 20 * 1024 * 1024)
    declared_size = int(best_attachment.get('body', {}).get('size', 0) or 0)
    if declared_size > max_bytes:
        print(f"[{bank_name}] 附件標示大小 {declared_size} 超過上限 {max_bytes}，拒絕下載。")
        return {'found': True, 'pdf_path': None, 'body': body}

    att_id = best_attachment['body']['attachmentId']
    file_data = service.users().messages().attachments().get(userId='me', messageId=selected_id, id=att_id).execute()
    data = base64.urlsafe_b64decode(file_data['data'])
    if len(data) > max_bytes:
        print(f"[{bank_name}] 附件實際大小 {len(data)} 超過上限 {max_bytes}，拒絕儲存。")
        return {'found': True, 'pdf_path': None, 'body': body}
    if b'%PDF-' not in data[:1024]:
        print(f"[{bank_name}] 附件內容不是 PDF（缺少 %PDF- 標頭），拒絕儲存。")
        return {'found': True, 'pdf_path': None, 'body': body}

    safe_name = _safe_filename(best_attachment['filename'])
    file_path = os.path.join(config.DOWNLOAD_DIR, safe_name)
    with open(file_path, 'wb') as f:
        f.write(data)
    print(f"[{bank_name}] 已成功下載: {safe_name}")
    return {'found': True, 'pdf_path': file_path, 'body': body}
