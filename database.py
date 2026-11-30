import aiosqlite
import json
import time
import os
import shutil

DB_NAME = "bot_data.db"
QUEUE_DATA_DIR = os.path.join(os.path.dirname(__file__) or '.', 'queue_data')
DOWNLOADS_DIR = os.path.join(os.path.dirname(__file__) or '.', 'downloads')
os.makedirs(QUEUE_DATA_DIR, exist_ok=True)
# В ИИ-очереди держим только самые свежие посты: новый пост вытесняет самый старый
QUEUE_MAX_SIZE = 20
# Порядок очереди — по дате поста в канале-источнике (у старых записей её нет)
QUEUE_ORDER = "COALESCE(source_date, created_at)"
# Статусы, по которым ловим повторы: вытесненный или удалённый пост не должен вернуться через догонялку
DEDUP_STATUSES = "('pending', 'publishing', 'published', 'evicted', 'deleted')"
# Через сколько дней забываем вытесненные/удалённые записи (догонялка смотрит только сутки назад)
DROPPED_ROWS_TTL_DAYS = 14

# Начальные спам-слова (будут загружены в БД при первом запуске)
DEFAULT_SPAM_WORDS = ["казино", "ставки", "заработок", "крипта", "розыгрыш"]

# Загружаем config.json для начальных значений
with open(os.path.join(os.path.dirname(__file__) or '.', 'config.json'), 'r', encoding='utf-8') as _f:
    _config = json.load(_f)

