import time
from pathlib import Path

import aiosqlite

DATABASE_PATH = Path(__file__).resolve().parent.parent / "bot_data.sqlite3"
DEFAULT_RUNTIME_SETTINGS = {
    "spam_cooldown_seconds": 15,
    "max_requests_per_hour": 10,
    "max_duration_minutes": 20,
    "max_pending_downloads": 50,
}


async def initialize() -> None:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                full_name TEXT NOT NULL,
                first_seen REAL NOT NULL,
                last_seen REAL NOT NULL,
                is_blocked INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_at REAL NOT NULL,
                source TEXT
            );
            CREATE INDEX IF NOT EXISTS requests_created_at_idx
                ON requests(created_at);
            CREATE INDEX IF NOT EXISTS requests_user_created_at_idx
                ON requests(user_id, created_at);
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS broadcast_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                total INTEGER NOT NULL,
                sent INTEGER NOT NULL,
                failed INTEGER NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS inline_query_limits (
                user_id INTEGER PRIMARY KEY,
                last_query REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS inline_audio_cache (
                track_key TEXT PRIMARY KEY,
                file_id TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS flyer_check_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                outcome TEXT NOT NULL
                    CHECK(outcome IN ('allowed', 'blocked', 'error')),
                checked_at REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS flyer_check_events_checked_at_idx
                ON flyer_check_events(checked_at);
            """
        )
        await _ensure_column(
            database, "users", "is_blocked", "INTEGER NOT NULL DEFAULT 0"
        )
        await _ensure_column(
            database, "users", "is_banned", "INTEGER NOT NULL DEFAULT 0"
        )
        await _ensure_column(
            database, "users", "priority", "INTEGER NOT NULL DEFAULT 0"
        )
        await _ensure_column(database, "users", "last_rate_notice", "REAL")
        await _ensure_column(database, "requests", "source", "TEXT")
        for key, value in DEFAULT_RUNTIME_SETTINGS.items():
            await database.execute(
                "INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)",
                (key, str(value)),
            )
        await database.commit()


async def _ensure_column(
    database: aiosqlite.Connection,
    table: str,
    column: str,
    definition: str,
) -> None:
    cursor = await database.execute(f"PRAGMA table_info({table})")
    columns = {row[1] for row in await cursor.fetchall()}
    if column not in columns:
        await database.execute(
            f"ALTER TABLE {table} ADD COLUMN {column} {definition}"
        )


async def register_user(user_id: int, username: str | None, full_name: str) -> None:
    now = time.time()
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute(
            """
            INSERT INTO users(user_id, username, full_name, first_seen, last_seen)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = excluded.username,
                full_name = excluded.full_name,
                last_seen = excluded.last_seen,
                is_blocked = 0
            """,
            (user_id, username, full_name, now, now),
        )
        await database.commit()


async def try_create_request(
    user_id: int,
    cooldown_seconds: int,
    max_requests_per_hour: int,
) -> tuple[int | None, int]:
    now = time.time()
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute("BEGIN IMMEDIATE")
        cursor = await database.execute(
            """
            SELECT MAX(created_at), COUNT(*)
            FROM requests
            WHERE user_id = ? AND created_at >= ?
            """,
            (user_id, now - 3600),
        )
        last_request, requests_this_hour = await cursor.fetchone()
        retry_after = 0
        if last_request is not None and cooldown_seconds:
            retry_after = max(
                retry_after,
                int(last_request + cooldown_seconds - now + 0.999),
            )
        if requests_this_hour >= max_requests_per_hour:
            cursor = await database.execute(
                """
                SELECT MIN(created_at)
                FROM requests
                WHERE user_id = ? AND created_at >= ?
                """,
                (user_id, now - 3600),
            )
            oldest_request = (await cursor.fetchone())[0]
            if oldest_request is not None:
                retry_after = max(
                    retry_after,
                    int(oldest_request + 3600 - now + 0.999),
                )
        if retry_after > 0:
            await database.rollback()
            return None, retry_after

        cursor = await database.execute(
            "INSERT INTO requests(user_id, status, created_at) VALUES (?, ?, ?)",
            (user_id, "queued", now),
        )
        await database.commit()
        if cursor.lastrowid is None:
            raise RuntimeError("SQLite did not return an ID for the request.")
        return cursor.lastrowid, 0


async def claim_rate_limit_notice(user_id: int, cooldown_seconds: int = 30) -> bool:
    now = time.time()
    async with aiosqlite.connect(DATABASE_PATH) as database:
        cursor = await database.execute(
            """
            UPDATE users
            SET last_rate_notice = ?
            WHERE user_id = ?
                AND (
                    last_rate_notice IS NULL
                    OR last_rate_notice <= ?
                )
            """,
            (now, user_id, now - cooldown_seconds),
        )
        await database.commit()
        return cursor.rowcount == 1


async def allow_inline_query(
    user_id: int,
    min_interval_seconds: float = 1.0,
) -> bool:
    now = time.time()
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute("BEGIN IMMEDIATE")
        cursor = await database.execute(
            "SELECT last_query FROM inline_query_limits WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        if row is not None and now - row[0] < min_interval_seconds:
            await database.rollback()
            return False
        await database.execute(
            """
            INSERT INTO inline_query_limits(user_id, last_query) VALUES (?, ?)
            ON CONFLICT(user_id) DO UPDATE SET last_query = excluded.last_query
            """,
            (user_id, now),
        )
        await database.commit()
        return True


async def get_inline_audio_file_id(track_key: str) -> str | None:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        cursor = await database.execute(
            "SELECT file_id FROM inline_audio_cache WHERE track_key = ?",
            (track_key,),
        )
        row = await cursor.fetchone()
        return row[0] if row else None


async def save_inline_audio_file_id(track_key: str, file_id: str) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute(
            """
            INSERT INTO inline_audio_cache(track_key, file_id, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT(track_key) DO UPDATE SET
                file_id = excluded.file_id,
                created_at = excluded.created_at
            """,
            (track_key, file_id, time.time()),
        )
        await database.commit()


async def record_flyer_check(outcome: str) -> None:
    if outcome not in {"allowed", "blocked", "error"}:
        raise ValueError(f"Unknown Flyer check outcome: {outcome}")
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute(
            "INSERT INTO flyer_check_events(outcome, checked_at) VALUES (?, ?)",
            (outcome, time.time()),
        )
        await database.commit()


async def get_flyer_check_stats(since: float) -> dict[str, int]:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        cursor = await database.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN outcome = 'allowed' THEN 1 ELSE 0 END) AS allowed,
                SUM(CASE WHEN outcome = 'blocked' THEN 1 ELSE 0 END) AS blocked,
                SUM(CASE WHEN outcome = 'error' THEN 1 ELSE 0 END) AS errors
            FROM flyer_check_events
            WHERE checked_at >= ?
            """,
            (since,),
        )
        row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("SQLite did not return Flyer check statistics.")
        return {
            "total": row[0] or 0,
            "allowed": row[1] or 0,
            "blocked": row[2] or 0,
            "errors": row[3] or 0,
        }


async def create_request(user_id: int) -> int:
    request_id, _ = await try_create_request(user_id, 0, 10**9)
    if request_id is None:
        raise RuntimeError("Unrestricted request was unexpectedly rate limited.")
    return request_id


async def finish_request(request_id: int, status: str) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute(
            "UPDATE requests SET status = ? WHERE id = ?",
            (status, request_id),
        )
        await database.commit()


async def set_request_source(request_id: int, source: str) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute(
            "UPDATE requests SET source = ? WHERE id = ?",
            (source, request_id),
        )
        await database.commit()


async def get_maintenance() -> bool:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        cursor = await database.execute(
            "SELECT value FROM settings WHERE key = 'maintenance'"
        )
        row = await cursor.fetchone()
        return bool(row and row[0] == "1")


async def set_maintenance(enabled: bool) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute(
            """
            INSERT INTO settings(key, value) VALUES ('maintenance', ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            ("1" if enabled else "0",),
        )
        await database.commit()


async def get_stats(since: float) -> dict[str, int]:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        cursor = await database.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS sent,
                SUM(
                    CASE
                        WHEN status NOT IN (
                            'started', 'queued', 'processing', 'success'
                        ) THEN 1
                        ELSE 0
                    END
                ) AS failed,
                COUNT(DISTINCT user_id) AS users
            FROM requests
            WHERE created_at >= ?
            """,
            (since,),
        )
        row = await cursor.fetchone()
        if row is None:
            raise RuntimeError("SQLite did not return request statistics.")
        return {
            "total": row[0] or 0,
            "sent": row[1] or 0,
            "failed": row[2] or 0,
            "users": row[3] or 0,
        }


async def get_source_stats(since: float) -> list[dict[str, int | str]]:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        database.row_factory = aiosqlite.Row
        cursor = await database.execute(
            """
            SELECT
                COALESCE(source, 'Не определён') AS source,
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'success' THEN 1 ELSE 0 END) AS sent
            FROM requests
            WHERE created_at >= ?
            GROUP BY source
            ORDER BY total DESC
            """,
            (since,),
        )
        return [dict(row) for row in await cursor.fetchall()]


async def export_users() -> list[dict]:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        database.row_factory = aiosqlite.Row
        cursor = await database.execute(
            """
            SELECT
                user_id,
                username,
                full_name,
                first_seen,
                last_seen,
                is_blocked,
                is_banned,
                priority
            FROM users
            ORDER BY last_seen DESC
            """
        )
        return [dict(row) for row in await cursor.fetchall()]


async def find_user_by_username(username: str) -> dict | None:
    normalized = username.strip().removeprefix("@").casefold()
    if not normalized:
        return None
    async with aiosqlite.connect(DATABASE_PATH) as database:
        database.row_factory = aiosqlite.Row
        cursor = await database.execute(
            "SELECT * FROM users WHERE lower(username) = ? LIMIT 1",
            (normalized,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        user = dict(row)
        cursor = await database.execute(
            """
            SELECT COUNT(*) AS total, MAX(created_at) AS last_request
            FROM requests WHERE user_id = ?
            """,
            (user["user_id"],),
        )
        request_stats = await cursor.fetchone()
        user["request_count"] = request_stats["total"]
        user["last_request"] = request_stats["last_request"]
        return user


async def get_user(user_id: int) -> dict | None:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        database.row_factory = aiosqlite.Row
        cursor = await database.execute(
            "SELECT * FROM users WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        user = dict(row)
        cursor = await database.execute(
            """
            SELECT COUNT(*) AS total, MAX(created_at) AS last_request
            FROM requests WHERE user_id = ?
            """,
            (user_id,),
        )
        request_stats = await cursor.fetchone()
        user["request_count"] = request_stats["total"]
        user["last_request"] = request_stats["last_request"]
        return user


async def is_user_banned(user_id: int) -> bool:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        cursor = await database.execute(
            "SELECT is_banned FROM users WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        return bool(row and row[0])


async def set_user_banned(user_id: int, banned: bool) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute(
            "UPDATE users SET is_banned = ? WHERE user_id = ?",
            (int(banned), user_id),
        )
        await database.commit()


async def set_user_priority(user_id: int, priority: bool) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute(
            "UPDATE users SET priority = ? WHERE user_id = ?",
            (int(priority), user_id),
        )
        await database.commit()


async def get_priority_user_ids() -> set[int]:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        cursor = await database.execute("SELECT user_id FROM users WHERE priority = 1")
        return {row[0] for row in await cursor.fetchall()}


async def broadcast_user_ids() -> list[int]:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        cursor = await database.execute(
            """
            SELECT user_id
            FROM users
            WHERE is_blocked = 0 AND is_banned = 0
            ORDER BY user_id
            """
        )
        return [row[0] for row in await cursor.fetchall()]


async def mark_user_blocked(user_id: int) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute(
            "UPDATE users SET is_blocked = 1 WHERE user_id = ?",
            (user_id,),
        )
        await database.commit()


async def set_runtime_setting(key: str, value: int) -> None:
    if key not in DEFAULT_RUNTIME_SETTINGS:
        raise ValueError(f"Unknown runtime setting: {key}")
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute(
            """
            INSERT INTO settings(key, value) VALUES (?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value
            """,
            (key, str(value)),
        )
        await database.commit()


async def get_runtime_settings() -> dict[str, int]:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        cursor = await database.execute(
            "SELECT key, value FROM settings WHERE key IN (?, ?, ?, ?)",
            tuple(DEFAULT_RUNTIME_SETTINGS),
        )
        values = {row[0]: int(row[1]) for row in await cursor.fetchall()}
    return {**DEFAULT_RUNTIME_SETTINGS, **values}


async def record_broadcast(
    admin_id: int,
    total: int,
    sent: int,
    failed: int,
) -> None:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        await database.execute(
            """
            INSERT INTO broadcast_history(admin_id, total, sent, failed, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (admin_id, total, sent, failed, time.time()),
        )
        await database.commit()


async def get_broadcast_history(limit: int = 10) -> list[dict]:
    async with aiosqlite.connect(DATABASE_PATH) as database:
        database.row_factory = aiosqlite.Row
        cursor = await database.execute(
            """
            SELECT admin_id, total, sent, failed, created_at
            FROM broadcast_history
            ORDER BY created_at DESC
            LIMIT ?
            """,
            (limit,),
        )
        return [dict(row) for row in await cursor.fetchall()]
