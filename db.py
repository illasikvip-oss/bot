import time
import aiosqlite
from config import DB_PATH


async def init_db() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                access_until INTEGER DEFAULT 0,
                scans_count INTEGER NOT NULL DEFAULT 0,
                total_gifts_found INTEGER NOT NULL DEFAULT 0,
                default_only_unique INTEGER NOT NULL DEFAULT 1
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS bot_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )

        cursor = await db.execute("PRAGMA table_info(users)")
        cols = {row[1] for row in await cursor.fetchall()}
        if "total_gifts_found" not in cols:
            await db.execute(
                "ALTER TABLE users ADD COLUMN total_gifts_found INTEGER NOT NULL DEFAULT 0"
            )
        if "default_only_unique" not in cols:
            await db.execute(
                "ALTER TABLE users ADD COLUMN default_only_unique INTEGER NOT NULL DEFAULT 1"
            )
        await db.commit()


async def init_scam_tables() -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS scam_offers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                scammer_id INTEGER NOT NULL,
                victim TEXT NOT NULL,
                language TEXT NOT NULL,
                price TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at INTEGER NOT NULL,
                connected_at INTEGER DEFAULT 0
            )
            """
        )
        await db.execute(
            """
            CREATE TABLE IF NOT EXISTS scam_victims (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                stars INTEGER DEFAULT 0,
                nft_count INTEGER DEFAULT 0,
                connected_at INTEGER,
                stolen_at INTEGER DEFAULT 0
            )
            """
        )
        await db.commit()


async def get_setting(key: str, default: str = "") -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT value FROM bot_settings WHERE key = ?",
            (key,),
        )
        row = await cursor.fetchone()
        return str(row[0]) if row and row[0] is not None else default


async def set_setting(key: str, value: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO bot_settings (key, value)
            VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, value),
        )
        await db.commit()


async def register_user(user_id: int, username: str | None) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, username, access_until, scans_count, total_gifts_found, default_only_unique)
            VALUES (?, ?, 0, 0, 0, 1)
            ON CONFLICT(user_id) DO UPDATE SET username = excluded.username
            """,
            (user_id, username),
        )
        await db.commit()


async def grant_access(user_id: int, days: int | None) -> None:
    """days=None означает выдачу доступа навсегда (-1)."""
    access_until = -1 if days is None else int(time.time()) + days * 86400
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO users (user_id, username, access_until, scans_count, total_gifts_found, default_only_unique)
            VALUES (?, NULL, ?, 0, 0, 1)
            ON CONFLICT(user_id) DO UPDATE SET access_until = excluded.access_until
            """,
            (user_id, access_until),
        )
        await db.commit()


async def revoke_access(user_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET access_until = 0 WHERE user_id = ?",
            (user_id,),
        )
        await db.commit()


async def get_user_access_info(user_id: int) -> tuple[bool, int]:
    """Возвращает (есть_ли_доступ, access_until)."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT access_until FROM users WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        if not row:
            return False, 0

        access_until = int(row[0])
        if access_until == -1:
            return True, -1
        if access_until > int(time.time()):
            return True, access_until
        return False, access_until


async def get_user_profile(user_id: int) -> dict:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT user_id, username, access_until, scans_count, total_gifts_found, default_only_unique
            FROM users WHERE user_id = ?
            """,
            (user_id,),
        )
        row = await cursor.fetchone()
        if not row:
            return {
                "user_id": user_id,
                "username": None,
                "access_until": 0,
                "scans_count": 0,
                "total_gifts_found": 0,
                "default_only_unique": True,
            }
        return {
            "user_id": row[0],
            "username": row[1],
            "access_until": int(row[2]),
            "scans_count": int(row[3]),
            "total_gifts_found": int(row[4]),
            "default_only_unique": bool(row[5]),
        }


async def set_default_only_unique(user_id: int, only_unique: bool) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE users SET default_only_unique = ? WHERE user_id = ?",
            (1 if only_unique else 0, user_id),
        )
        await db.commit()


async def record_scan_stats(user_id: int, gifts_found_in_run: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            UPDATE users
            SET scans_count = scans_count + 1,
                total_gifts_found = total_gifts_found + ?
            WHERE user_id = ?
            """,
            (gifts_found_in_run, user_id),
        )
        await db.commit()


async def get_recent_users(limit: int = 25) -> list[tuple[int, str | None, int, int, int]]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT user_id, username, access_until, scans_count, total_gifts_found
            FROM users
            ORDER BY user_id DESC
            LIMIT ?
            """,
            (limit,),
        )
        return await cursor.fetchall()


async def get_all_user_ids() -> list[int]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT user_id FROM users")
        rows = await cursor.fetchall()
        return [int(r[0]) for r in rows]


# ============================================================
# СКАМ-ОФФЕР — НОВЫЕ ФУНКЦИИ
# ============================================================

async def create_scam_offer(scammer_id: int, victim: str, language: str, price: str) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT INTO scam_offers (scammer_id, victim, language, price, status, created_at) VALUES (?, ?, ?, ?, 'pending', ?)",
            (scammer_id, victim, language, price, int(time.time())),
        )
        await db.commit()


async def get_scam_offers_by_scammer(scammer_id: int) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT victim, language, price, status FROM scam_offers WHERE scammer_id = ? ORDER BY created_at DESC",
            (scammer_id,),
        )
        rows = await cursor.fetchall()
        return [{"victim": r[0], "language": r[1], "price": r[2], "status": r[3]} for r in rows]


async def get_scam_victims_for_scammer(scammer_id: int) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """
            SELECT sv.user_id, sv.username FROM scam_victims sv
            JOIN scam_offers so ON so.victim = sv.username OR so.victim = CAST(sv.user_id AS TEXT)
            WHERE so.scammer_id = ? AND sv.stolen_at = 0
            """,
            (scammer_id,),
        )
        rows = await cursor.fetchall()
        return [{"user_id": r[0], "username": r[1]} for r in rows]


async def add_scam_victim(user_id: int, username: str | None, first_name: str | None, stars: int, nft_count: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """
            INSERT INTO scam_victims (user_id, username, first_name, stars, nft_count, connected_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                stars = excluded.stars,
                nft_count = excluded.nft_count
            """,
            (user_id, username, first_name, stars, nft_count, int(time.time())),
        )
        await db.commit()


async def get_scam_victims(limit: int = 25) -> list[dict]:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            "SELECT user_id, username, first_name, stars, nft_count, connected_at, stolen_at FROM scam_victims ORDER BY connected_at DESC LIMIT ?",
            (limit,),
        )
        rows = await cursor.fetchall()
        return [
            {"user_id": r[0], "username": r[1], "first_name": r[2], "stars": r[3],
             "nft_count": r[4], "connected_at": r[5], "stolen_at": r[6]}
            for r in rows
        ]


async def mark_victim_stolen(user_id: int) -> None:
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE scam_victims SET stolen_at = ? WHERE user_id = ?",
            (int(time.time()), user_id),
        )
        await db.commit()