async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        # Таблица очереди
        await db.execute("""
            CREATE TABLE IF NOT EXISTS queue (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_channel TEXT,
                original_text TEXT,
                media_paths TEXT,
                group_id INTEGER,
                status TEXT DEFAULT 'pending',
                post_type TEXT DEFAULT 'rewrite',
                forward_msg_ids TEXT,
                source_msg_ids TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Миграция: добавить новые колонки если их ещё нет
        try:
            await db.execute("ALTER TABLE queue ADD COLUMN post_type TEXT DEFAULT 'rewrite'")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE queue ADD COLUMN forward_msg_ids TEXT")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE queue ADD COLUMN source_msg_ids TEXT")
        except Exception:
            pass
        try:
            await db.execute("ALTER TABLE queue ADD COLUMN source_date TIMESTAMP")
        except Exception:
            pass
        # Готовый ИИ-рерайт: NULL — ещё не сделан, '' — текста нет (пост только из медиа)
        try:
            await db.execute("ALTER TABLE queue ADD COLUMN rewritten_text TEXT")
        except Exception:
            pass

        # Таблица состояния (настройки, таймеры)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS state (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)

        # Таблица спам-слов (самообучающийся фильтр)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS spam_words (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                word TEXT UNIQUE,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Таблица админов
        await db.execute("""
            CREATE TABLE IF NOT EXISTS admins (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER UNIQUE,
                is_main INTEGER DEFAULT 0,
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Таблица каналов-источников
        await db.execute("""
            CREATE TABLE IF NOT EXISTS sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel TEXT UNIQUE,
                source_type TEXT DEFAULT 'rewrite',
                added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Миграция: добавить колонку source_type если её ещё нет
        try:
            await db.execute("ALTER TABLE sources ADD COLUMN source_type TEXT DEFAULT 'rewrite'")
        except Exception:
            pass  # колонка уже существует


        # Таблица фестивалей для админского раздела "Фесты"
        await db.execute("""
            CREATE TABLE IF NOT EXISTS festivals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                telegram_url TEXT DEFAULT '',
                logo_path TEXT,
                event_date TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Отметки автопостов по фестивалям, чтобы дайджесты/напоминания не дублятся
        await db.execute("""
            CREATE TABLE IF NOT EXISTS festival_posts (
                post_key TEXT PRIMARY KEY,
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Миграции фестивалей на случай старой базы
        for sql in (
            "ALTER TABLE festivals ADD COLUMN description TEXT DEFAULT ''",
            "ALTER TABLE festivals ADD COLUMN telegram_url TEXT DEFAULT ''",
            "ALTER TABLE festivals ADD COLUMN logo_path TEXT",
            "ALTER TABLE festivals ADD COLUMN event_date TEXT",
            "ALTER TABLE festivals ADD COLUMN updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP"
        ):
            try:
                await db.execute(sql)
            except Exception:
                pass

        # Инициализируем настройки по умолчанию
        await db.execute("INSERT OR IGNORE INTO state (key, value) VALUES ('force_publish', '0')")
        await db.execute("INSERT OR IGNORE INTO state (key, value) VALUES ('last_publish_time', '0')")
        await db.execute("INSERT OR IGNORE INTO state (key, value) VALUES ('force_publish_post_id', '0')")
        await db.execute("INSERT OR IGNORE INTO state (key, value) VALUES ('skip_rewrite', '0')")
        await db.execute("INSERT OR IGNORE INTO state (key, value) VALUES ('sources_seeded_from_config', '0')")

        # Загружаем начальные спам-слова
        for word in DEFAULT_SPAM_WORDS:
            await db.execute("INSERT OR IGNORE INTO spam_words (word) VALUES (?)", (word.lower(),))

        # Загружаем главного админа из config.json
        main_admin_id = _config.get('admin_id')
        if main_admin_id:
            await db.execute(
                "INSERT OR IGNORE INTO admins (user_id, is_main) VALUES (?, 1)",
                (main_admin_id,)
            )

        # Загружаем каналы-источники из config.json только один раз при первом запуске.
        seed_row = await (await db.execute(
            "SELECT value FROM state WHERE key = 'sources_seeded_from_config'"
        )).fetchone()
        if not seed_row or seed_row[0] != '1':
            for ch in _config.get('source_channels', []):
                await db.execute(
                    "INSERT OR IGNORE INTO sources (channel) VALUES (?)", (ch,)
                )
            await db.execute(
                "INSERT OR REPLACE INTO state (key, value) VALUES ('sources_seeded_from_config', '1')"
            )

        await db.commit()

    # Миграция: переместить медиа существующих постов в queue_data/
    await migrate_existing_posts()

    evicted = await trim_rewrite_queue()
    if evicted:
        print(f"✂️ Очередь урезана до {QUEUE_MAX_SIZE}: вытеснено {evicted} старых постов.")
    removed = await cleanup_orphan_media()
    if removed:
        print(f"🧹 Удалено неиспользуемых медиа: {removed}.")


async def migrate_existing_posts():
    """Перенести медиа-файлы существующих pending-постов в queue_data/post_{id}/."""
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute(
            "SELECT id, media_paths FROM queue WHERE status = 'pending'"
        )).fetchall()
        for row in rows:
            post_id = row[0]
            raw_media = row[1]
            if not raw_media:
                continue
            media_paths = json.loads(raw_media)
            if not media_paths:
                continue

            post_dir = os.path.join(QUEUE_DATA_DIR, f'post_{post_id}')
            # Уже мигрирован?
            if media_paths[0].startswith(QUEUE_DATA_DIR):
                continue

            os.makedirs(post_dir, exist_ok=True)
            new_paths = []
            for p in media_paths:
                if os.path.exists(p):
                    dest = os.path.join(post_dir, os.path.basename(p))
                    shutil.move(p, dest)
                    new_paths.append(dest)
                else:
                    new_paths.append(p)  # файл потерян, оставляем старый путь

            await db.execute(
                "UPDATE queue SET media_paths = ? WHERE id = ?",
                (json.dumps(new_paths), post_id)
            )
        await db.commit()
        if rows:
            print(f"📦 Миграция медиа: проверено {len(rows)} постов.")


# --- ФУНКЦИИ ОЧЕРЕДИ ---
async def add_post(source, text, media_list, group_id, post_type='rewrite', forward_msg_ids=None, status='pending', source_msg_ids=None, source_date=None):
    async with aiosqlite.connect(DB_NAME) as db:
        fwd_ids_json = json.dumps(forward_msg_ids) if forward_msg_ids else None
        source_msg_ids_json = json.dumps(source_msg_ids) if source_msg_ids else None

        # Дедупликация по ID сообщений источника нужна для догонялки истории:
        # если listener упал/отвалился от Telegram, backfill увидит те же посты и не задвоит их.
        if source and source_msg_ids_json:
            cursor = await db.execute(
                f"SELECT id FROM queue WHERE source_channel = ? AND post_type = ? AND source_msg_ids = ? AND status IN {DEDUP_STATUSES} LIMIT 1",
                (source, post_type, source_msg_ids_json)
            )
            if await cursor.fetchone():
                return False

        if post_type == 'repost' and source and fwd_ids_json:
            cursor = await db.execute(
                f"SELECT id FROM queue WHERE source_channel = ? AND post_type = 'repost' AND forward_msg_ids = ? AND status IN {DEDUP_STATUSES} LIMIT 1",
                (source, fwd_ids_json)
            )
            if await cursor.fetchone():
                return False

        if group_id:
            cursor = await db.execute(
                f"SELECT id FROM queue WHERE source_channel = ? AND group_id = ? AND group_id != 0 AND post_type = ? AND status IN {DEDUP_STATUSES} LIMIT 1",
                (source, group_id, post_type)
            )
            if await cursor.fetchone():
                return False
        elif text:
            cursor = await db.execute(
                f"SELECT id FROM queue WHERE source_channel = ? AND original_text = ? AND post_type = ? AND status IN {DEDUP_STATUSES} LIMIT 1",
                (source, text, post_type)
            )
            if await cursor.fetchone():
                return False

        cursor = await db.execute(
            "INSERT INTO queue (source_channel, original_text, media_paths, group_id, post_type, forward_msg_ids, status, source_msg_ids, source_date) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (source, text, json.dumps(media_list), group_id, post_type, fwd_ids_json, status, source_msg_ids_json, source_date)
        )
        post_id = cursor.lastrowid

        # Копируем медиа в персистентную папку post_{id}/ (только для rewrite)
        if media_list and post_type == 'rewrite':
            post_dir = os.path.join(QUEUE_DATA_DIR, f'post_{post_id}')
            os.makedirs(post_dir, exist_ok=True)
            new_paths = []
            for p in media_list:
                if p and os.path.exists(p):
                    dest = os.path.join(post_dir, os.path.basename(p))
                    shutil.move(p, dest)
                    new_paths.append(dest)
            await db.execute(
                "UPDATE queue SET media_paths = ? WHERE id = ?",
                (json.dumps(new_paths), post_id)
            )

        await db.commit()

    if post_type == 'rewrite' and status == 'pending':
        await trim_rewrite_queue()
    return post_id


async def trim_rewrite_queue(max_size=QUEUE_MAX_SIZE):
    """Оставить в ИИ-очереди max_size самых свежих постов, остальные вытеснить вместе с медиа."""
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute(
            "SELECT id FROM queue WHERE status = 'pending' AND post_type = 'rewrite' "
            f"ORDER BY {QUEUE_ORDER} DESC, id DESC LIMIT -1 OFFSET ?",
            (max_size,)
        )).fetchall()
        evicted_ids = [r[0] for r in rows]
        if evicted_ids:
            await db.executemany(
                "UPDATE queue SET status = 'evicted', media_paths = '[]' WHERE id = ?",
                [(post_id,) for post_id in evicted_ids]
            )
            await db.commit()

    for post_id in evicted_ids:
        shutil.rmtree(os.path.join(QUEUE_DATA_DIR, f'post_{post_id}'), ignore_errors=True)
    return len(evicted_ids)


async def reset_stuck_rewrite_posts():
    """Вернуть в очередь rewrite-посты, оставшиеся в 'publishing' после падения scheduler."""
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            "UPDATE queue SET status = 'pending' WHERE status = 'publishing' AND post_type = 'rewrite'"
        )
        await db.commit()
        return cursor.rowcount


def _last_touched(path):
    st = os.stat(path)
    # ctime меняется и при переносе файла, так что свежескачанное не тронем
    return max(st.st_mtime, st.st_ctime)


async def cleanup_orphan_media(min_age=3600):
    """
    Удалить медиа, которые больше не нужны очереди: папки queue_data без живого поста,
    забытые файлы в downloads/ и старые записи вытесненных/удалённых постов.
    Всё моложе min_age секунд не трогаем — это может быть пост, который прямо сейчас сохраняется.
    """
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute(
            "SELECT id FROM queue WHERE status IN ('pending', 'publishing')"
        )).fetchall()
        await db.execute(
            "DELETE FROM queue WHERE status IN ('evicted', 'deleted') AND created_at < datetime('now', ?)",
            (f'-{DROPPED_ROWS_TTL_DAYS} days',)
        )
        await db.commit()
    keep = {f'post_{r[0]}' for r in rows}

    now = time.time()
    removed = 0
    for name in os.listdir(QUEUE_DATA_DIR):
        path = os.path.join(QUEUE_DATA_DIR, name)
        try:
            if name.startswith('post_') and name not in keep and os.path.isdir(path) \
                    and now - _last_touched(path) > min_age:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except OSError:
            pass

    if os.path.isdir(DOWNLOADS_DIR):
        for name in os.listdir(DOWNLOADS_DIR):
            path = os.path.join(DOWNLOADS_DIR, name)
            try:
                if os.path.isfile(path) and now - _last_touched(path) > min_age:
                    os.remove(path)
                    removed += 1
            except OSError:
                pass
    return removed

async def get_next_pending_post():
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute(f"SELECT id, source_channel, original_text, media_paths, group_id, post_type, forward_msg_ids FROM queue WHERE status = 'pending' ORDER BY {QUEUE_ORDER} ASC, id ASC LIMIT 1") as cursor:
            row = await cursor.fetchone()
            if row:
                return {
                    "id": row[0], "source": row[1], "text": row[2],
                    "media": json.loads(row[3]), "group_id": row[4],
                    "post_type": row[5] or 'rewrite',
                    "forward_msg_ids": json.loads(row[6]) if row[6] else None
                }
    return None


async def is_queue_full():
    """Проверить, заполнена ли очередь (макс QUEUE_MAX_SIZE)."""
    count = await get_pending_count()
    return count >= QUEUE_MAX_SIZE


async def get_next_carousel_post():
    """Карусель: взять следующий пост, чередуя источники."""
    async with aiosqlite.connect(DB_NAME) as db:
        # Узнаём последний источник
        cursor = await db.execute("SELECT value FROM state WHERE key='last_published_source'")
        row = await cursor.fetchone()
        last_source = row[0] if row else ''

        # Все уникальные источники в очереди
        sources_rows = await (await db.execute(
            "SELECT DISTINCT source_channel FROM queue WHERE status = 'pending' ORDER BY source_channel"
        )).fetchall()
        sources = [r[0] for r in sources_rows]

        if not sources:
            return None

        # Определяем следующий источник по карусели
        if last_source in sources:
            idx = sources.index(last_source)
            next_idx = (idx + 1) % len(sources)
        else:
            next_idx = 0

        # Пробуем все источники начиная с следующего
        for i in range(len(sources)):
            src = sources[(next_idx + i) % len(sources)]
            post_row = await (await db.execute(
                "SELECT id, source_channel, original_text, media_paths, group_id, post_type, forward_msg_ids FROM queue WHERE status = 'pending' AND source_channel = ? ORDER BY created_at ASC LIMIT 1",
                (src,)
            )).fetchone()
            if post_row:
                # Запоминаем источник
                await db.execute(
                    "INSERT OR REPLACE INTO state (key, value) VALUES ('last_published_source', ?)",
                    (src,)
                )
                await db.commit()
                return {
                    "id": post_row[0], "source": post_row[1], "text": post_row[2],
                    "media": json.loads(post_row[3]), "group_id": post_row[4],
                    "post_type": post_row[5] or 'rewrite',
                    "forward_msg_ids": json.loads(post_row[6]) if post_row[6] else None
                }

    return None

async def mark_as_published(post_id):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE queue SET status = 'published' WHERE id = ?", (post_id,))
        await db.commit()

# --- ПАГИНАЦИЯ И ДОСТУП К ПОСТАМ ---

async def set_post_status(post_id, status):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE queue SET status = ? WHERE id = ?", (status, post_id))
        await db.commit()


async def get_pending_posts(limit=1, offset=0):
    """Получить pending-посты с пагинацией."""
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute(
            "SELECT id, source_channel, original_text, media_paths, group_id, created_at, post_type, forward_msg_ids, rewritten_text "
            f"FROM queue WHERE status = 'pending' ORDER BY {QUEUE_ORDER} ASC, id ASC LIMIT ? OFFSET ?",
            (limit, offset)
        )).fetchall()
        result = []
        for r in rows:
            result.append({
                "id": r[0], "source": r[1], "text": r[2],
                "media": json.loads(r[3]), "group_id": r[4], "created_at": r[5],
                "post_type": r[6] or 'rewrite',
                "forward_msg_ids": json.loads(r[7]) if r[7] else None,
                "rewritten_text": r[8]
            })
        return result

async def get_pending_count():
    """Общее число pending постов."""
    async with aiosqlite.connect(DB_NAME) as db:
        row = await (await db.execute("SELECT COUNT(*) FROM queue WHERE status = 'pending'")).fetchone()
        return row[0]

async def get_post_by_id(post_id):
    """Получить пост по ID."""
    async with aiosqlite.connect(DB_NAME) as db:
        row = await (await db.execute(
            "SELECT id, source_channel, original_text, media_paths, group_id, created_at, post_type, forward_msg_ids, rewritten_text, status "
            "FROM queue WHERE id = ?", (post_id,)
        )).fetchone()
        if row:
            return {
                "id": row[0], "source": row[1], "text": row[2],
                "media": json.loads(row[3]), "group_id": row[4], "created_at": row[5],
                "post_type": row[6] or 'rewrite',
                "forward_msg_ids": json.loads(row[7]) if row[7] else None,
                "rewritten_text": row[8],
                "status": row[9]
            }
    return None


async def get_posts_without_rewrite(limit=5):
    """Rewrite-посты в очереди, для которых ещё нет готового рерайта (ближайшие к публикации — первыми)."""
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute(
            "SELECT id, original_text FROM queue "
            "WHERE status = 'pending' AND post_type = 'rewrite' AND rewritten_text IS NULL "
            f"ORDER BY {QUEUE_ORDER} ASC, id ASC LIMIT ?",
            (limit,)
        )).fetchall()
        return [{"id": r[0], "text": r[1]} for r in rows]


async def set_rewritten_text(post_id, text):
    """Сохранить готовый рерайт, если пост всё ещё ждёт в очереди."""
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "UPDATE queue SET rewritten_text = ? WHERE id = ? AND status = 'pending'",
            (text, post_id)
        )
        await db.commit()

async def delete_post(post_id):
    """Убрать пост из очереди + удалить папку с медиа.
    Запись остаётся со статусом 'deleted', чтобы догонялка не вернула пост обратно."""
    # Удаляем папку с медиа
    post_dir = os.path.join(QUEUE_DATA_DIR, f'post_{post_id}')
    if os.path.exists(post_dir):
        shutil.rmtree(post_dir, ignore_errors=True)

    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE queue SET status = 'deleted', media_paths = '[]' WHERE id = ?", (post_id,))
        await db.commit()

# --- СПАМ-ФИЛЬТР ---

async def add_spam_words(words: list):
    """Добавить слова в спам-фильтр."""
    added = 0
    async with aiosqlite.connect(DB_NAME) as db:
        for word in words:
            w = word.strip().lower()
            if len(w) < 2:
                continue
            try:
                await db.execute("INSERT INTO spam_words (word) VALUES (?)", (w,))
                added += 1
            except Exception:
                pass  # UNIQUE constraint — слово уже есть
        await db.commit()
    return added

async def get_spam_words():
    """Получить все спам-слова из БД."""
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute("SELECT word FROM spam_words ORDER BY word")).fetchall()
        return [r[0] for r in rows]

# --- FORCE PUBLISH (конкретный пост) ---

async def set_force_publish(enabled: bool, post_id: int = 0, skip_rewrite: bool = False):
    """Установить флаг принудительной публикации (опционально с конкретным post_id)."""
    val = '1' if enabled else '0'
    skip_val = '1' if skip_rewrite else '0'
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT OR REPLACE INTO state (key, value) VALUES ('force_publish', ?)", (val,))
        await db.execute("INSERT OR REPLACE INTO state (key, value) VALUES ('force_publish_post_id', ?)", (str(post_id),))
        await db.execute("INSERT OR REPLACE INTO state (key, value) VALUES ('skip_rewrite', ?)", (skip_val,))
        await db.commit()

async def should_force_publish():
    """Проверяем, была ли нажата кнопка."""
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("SELECT value FROM state WHERE key='force_publish'")
        row = await cursor.fetchone()
        return row and row[0] == '1'

async def get_force_publish_post_id():
    """Получить ID конкретного поста для принудительной публикации."""
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("SELECT value FROM state WHERE key='force_publish_post_id'")
        row = await cursor.fetchone()
        if row and row[0] != '0':
            return int(row[0])
        return None

async def get_skip_rewrite():
    """Проверить флаг 'без рерайта'."""
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("SELECT value FROM state WHERE key='skip_rewrite'")
        row = await cursor.fetchone()
        return row and row[0] == '1'

async def set_force_publish_fest_digest(enabled: bool = True):
    """Установить флаг принудительной публикации дайджеста фестивалей."""
    val = '1' if enabled else '0'
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT OR REPLACE INTO state (key, value) VALUES ('force_publish_fest_digest', ?)", (val,))
        await db.commit()

async def should_force_publish_fest_digest():
    """Проверить флаг принудительной публикации дайджеста фестивалей."""
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("SELECT value FROM state WHERE key='force_publish_fest_digest'")
        row = await cursor.fetchone()
        return row and row[0] == '1'

async def update_last_publish_time():
    """Запоминаем время публикации."""
    now = str(time.time())
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT OR REPLACE INTO state (key, value) VALUES ('last_publish_time', ?)", (now,))
        await db.commit()

async def get_last_publish_time():
    """Когда был последний пост?"""
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute("SELECT value FROM state WHERE key='last_publish_time'")
        row = await cursor.fetchone()
        return float(row[0]) if row else 0

# --- УПРАВЛЕНИЕ АДМИНАМИ ---

async def get_all_admins():
    """Получить список всех админов."""
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute(
            "SELECT user_id, is_main FROM admins ORDER BY is_main DESC, added_at ASC"
        )).fetchall()
        return [{"user_id": r[0], "is_main": bool(r[1])} for r in rows]

async def get_admin_ids():
    """Получить список ID всех админов (для проверки доступа)."""
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute("SELECT user_id FROM admins")).fetchall()
        return [r[0] for r in rows]

async def add_admin(user_id: int):
    """Добавить суб-админа."""
    async with aiosqlite.connect(DB_NAME) as db:
        try:
            await db.execute(
                "INSERT INTO admins (user_id, is_main) VALUES (?, 0)", (user_id,)
            )
            await db.commit()
            return True
        except Exception:
            return False  # уже существует

async def remove_admin(user_id: int):
    """Удалить суб-админа (главного удалить нельзя)."""
    async with aiosqlite.connect(DB_NAME) as db:
        # Проверяем что это не главный админ
        cursor = await db.execute(
            "SELECT is_main FROM admins WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        if not row:
            return False  # не найден
        if row[0] == 1:
            return False  # главный админ — нельзя удалить
        await db.execute("DELETE FROM admins WHERE user_id = ?", (user_id,))
        await db.commit()
        return True

# --- УПРАВЛЕНИЕ ИСТОЧНИКАМИ ---

async def get_all_sources():
    """Получить список всех каналов-источников."""
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute(
            "SELECT channel FROM sources ORDER BY added_at ASC"
        )).fetchall()
        return [r[0] for r in rows]


async def get_sources_by_type(source_type: str):
    """Получить каналы определённого типа ('rewrite' или 'repost')."""
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute(
            "SELECT channel FROM sources WHERE source_type = ? ORDER BY added_at ASC",
            (source_type,)
        )).fetchall()
        return [r[0] for r in rows]


async def get_source_types_map():
    """Получить словарь {channel: source_type} для всех источников."""
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute(
            "SELECT channel, source_type FROM sources ORDER BY added_at ASC"
        )).fetchall()
        return {r[0]: (r[1] or 'rewrite') for r in rows}


async def get_all_sources_with_types():
    """Получить список всех каналов с типами."""
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute(
            "SELECT channel, source_type FROM sources ORDER BY added_at ASC"
        )).fetchall()
        return [{"channel": r[0], "type": r[1] or 'rewrite'} for r in rows]


async def add_source(channel: str, source_type: str = 'rewrite'):
    """Добавить канал-источник с указанием типа."""
    channel = channel.strip()
    if not channel:
        return False
    if source_type not in ('rewrite', 'repost'):
        source_type = 'rewrite'
    async with aiosqlite.connect(DB_NAME) as db:
        try:
            await db.execute(
                "INSERT INTO sources (channel, source_type) VALUES (?, ?)", (channel, source_type)
            )
            await db.commit()
            return True
        except Exception:
            return False  # уже существует

async def remove_source(channel: str):
    """Удалить канал-источник."""
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            "SELECT id FROM sources WHERE channel = ?", (channel,)
        )
        if not await cursor.fetchone():
            return False
        await db.execute("DELETE FROM sources WHERE channel = ?", (channel,))
        await db.commit()
        return True


# --- УПРАВЛЕНИЕ ФЕСТИВАЛЯМИ ---

FEST_LOGO_DIR = os.path.join(os.path.dirname(__file__) or '.', 'fest_logos')
os.makedirs(FEST_LOGO_DIR, exist_ok=True)

def _festival_row_to_dict(row):
    if not row:
        return None
    return {
        "id": row[0],
        "name": row[1],
        "description": row[2] or "",
        "telegram_url": row[3] or "",
        "logo_path": row[4],
        "event_date": row[5],
        "created_at": row[6],
        "updated_at": row[7],
    }

def _safe_remove_festival_logo(logo_path):
    if not logo_path:
        return
    try:
        logo_real = os.path.realpath(logo_path)
        allowed_real = os.path.realpath(FEST_LOGO_DIR)
        if logo_real.startswith(allowed_real + os.sep) and os.path.exists(logo_real):
            os.remove(logo_real)
    except Exception:
        pass

async def add_festival(name, description, telegram_url, event_date, logo_path=None):
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            """
            INSERT INTO festivals (name, description, telegram_url, logo_path, event_date, updated_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            (name.strip(), (description or "").strip(), (telegram_url or "").strip(), logo_path, event_date)
        )
        await db.commit()
        return cursor.lastrowid

async def update_festival(festival_id, **fields):
    allowed = {"name", "description", "telegram_url", "logo_path", "event_date"}
    updates = []
    values = []
    for key, value in fields.items():
        if key in allowed:
            updates.append(f"{key} = ?")
            values.append(value)
    if not updates:
        return False
    values.append(festival_id)
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(f"UPDATE festivals SET {', '.join(updates)}, updated_at = CURRENT_TIMESTAMP WHERE id = ?", values)
        await db.commit()
        return True

async def get_festival(festival_id):
    async with aiosqlite.connect(DB_NAME) as db:
        row = await (await db.execute(
            """
            SELECT id, name, description, telegram_url, logo_path, event_date, created_at, updated_at
            FROM festivals WHERE id = ?
            """,
            (festival_id,)
        )).fetchone()
        return _festival_row_to_dict(row)

async def get_upcoming_festivals(today_iso=None):
    async with aiosqlite.connect(DB_NAME) as db:
        if today_iso:
            rows = await (await db.execute(
                """
                SELECT id, name, description, telegram_url, logo_path, event_date, created_at, updated_at
                FROM festivals
                WHERE event_date >= ?
                ORDER BY event_date ASC, name COLLATE NOCASE ASC
                """,
                (today_iso,)
            )).fetchall()
        else:
            rows = await (await db.execute(
                """
                SELECT id, name, description, telegram_url, logo_path, event_date, created_at, updated_at
                FROM festivals
                ORDER BY event_date ASC, name COLLATE NOCASE ASC
                """
            )).fetchall()
        return [_festival_row_to_dict(row) for row in rows]

async def delete_festival(festival_id):
    async with aiosqlite.connect(DB_NAME) as db:
        row = await (await db.execute("SELECT logo_path FROM festivals WHERE id = ?", (festival_id,))).fetchone()
        if not row:
            return False
        await db.execute("DELETE FROM festivals WHERE id = ?", (festival_id,))
        await db.commit()
    _safe_remove_festival_logo(row[0])
    return True

async def delete_due_festivals(today_iso):
    async with aiosqlite.connect(DB_NAME) as db:
        rows = await (await db.execute("SELECT id, logo_path FROM festivals WHERE event_date < ?", (today_iso,))).fetchall()
        if not rows:
            return 0
        await db.execute("DELETE FROM festivals WHERE event_date < ?", (today_iso,))
        await db.commit()
    for _festival_id, logo_path in rows:
        _safe_remove_festival_logo(logo_path)
    return len(rows)

async def was_festival_post_sent(post_key):
    async with aiosqlite.connect(DB_NAME) as db:
        row = await (await db.execute("SELECT post_key FROM festival_posts WHERE post_key = ?", (post_key,))).fetchone()
        return bool(row)

async def mark_festival_post_sent(post_key):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("INSERT OR IGNORE INTO festival_posts (post_key) VALUES (?)", (post_key,))
        await db.commit()
