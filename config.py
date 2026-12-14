"""設定：路徑、銀行清單、帳單區間。

銀行清單與試算表名稱放在 banks.json（不進版控）。
第一次使用請複製 banks.example.json 為 banks.json，填入自己的銀行與試算表。

憑證一律放在 secrets\\（已列入 .gitignore）：
  credentials.json     Google OAuth 用戶端憑證
  token.json           授權後的 refresh token（第一次執行時自動產生）
  service_account.json 服務帳戶金鑰（寫入 Google Sheet 用）
"""
import datetime
import json
import os

# 路徑一律由本檔位置推算，整個資料夾搬移後仍可運作
BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# --------------------------------------------------------------------------
# Google API
# --------------------------------------------------------------------------
SCOPES = [
    'https://www.googleapis.com/auth/gmail.readonly',
    'https://www.googleapis.com/auth/spreadsheets',
]

def _env_override_allowed():
    """是否允許用環境變數覆寫路徑/Tesseract。

    排程（無人值守）執行時，任何使用者層級環境變數都可能被預先植入；
    因此覆寫必須額外顯式設定 CREDIT_CARD_ALLOW_ENV_OVERRIDES=1 才生效，
    預設一律忽略，改用本目錄下的預設路徑。
    """
    return os.environ.get('CREDIT_CARD_ALLOW_ENV_OVERRIDES') == '1'


def _env_path(name):
    """回傳允許覆寫時的環境變數路徑，否則 None。"""
    if not _env_override_allowed():
        return None
    return os.environ.get(name) or None


SECRETS_DIR = (_env_path('CREDIT_CARD_SECRETS_DIR')
               or os.path.join(BASE_DIR, 'secrets'))
CREDENTIALS_FILE = os.path.join(SECRETS_DIR, 'credentials.json')
TOKEN_FILE = os.path.join(SECRETS_DIR, 'token.json')
SERVICE_ACCOUNT_FILE = os.path.join(SECRETS_DIR, 'service_account.json')

# --------------------------------------------------------------------------
# 銀行清單
# --------------------------------------------------------------------------
BANKS_FILE = (_env_path('CREDIT_CARD_BANKS_FILE')
              or os.path.join(BASE_DIR, 'banks.json'))

# Windows 認證管理員的服務名稱（信用卡帳單 PDF 密碼存在這裡）
KEYRING_SERVICE = 'credit_card_auto'


def _load_banks(path):
    """讀 banks.json，回傳 (banks, spreadsheet_name)。"""
    if not os.path.exists(path):
        raise FileNotFoundError(
            f'找不到銀行設定檔：{path}\n'
            f'請複製 banks.example.json 為 banks.json，並填入自己的銀行資料。')
    with open(path, encoding='utf-8') as f:
        data = json.load(f)

    banks = data.get('banks') or {}
    if not banks:
        raise ValueError(f'{path} 內沒有 banks 設定。')
    return banks, data.get('spreadsheet', '')


BANK_CONFIG, SPREADSHEET_NAME = _load_banks(BANKS_FILE)

# --------------------------------------------------------------------------
# 帳單搜尋區間：每月 21 日執行，涵蓋前月 22 日至本月 21 日
# --------------------------------------------------------------------------
def _statement_window(day=None):
    """回傳 (前月22日, 指定日)；day 預設為今天。"""
    today = day or datetime.date.today()
    if today.month == 1:
        start = datetime.date(today.year - 1, 12, 22)
    else:
        start = datetime.date(today.year, today.month - 1, 22)
    return start.strftime('%Y/%m/%d'), today.strftime('%Y/%m/%d')


STATEMENT_START, STATEMENT_END = _statement_window()

# --------------------------------------------------------------------------
# 檔案儲存路徑
# --------------------------------------------------------------------------
DOWNLOAD_DIR = os.path.join(BASE_DIR, 'downloads')
TEMP_DIR = os.path.join(BASE_DIR, 'temp')
LOG_DIR = os.path.join(BASE_DIR, 'logs')

# 執行完（資料已寫入 Google Sheet）後，是否刪除所有敏感檔案
CLEANUP_AFTER_RUN = True

# 若某家銀行標記 need review / no detect，保留該家的除錯檔（page_0.txt 等）
KEEP_DEBUG_ON_REVIEW = True

# 保留的除錯檔案（need review / no detect）最長保存天數，超過強制刪除
DEBUG_RETENTION_DAYS = 60

# 日誌檔案保留天數（超過自動清理，避免財務歷史記錄無限累積）
LOG_RETENTION_DAYS = 120

# 視為敏感、必須刪除的副檔名（帳單 PDF、轉出的圖片、OCR 文字檔）
SENSITIVE_EXTENSIONS = ('.pdf', '.png', '.jpg', '.jpeg', '.txt', '.pickle')

# --------------------------------------------------------------------------
# 未信任輸入的資源上限（郵件附件/PDF 來自外部）
# --------------------------------------------------------------------------
# 單一帳單附件最大位元組數，超過直接拒絕下載
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024

# PDF 渲染像素總數上限（寬 × 高），超過拒絕渲染，避免記憶體耗盡
MAX_RENDER_PIXELS = 30_000_000

# MIME parts 遞迴深度上限，避免異常巢狀結構把解析器卡在無限遞迴
MAX_MIME_DEPTH = 20

# --------------------------------------------------------------------------
# OCR 執行檔
# --------------------------------------------------------------------------
def _is_trusted_tesseract(path):
    """TESSERACT_CMD 必須是 Program Files 下、實際存在的 tesseract 執行檔。"""
    if not path or not os.path.isabs(path):
        return False
    if os.path.basename(path).lower() not in ('tesseract.exe', 'tesseract'):
        return False
    if not os.path.exists(path):
        return False
    normalized = os.path.normpath(path).lower()
    roots = [os.environ.get('ProgramFiles', r'C:\Program Files'),
             os.environ.get('ProgramFiles(x86)', r'C:\Program Files (x86)')]
    return any(normalized.startswith(os.path.normpath(r).lower() + os.sep)
               for r in roots if r)


def _detect_tesseract():
    """找 tesseract；僅在允許覆寫且路徑可信時採用 TESSERACT_CMD。"""
    env = _env_path('TESSERACT_CMD')
    if env:
        if _is_trusted_tesseract(env):
            return env
        print(f'警告：忽略不可信的 TESSERACT_CMD 設定：{env}')

    candidates = [
        r'C:\Program Files\Tesseract-OCR\tesseract.exe',
        r'C:\Program Files (x86)\Tesseract-OCR\tesseract.exe',
        '/usr/bin/tesseract',
        '/usr/local/bin/tesseract',
        '/opt/homebrew/bin/tesseract',
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return 'tesseract'      # 交給 PATH


TESSERACT_CMD = _detect_tesseract()

# 確保目錄存在
os.makedirs(DOWNLOAD_DIR, exist_ok=True)
os.makedirs(TEMP_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)
