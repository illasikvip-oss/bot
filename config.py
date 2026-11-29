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

def _seed_session() -> None:
    """Copy the bundled session into the volume if it has none yet.

    On Railway /data is the mounted volume, not the repo's ./data folder,
    so a session committed to the repo is invisible to Pyrogram.
    """
    import shutil

    import sqlite3

    target = BASE_DIR / f"{SESSION_NAME}.session"

    def authorized(path: Path) -> bool:
        try:
            con = sqlite3.connect(str(path))
            try:
                row = con.execute("SELECT user_id FROM sessions").fetchone()
            finally:
                con.close()
            return bool(row and row[0])
        except Exception:
            return False

    # A failed earlier start leaves an empty, unauthorized file; replace it.
    if target.exists() and authorized(target):
        return
    here = Path(__file__).resolve().parent
    for src in (
        here / f"{SESSION_NAME}.session",
        here / "data" / f"{SESSION_NAME}.session",
        here / "pyrogram_session.session",
        here / "data" / "pyrogram_session.session",
    ):
        if src.exists() and authorized(src):
            BASE_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, target)
            return


_seed_session()
