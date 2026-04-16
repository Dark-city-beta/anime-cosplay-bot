"""
database.py — SQLite database layer for the Anime Cosplay bot.

Tables:
  - applications: cosplayer submissions (nickname, channel, photos, description, tags, status)
  - scheduled_posts: publication queue (date linked to application)
  - weekly_participants: participants of the current week's voting
  - weekly_winners: weekly winners (used for monthly top)
  - settings: key-value store (prize text, week counter, monthly flag)
"""

import aiosqlite
import os
import json
from datetime import datetime, timedelta

DB_PATH = os.path.join(os.path.dirname(__file__) or '.', 'cosplay_bot.db')
MEDIA_DIR = os.path.join(os.path.dirname(__file__) or '.', 'media')
os.makedirs(MEDIA_DIR, exist_ok=True)


# ═══════════════════════════════════════════════════
#  INIT
# ═══════════════════════════════════════════════════

async def init_db():
    """Create all tables if they don't exist."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS applications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                nickname TEXT NOT NULL,
                tg_channel TEXT NOT NULL,
                photo1 TEXT NOT NULL,
                photo2 TEXT NOT NULL,
                photo3 TEXT NOT NULL,
                description TEXT NOT NULL,
                tags TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                reject_reason TEXT,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                approved_at TEXT,
                published_at TEXT
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS scheduled_posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                application_id INTEGER NOT NULL,
                scheduled_date TEXT NOT NULL,
                published INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (application_id) REFERENCES applications(id)
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS weekly_participants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                application_id INTEGER NOT NULL,
                week_number INTEGER NOT NULL,
                FOREIGN KEY (application_id) REFERENCES applications(id)
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS weekly_winners (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                application_id INTEGER NOT NULL,
                week_number INTEGER NOT NULL,
                votes_count INTEGER NOT NULL DEFAULT 0,
                poll_message_id INTEGER,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                FOREIGN KEY (application_id) REFERENCES applications(id)
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)

        # Default settings
        defaults = {
            'current_week': '1',
            'monthly_voting_active': '0',
            'prize_text': 'Приз пока не указан',
            'weekly_poll_message_id': '',
            'monthly_poll_message_id': '',
        }
        for key, value in defaults.items():
            await db.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                (key, value)
            )

        await db.commit()


# ═══════════════════════════════════════════════════
#  SETTINGS
# ═══════════════════════════════════════════════════

async def get_setting(key: str) -> str:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT value FROM settings WHERE key = ?", (key,))
        row = await cursor.fetchone()
        return row[0] if row else ''


async def set_setting(key: str, value: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, value)
        )
        await db.commit()


async def get_prize_text() -> str:
    return await get_setting('prize_text')


async def set_prize_text(text: str):
    await set_setting('prize_text', text)


async def get_current_week() -> int:
    val = await get_setting('current_week')
    return int(val) if val else 1


async def set_current_week(week: int):
    await set_setting('current_week', str(week))


async def is_monthly_voting_active() -> bool:
    val = await get_setting('monthly_voting_active')
    return val == '1'


async def set_monthly_voting_active(active: bool):
    await set_setting('monthly_voting_active', '1' if active else '0')


# ═══════════════════════════════════════════════════
#  APPLICATIONS (CRUD)
# ═══════════════════════════════════════════════════

async def add_application(user_id: int, nickname: str, tg_channel: str,
                          photo1: str, photo2: str, photo3: str,
                          description: str, tags: str) -> int:
    """Save a new application, return its ID."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute(
            """INSERT INTO applications
               (user_id, nickname, tg_channel, photo1, photo2, photo3, description, tags, status)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending')""",
            (user_id, nickname, tg_channel, photo1, photo2, photo3, description, tags)
        )
        await db.commit()
        return cursor.lastrowid


async def get_application(app_id: int) -> dict | None:
    """Get application by ID."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute("SELECT * FROM applications WHERE id = ?", (app_id,))
        row = await cursor.fetchone()
        if row:
            return dict(row)
        return None


async def get_pending_applications(limit: int = 1, offset: int = 0) -> list[dict]:
    """Get pending applications with pagination."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            "SELECT * FROM applications WHERE status = 'pending' ORDER BY created_at ASC LIMIT ? OFFSET ?",
            (limit, offset)
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def get_pending_count() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM applications WHERE status = 'pending'")
        row = await cursor.fetchone()
        return row[0]


