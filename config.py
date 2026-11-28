import os
from pathlib import Path

BASE_DIR = Path("/data") if Path("/data").exists() else Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "bot.db"

BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "").strip()
SESSION_NAME = os.getenv("SESSION_NAME", "parser_session").strip()

ADMIN_IDS = {
    int(x.strip())
    for x in os.getenv("ADMIN_IDS", "").split(",")
    if x.strip().isdigit()
}

HISTORY_LIMIT = int(os.getenv("HISTORY_LIMIT", "500"))
REQUEST_DELAY_SEC = float(os.getenv("REQUEST_DELAY_SEC", "0.2"))
MAX_USER_LIMIT_PER_RUN = int(os.getenv("MAX_USER_LIMIT_PER_RUN", "100"))