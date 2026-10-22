import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

# ==================== Сеть и Прокси ====================
# Принудительно True: парсеры Farpost и HH пойдут напрямую через домашний интернет,
# игнорируя Happ, чтобы не попадать под блокировки зарубежных IP.
IGNORE_SYSTEM_PROXY = True

# Исключения для библиотек
_DIRECT_DOMAINS = "localhost,127.0.0.1,hh.ru,.hh.ru,farpost.ru,.farpost.ru,sberbank.ru,.sberbank.ru,giga.chat,.giga.chat"
os.environ["NO_PROXY"] = _DIRECT_DOMAINS
os.environ["no_proxy"] = _DIRECT_DOMAINS

# ==================== User-Agent ====================
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)
USER_AGENT = os.getenv("USER_AGENT", DEFAULT_USER_AGENT)
FARPOST_USER_AGENT = os.getenv("FARPOST_USER_AGENT", DEFAULT_USER_AGENT)
HH_USER_AGENT = os.getenv("HH_USER_AGENT", DEFAULT_USER_AGENT)
HH_RSS_USER_AGENT = os.getenv("HH_RSS_USER_AGENT", DEFAULT_USER_AGENT)

# ==================== База данных PostgreSQL ====================
DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = int(os.getenv("DB_PORT", "5432"))
DB_NAME = os.getenv("DB_NAME", "job_monitor")
DB_USER = os.getenv("DB_USER", "postgres")
DB_PASSWORD = os.getenv("DB_PASSWORD", "postgres")

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    f"postgresql://{DB_USER}:{DB_PASSWORD}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
)
DB_POOL_MAX_SIZE = int(os.getenv("DB_POOL_MAX_SIZE", "10"))

# ==================== Резюме ====================
_resume_env = os.getenv("RESUME_FILE_PATH", "resume/resume.pdf")
RESUME_FILE_PATH = str((BASE_DIR / _resume_env).resolve()) if not Path(_resume_env).is_absolute() else _resume_env

# ==================== GigaChat ====================
GIGACHAT_CREDENTIALS = os.getenv("GIGACHAT_CREDENTIALS", "")
GIGACHAT_SCOPE = os.getenv("GIGACHAT_SCOPE", "GIGACHAT_API_PERS")
GIGACHAT_MODEL = os.getenv("GIGACHAT_MODEL", "GigaChat-2-Max").strip(' "\'')

# ==================== Telegram ====================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID", "")
TELEGRAM_PROXY = os.getenv("TELEGRAM_PROXY", "http://127.0.0.1:2081")

# ==================== HeadHunter (HH RSS) ====================
# СТРОГО СПИСОК (не строка!), чтобы цикл не перебирал буквы слова
SEARCH_KEYWORDS = ["Python"]
HH_KEYWORDS = SEARCH_KEYWORDS
KEYWORDS = SEARCH_KEYWORDS

# Регион (113 — Россия, 1 — Москва, 22 — Владивосток)
HH_RSS_AREA_ID = os.getenv("HH_RSS_AREA_ID", "113")
HH_AREA = HH_RSS_AREA_ID

# Список шаблонов, который требует HHRssParser (строка 65)
HH_RSS_URL_TEMPLATES = [
    "https://hh.ru/search/vacancy/rss?text={text}&area={area}",
    "https://hh.ru/rss/vacancies?text={text}&area={area}",
]
HH_RSS_FETCH_FULL_TEXT = True

# ==================== Farpost ====================
FARPOST_CITY = os.getenv("FARPOST_CITY", "vladivostok")
FARPOST_BASE_URL = "https://www.farpost.ru"
_fp_kw = os.getenv("FARPOST_KEYWORDS", "Программист")
FARPOST_KEYWORDS = [k.strip() for k in _fp_kw.split(",") if k.strip()]
FARPOST_ENCODING = "windows-1251"
FARPOST_COOKIE = os.getenv("FARPOST_COOKIE", "")

# ==================== Общие параметры ====================
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "30"))
REQUEST_DELAY = float(os.getenv("REQUEST_DELAY", "1.0"))
MATCH_THRESHOLD = int(os.getenv("MATCH_THRESHOLD", "60"))
CHECK_INTERVAL_SECONDS = int(os.getenv("CHECK_INTERVAL_SECONDS", "300"))
SOURCES = [s.strip().lower() for s in os.getenv("SOURCES", "farpost,hh").split(",") if s.strip()]
HH_EMAIL_ENABLED = False


def __getattr__(name: str):
    """Предотвращает случайные падения при обращении к неучтенным переменным."""
    if name.endswith("_KEYWORDS") or name.endswith("_AREAS") or name == "SOURCES":
        return ["Python"]
    if "TIMEOUT" in name or "DELAY" in name or "INTERVAL" in name:
        return 30
    if "ENABLED" in name:
        return False
    return ""