async def approve_application(app_id: int) -> str | None:
    """Approve application, schedule it to the next free slot, return the date string."""
    next_date = await find_next_free_slot()
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE applications SET status = 'approved', approved_at = datetime('now') WHERE id = ?",
            (app_id,)
        )
        await db.execute(
            "INSERT INTO scheduled_posts (application_id, scheduled_date) VALUES (?, ?)",
            (app_id, next_date)
        )
        # Add to weekly participants
        week = await get_current_week()
        await db.execute(
            "INSERT INTO weekly_participants (application_id, week_number) VALUES (?, ?)",
            (app_id, week)
        )
        await db.commit()
    return next_date


async def reject_application(app_id: int, reason: str):
    """Reject application with a reason."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE applications SET status = 'rejected', reject_reason = ? WHERE id = ?",
            (reason, app_id)
        )
        await db.commit()


# ═══════════════════════════════════════════════════
#  SCHEDULING
# ═══════════════════════════════════════════════════

async def find_next_free_slot() -> str:
    """Find the next calendar day (from today) at 19:00 MSK that has no scheduled post.
    Returns date string 'YYYY-MM-DD'."""
    from datetime import timezone
    msk = timezone(timedelta(hours=3))
    now_msk = datetime.now(msk)

    # If it's already past 19:00 today, start from tomorrow
    if now_msk.hour >= 19:
        candidate = (now_msk + timedelta(days=1)).date()
    else:
        candidate = now_msk.date()

    async with aiosqlite.connect(DB_PATH) as db:
        while True:
            date_str = candidate.isoformat()
            cursor = await db.execute(
                "SELECT COUNT(*) FROM scheduled_posts WHERE scheduled_date = ?",
                (date_str,)
            )
            row = await cursor.fetchone()
            if row[0] == 0:
                return date_str
            candidate += timedelta(days=1)


async def get_todays_post() -> dict | None:
    """Get the scheduled post for today (if any and not yet published)."""
    from datetime import timezone
    msk = timezone(timedelta(hours=3))
    today = datetime.now(msk).date().isoformat()

    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """SELECT sp.*, a.*
               FROM scheduled_posts sp
               JOIN applications a ON a.id = sp.application_id
               WHERE sp.scheduled_date = ? AND sp.published = 0""",
            (today,)
        )
        row = await cursor.fetchone()
        if row:
            return dict(row)
        return None


async def mark_post_published(application_id: int):
    """Mark a scheduled post as published."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            "UPDATE scheduled_posts SET published = 1 WHERE application_id = ?",
            (application_id,)
        )
        await db.execute(
            "UPDATE applications SET status = 'published', published_at = datetime('now') WHERE id = ?",
            (application_id,)
        )
        await db.commit()


async def get_scheduled_count() -> int:
    """Count of approved but not yet published scheduled posts."""
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM scheduled_posts WHERE published = 0")
        row = await cursor.fetchone()
        return row[0]


async def get_published_count() -> int:
    async with aiosqlite.connect(DB_PATH) as db:
        cursor = await db.execute("SELECT COUNT(*) FROM applications WHERE status = 'published'")
        row = await cursor.fetchone()
        return row[0]


# ═══════════════════════════════════════════════════
#  WEEKLY VOTING
# ═══════════════════════════════════════════════════

async def get_week_participants(week: int = None) -> list[dict]:
    """Get all participants for a given week (or current)."""
    if week is None:
        week = await get_current_week()
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """SELECT wp.*, a.*
               FROM weekly_participants wp
               JOIN applications a ON a.id = wp.application_id
               WHERE wp.week_number = ?
               ORDER BY a.created_at ASC""",
            (week,)
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def add_weekly_winner(application_id: int, week: int, votes_count: int = 0,
                            poll_message_id: int = None):
    """Record a weekly winner."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute(
            """INSERT INTO weekly_winners
               (application_id, week_number, votes_count, poll_message_id)
               VALUES (?, ?, ?, ?)""",
            (application_id, week, votes_count, poll_message_id)
        )
        await db.commit()


async def get_weekly_winners_for_month() -> list[dict]:
    """Get the last 4 weekly winners (for monthly top)."""
    async with aiosqlite.connect(DB_PATH) as db:
        db.row_factory = aiosqlite.Row
        cursor = await db.execute(
            """SELECT ww.*, a.*
               FROM weekly_winners ww
               JOIN applications a ON a.id = ww.application_id
               ORDER BY ww.id DESC
               LIMIT 4"""
        )
        rows = await cursor.fetchall()
        return [dict(r) for r in rows]


async def clear_weekly_participants(week: int):
    """Clear participants for a specific week (after voting is done)."""
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM weekly_participants WHERE week_number = ?", (week,))
        await db.commit()
