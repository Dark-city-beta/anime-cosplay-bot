import asyncio
import os
import json
import time
import datetime
import shutil
import logging
import html
import re
import aiosqlite
from logging.handlers import RotatingFileHandler
from telethon import TelegramClient
from database import (
    init_db, get_next_pending_post, get_next_carousel_post,
    mark_as_published, delete_post, set_post_status,
    reset_stuck_rewrite_posts, QUEUE_ORDER,
    should_force_publish, set_force_publish,
    get_last_publish_time, update_last_publish_time,
    get_force_publish_post_id, get_post_by_id,
    get_skip_rewrite,
    QUEUE_DATA_DIR,
    get_upcoming_festivals, delete_due_festivals,
    was_festival_post_sent, mark_festival_post_sent,
    should_force_publish_fest_digest, set_force_publish_fest_digest
)
from rewriter import rewrite_text, prepare_telegram_text, to_plain_text, MODEL_NAMES

# Логирование в файл + консоль
logger = logging.getLogger('scheduler')
logger.setLevel(logging.INFO)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')

file_handler = RotatingFileHandler('scheduler.log', maxBytes=5*1024*1024, backupCount=3, encoding='utf-8')
file_handler.setFormatter(formatter)
logger.addHandler(file_handler)
logger.propagate = False

# Настройки времени
MSK_OFFSET = 3  # UTC+3
QUIET_START = 23 # 23:00 начало тишины
QUIET_END = 7    # 07:00 конец тишины
POST_INTERVAL = 7200 # 2 часа в секундах (2 * 60 * 60) — для репостов

# Рерайт: 4 поста/день в фиксированное время (МСК)
REWRITE_SLOTS = [9, 13, 17, 21]
REWRITE_SLOT_MINUTE_WINDOW = 9  # первые 10 минут точного rewrite-слота

DB_NAME = "bot_data.db"
REWRITE_SLOT_STATE_KEY = "last_rewrite_slot"
REPOST_TIME_STATE_KEY = "last_repost_time"

with open("config.json", 'r', encoding='utf-8') as f:
    config = json.load(f)

client = TelegramClient(
    'muza_poster',
    config['api_id'],
    config['api_hash'],
    proxy=("socks5", "127.0.0.1", 8768),
    connection_retries=None,
    retry_delay=5,
    auto_reconnect=True,
    request_retries=5
)

MAX_CAPTION_LENGTH = 1024

# Таймауты Telegram-операций: подключение и отправка поста (с запасом на загрузку видео)
CONNECT_TIMEOUT = 60
SEND_TIMEOUT = 15 * 60
# Если цикл публикации не проходил дольше этого, процесс выходит и systemd его перезапускает
LOOP_STALL_LIMIT = 90 * 60
_last_loop_tick = time.monotonic()

FEST_ASSETS_DIR = os.path.join(os.path.dirname(__file__) or '.', 'fest_assets')
FEST_DIGEST_IMAGES = {
    0: os.path.join(FEST_ASSETS_DIR, 'digest_monday.jpg'),
    4: os.path.join(FEST_ASSETS_DIR, 'digest_friday.jpg'),
}
FEST_DEFAULT_LOGO_PATH = os.path.join(FEST_ASSETS_DIR, 'default_logo.jpg')
FEST_DIGEST_TIMES = {0: 9, 4: 13}
FEST_REMINDER_DAYS = (5, 1)
RU_MONTHS = {
    1: "января", 2: "февраля", 3: "марта", 4: "апреля",
    5: "мая", 6: "июня", 7: "июля", 8: "августа",
    9: "сентября", 10: "октября", 11: "ноября", 12: "декабря",
}

HTML_FOOTER = (
    "\n\n"
    "<a href='https://muzaphoto.ru/'>Фотостудия MUZA Сайт</a> | "
    "<a href='https://t.me/MUZA_photo'>Телеграм</a> | "
    "<a href='https://vk.com/muza_studios'>ВКонтакте</a> | "
    "<a href='https://www.instagram.com/muza_studios/'>Instagram</a>"
)
PLAIN_FOOTER = (
    "\n\n"
    "Фотостудия MUZA: https://muzaphoto.ru/ | "
    "Телеграм: https://t.me/MUZA_photo | "
    "ВКонтакте: https://vk.com/muza_studios | "
    "Instagram: https://www.instagram.com/muza_studios/"
)

def get_msk_time():
    msk_tz = datetime.timezone(datetime.timedelta(hours=MSK_OFFSET))
    return datetime.datetime.now(msk_tz).replace(tzinfo=None)


def truncate_caption(text, limit=MAX_CAPTION_LENGTH):
    """Telegram ограничивает caption 1024 символами."""
    if not text:
        return ""
    text = text.strip()
    if len(text) <= limit:
        return text
    return text[:limit - 3].rstrip() + "..."


def build_html_caption(text):
    body = prepare_telegram_text(text)
    if body:
        return truncate_caption(body + HTML_FOOTER)
    return truncate_caption(HTML_FOOTER.strip())


def build_plain_caption(text):
    body = to_plain_text(text)
    if body:
        return truncate_caption(body + PLAIN_FOOTER)
    return truncate_caption(PLAIN_FOOTER.strip())


def append_html_footer(text, limit=MAX_CAPTION_LENGTH):
    """Добавить обычную MUZA-приписку и сохранить её при обрезке caption."""
    footer = HTML_FOOTER
    body = (text or "").strip()
    if not body:
        return truncate_caption(footer.strip(), limit)

    available_for_body = limit - len(footer)
    if available_for_body <= 0:
        return truncate_caption(body + footer, limit)

    if len(body) > available_for_body:
        body = body[:max(0, available_for_body - 3)].rstrip() + "..."
    return body + footer


async def ensure_client_connected():
    """Убедиться, что Telethon-клиент подключен перед отправкой."""
    if client.is_connected():
        return

    logger.warning("⚠️ Клиент Telethon отключен, переподключаюсь...")
    # Без таймаута переподключение может висеть вечно (так scheduler простоял 21–26.11.2026)
    await asyncio.wait_for(client.connect(), CONNECT_TIMEOUT)
    if not await asyncio.wait_for(client.is_user_authorized(), CONNECT_TIMEOUT):
        await asyncio.wait_for(client.start(phone=config['phone_number']), CONNECT_TIMEOUT)
    logger.info("✅ Клиент Telethon снова подключен.")


async def call_with_retry(action_name, coroutine_factory, attempts=2):
    """Повторить Telegram-операцию после переподключения при сетевом сбое или зависании."""
    last_error = None

    for attempt in range(1, attempts + 1):
        try:
            await ensure_client_connected()
            return await asyncio.wait_for(coroutine_factory(), SEND_TIMEOUT)
        except (ConnectionError, OSError, asyncio.TimeoutError) as exc:
            last_error = exc
            logger.warning(
                f"⚠️ {action_name}: попытка {attempt}/{attempts} не удалась: {exc}"
            )
            try:
                await client.disconnect()
            except Exception:
                pass
            await asyncio.sleep(min(2 * attempt, 5))

    if last_error:
        raise last_error

async def publish_post(post, skip_rewrite=False, allow_raw_fallback=False):
    """Опубликовать один пост. allow_raw_fallback: при сбое рерайта отправить оригинал."""
    post_type = post.get('post_type', 'rewrite')
    logger.info(f"Нашел пост ID {post['id']}. Тип: {post_type}. Обработка...")

    # ── РЕПОСТ: пересылка оригинала ──
    if post_type == 'repost':
        forward_msg_ids = post.get('forward_msg_ids')
        source_chat = post.get('source')

        if not forward_msg_ids or not source_chat:
            logger.warning(f"ПРОПУЩЕН пост #{post['id']} — нет данных для пересылки")
            await delete_post(post['id'])
            return True

        try:
            source_id = int(source_chat)
            await call_with_retry(
                f"Пересылка репоста #{post['id']}",
                lambda: client.forward_messages(
                    config['target_channel'],
                    forward_msg_ids,
                    source_id,
                    drop_author=False,
                    drop_media_captions=False
                )
            )
            logger.info(f"🔁 Репост #{post['id']} переслан! ({len(forward_msg_ids)} сообщ.)")
            await mark_as_published(post['id'])
            await update_last_publish_time()
            await update_last_repost_time()
        except Exception as e:
            logger.error(f"❌ Ошибка пересылки #{post['id']}: {e}")
            return False
        return True

    # ── РЕРАЙТ: стандартная обработка ──
    # Медиа хранятся в queue_data/post_{id}/ — всегда на месте
    existing_media = [p for p in post['media'] if os.path.exists(p)]

    if not existing_media:
        title = (post['text'] or '').split('\n')[0][:80] or '(без текста)'
        logger.warning(f"ПРОПУЩЕН И УДАЛЁН пост #{post['id']} | Источник: {post['source']} | Заголовок: {title} | Причина: нет медиа-файлов на диске")
        await delete_post(post['id'])
        return False

    # Пока идёт рерайт, пост не должен вытесняться из очереди свежими постами
    await set_post_status(post['id'], 'publishing')

    if skip_rewrite:
        logger.info("Без рерайта — публикую оригинальный текст")
        new_text = post['text'] or ""
    elif post.get('rewritten_text') is not None:
        # Рерайт сделан заранее listener'ом — именно его админ видел в превью
        new_text = post['rewritten_text']
    else:
        new_text = await asyncio.to_thread(rewrite_text, post['text'])
        if new_text is None:
            if not allow_raw_fallback:
                logger.error(f"❌ Рерайт поста #{post['id']} не удался — пост остаётся в очереди, повторю позже.")
                await set_post_status(post['id'], 'pending')
                return False
            logger.warning(f"⚠️ Рерайт поста #{post['id']} не удался — ручная публикация, отправляю оригинал.")
            new_text = post['text'] or ""
    final_caption = build_html_caption(new_text)
    plain_caption = build_plain_caption(new_text)

    try:
        await call_with_retry(
            f"Публикация rewrite-поста #{post['id']}",
            lambda: client.send_file(
                config['target_channel'],
                file=existing_media,
                caption=final_caption,
                parse_mode='html'
            )
        )
    except Exception as html_error:
        logger.warning(
            f"⚠️ HTML-caption для поста #{post['id']} не отправился, пробую plain-text fallback: {html_error}"
        )
        try:
            await call_with_retry(
                f"Публикация plain fallback #{post['id']}",
                lambda: client.send_file(
                    config['target_channel'],
                    file=existing_media,
                    caption=plain_caption
                )
            )
        except Exception as plain_error:
            logger.error(f"❌ Ошибка публикации #{post['id']} даже после fallback: {plain_error}")
            await set_post_status(post['id'], 'pending')
            return False

    logger.info(f"✨ Пост #{post['id']} опубликован!")
    await mark_as_published(post['id'])
    await update_last_publish_time()

    # Удаляем папку с медиа целиком
    post_dir = os.path.join(QUEUE_DATA_DIR, f"post_{post['id']}")
    if os.path.exists(post_dir):
        shutil.rmtree(post_dir, ignore_errors=True)
        logger.info(f"🗑 Папка {post_dir} удалена.")
    return True



def escape_html(value):
    return html.escape(str(value or ""), quote=True)

def format_festival_date(value):
    try:
        d = datetime.date.fromisoformat(value)
        return f"{d.day} {RU_MONTHS.get(d.month, d.month)} {d.year}"
    except Exception:
        return escape_html(value or "дата уточняется")

def festival_link_html(festival):
    name = escape_html(festival.get("name") or "Фестиваль")
    url = (festival.get("telegram_url") or "").strip()
    if url:
        return f'<a href="{escape_html(url)}">{name}</a>'
    return f"<b>{name}</b>"

def clean_festival_description(text):
    if not text:
        return ""
    text = text.replace('\xa0', ' ').replace('`', '')
    text = re.sub(r'^[⋆✶𖦹•\s\-_]+', '', text)
    text = re.sub(r'•{2,}', '', text)
    text = re.sub(r'::+', ' ', text)
    text = ' '.join(text.split())
    text = re.sub(r'\s*-\s*-\s*', ' - ', text)
    return text.strip()

def smart_truncate_description(text, limit):
    text = clean_festival_description(text)
    if not text:
        return "подробности скоро появятся"
    if len(text) <= limit:
        return text

    min_cut = int(limit * 0.6)
    target_slice = text[:limit - 3]

    best_sentence_end = -1
    for sep in ('. ', '! ', '? '):
        pos = target_slice.rfind(sep, min_cut)
        if pos != -1 and pos + 1 > best_sentence_end:
            best_sentence_end = pos + 1

    if best_sentence_end > min_cut:
        return text[:best_sentence_end].rstrip()

    last_space = target_slice.rfind(' ', min_cut)
    if last_space > min_cut:
        cut = target_slice[:last_space].rstrip(' ,:;-—')
        return cut + "..."

    return target_slice.rstrip(' ,:;-—') + "..."

def festival_short_description(value, limit=350):
    return smart_truncate_description(value, limit=limit)

def festival_image_path(festival):
    logo_path = festival.get("logo_path")
    if logo_path and os.path.exists(logo_path):
        return logo_path
    if os.path.exists(FEST_DEFAULT_LOGO_PATH):
        return FEST_DEFAULT_LOGO_PATH
    return None

def build_festival_digest_caption(festivals):
    header = (
        "🎪 <b>Косплей-фестивали на горизонте!</b>\n\n"
        "Собрали ближайшие события, чтобы вы успели выбрать маршрут, компанию и образ:\n\n"
    )
    outro = "\n\nСохраняйте даты и зовите своих — будет красиво, шумно и очень по-анимешному ✨"
    footer = HTML_FOOTER
    overflow_note = "\n\nЕщё фесты есть в списке — заглядывайте в канал за обновлениями."

    # Telegram caption hard limit is 1024 characters
    max_total = MAX_CAPTION_LENGTH - len(footer) - 30
    fixed_len = len(header) + len(outro)
    available_for_items = max(200, max_total - fixed_len)

    included_festivals = []
    current_titles_len = 0
    for f in festivals:
        title_line = f"• {festival_link_html(f)} — <b>{format_festival_date(f.get('event_date'))}</b>\n  "
        if current_titles_len + len(title_line) + 40 > available_for_items:
            break
        included_festivals.append(f)
        current_titles_len += len(title_line)

    if not included_festivals and festivals:
        included_festivals = festivals[:1]

    has_overflow = len(included_festivals) < len(festivals)
    if has_overflow:
        available_for_items -= len(overflow_note)

    num_fests = len(included_festivals)
    desc_budget = max(100, (available_for_items - current_titles_len) // max(1, num_fests))
    max_single_budget = 420 if num_fests <= 2 else (260 if num_fests == 3 else 180)
    per_fest_limit = min(max_single_budget, desc_budget)

    # Reallocate unused budget from short descriptions to longer ones
    cleaned_descs = [clean_festival_description(f.get('description')) for f in included_festivals]
    short_usage = sum(len(d) for d in cleaned_descs if len(d) <= per_fest_limit)
    short_count = sum(1 for d in cleaned_descs if len(d) <= per_fest_limit)
    long_count = num_fests - short_count

    if long_count > 0:
        remaining_budget = (available_for_items - current_titles_len) - short_usage
        per_fest_limit = max(per_fest_limit, min(max_single_budget, remaining_budget // long_count))

    lines = [
        "🎪 <b>Косплей-фестивали на горизонте!</b>",
        "",
        "Собрали ближайшие события, чтобы вы успели выбрать маршрут, компанию и образ:",
        "",
    ]

    for f in included_festivals:
        desc = smart_truncate_description(f.get('description'), limit=per_fest_limit)
        line = (
            f"• {festival_link_html(f)} — <b>{format_festival_date(f.get('event_date'))}</b>\n"
            f"  {escape_html(desc)}"
        )
        lines.extend([line, ""])

    if has_overflow:
        lines.append("Ещё фесты есть в списке — заглядывайте в канал за обновлениями.")

    lines.append("Сохраняйте даты и зовите своих — будет красиво, шумно и очень по-анимешному ✨")
    return append_html_footer("\n".join(lines))

def build_festival_reminder_caption(festival, days_left):
    link = festival_link_html(festival)
    date_text = format_festival_date(festival.get("event_date"))
    description = escape_html(smart_truncate_description(festival.get("description"), limit=520))
    if days_left == 5:
        intro = (
            f"🎪 Друзья, до {link} осталось <b>5 дней</b>!\n\n"
            "Самое время добить косплей, зарядить павербанки, проверить билеты и собрать команду. "
            "Пять дней пролетают быстро — готовьтесь к движу заранее!"
        )
    else:
        intro = (
            f"🔥 Уже завтра {link}!\n\n"
            "Остался <b>один день</b>: билеты, костюм, грим, зарядка телефона — всё проверяем и мчимся навстречу фестивалю. "
            "Будет ярко, громко и очень лампово!"
        )
    caption = f"{intro}\n\n📅 <b>Дата:</b> {date_text}\n\n📝 {description}"
    return append_html_footer(caption)

async def send_festival_image_post(image_path, caption, action_name):
    if not image_path:
        logger.warning(f"⚠️ {action_name}: картинка не найдена, пост пропущен.")
        return False
    try:
        await call_with_retry(
            action_name,
            lambda: client.send_file(config['target_channel'], file=image_path, caption=caption, parse_mode='html')
        )
        return True
    except Exception as e:
        logger.error(f"❌ {action_name}: ошибка отправки: {e}")
        return False

async def maybe_publish_festival_digest(now):
    weekday = now.weekday()
    if weekday not in FEST_DIGEST_TIMES:
        return
    digest_hour = FEST_DIGEST_TIMES[weekday]
    if now.hour != digest_hour or now.minute > 9:
        return
    slug = "monday" if weekday == 0 else "friday"
    post_key = f"fest_digest:{now:%Y-%m-%d}:{slug}"
    if await was_festival_post_sent(post_key):
        return
    festivals = await get_upcoming_festivals(now.date().isoformat())
    if not festivals:
        logger.info("🎪 Дайджест фестов пропущен: список пуст.")
        await mark_festival_post_sent(post_key)
        return
    image_path = FEST_DIGEST_IMAGES[weekday]
    caption = build_festival_digest_caption(festivals)
    if await send_festival_image_post(image_path, caption, f"Дайджест фестов {slug}"):
        await mark_festival_post_sent(post_key)
        logger.info(f"🎪 Дайджест фестов отправлен ({slug}, {len(festivals)} шт.).")

async def maybe_publish_festival_reminders(now):
    if now.hour != 10 or now.minute > 9:
        return
    today = now.date()
    festivals = await get_upcoming_festivals(today.isoformat())
    for festival in festivals:
        try:
            event_date = datetime.date.fromisoformat(festival["event_date"])
        except Exception:
            continue
        days_left = (event_date - today).days
        if days_left not in FEST_REMINDER_DAYS:
            continue
        post_key = f"fest_reminder:{festival['id']}:{festival['event_date']}:{days_left}"
        if await was_festival_post_sent(post_key):
            continue
        image_path = festival_image_path(festival)
        caption = build_festival_reminder_caption(festival, days_left)
        if await send_festival_image_post(image_path, caption, f"Напоминание феста #{festival['id']} за {days_left} дн."):
            await mark_festival_post_sent(post_key)
            logger.info(f"🎪 Напоминание феста #{festival['id']} отправлено за {days_left} дн.")

async def publish_festival_jobs(now):
    deleted = await delete_due_festivals(now.date().isoformat())
    if deleted:
        logger.info(f"🎪 Удалено прошедших фестов из списка: {deleted}")

    if await should_force_publish_fest_digest():
        logger.info("🎪 Получен сигнал принудительной публикации дайджеста фестов!")
        festivals = await get_upcoming_festivals(now.date().isoformat())
        if festivals:
            image_path = FEST_DIGEST_IMAGES.get(now.weekday()) or FEST_DIGEST_IMAGES[0]
            caption = build_festival_digest_caption(festivals)
            if await send_festival_image_post(image_path, caption, "Принудительный дайджест фестов"):
                logger.info("🎪 Принудительный дайджест фестов успешно отправлен в канал!")
        await set_force_publish_fest_digest(False)

    await maybe_publish_festival_digest(now)
    await maybe_publish_festival_reminders(now)


async def get_rewrite_slot_status():
    """Проверить: сейчас точный рерайт-слот (первые 10 минут часа)."""
    now = get_msk_time()
    if now.hour in REWRITE_SLOTS and now.minute <= REWRITE_SLOT_MINUTE_WINDOW:
        return True, now.hour
    return False, None


def get_rewrite_slot_key(slot_hour):
    """Ключ rewrite-слота: один опубликованный rewrite на дату и слот."""
    now = get_msk_time()
    return f"{now:%Y-%m-%d}:{slot_hour}"


async def was_rewrite_slot_used(slot_hour):
    """Проверить, был ли уже опубликован rewrite в этом слоте."""
    slot_key = get_rewrite_slot_key(slot_hour)
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            "SELECT value FROM state WHERE key = ?",
            (REWRITE_SLOT_STATE_KEY,)
        )
        row = await cursor.fetchone()
    return bool(row and row[0] == slot_key)


async def mark_rewrite_slot_used(slot_hour):
    """Отметить текущий rewrite-слот как использованный."""
    slot_key = get_rewrite_slot_key(slot_hour)
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
            (REWRITE_SLOT_STATE_KEY, slot_key)
        )
        await db.commit()
    logger.info(f"🧷 Рерайт-слот {slot_hour}:00 МСК использован ({slot_key}).")


async def get_last_repost_time():
    """Последняя публикация repost-поста. Rewrite-посты этот таймер не трогают."""
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            "SELECT value FROM state WHERE key = ?",
            (REPOST_TIME_STATE_KEY,)
        )
        row = await cursor.fetchone()
    if not row:
        return 0.0
    try:
        return float(row[0])
    except (TypeError, ValueError):
        return 0.0


async def update_last_repost_time():
    """Обновить таймер только для repost-публикаций."""
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT OR REPLACE INTO state (key, value) VALUES (?, ?)",
            (REPOST_TIME_STATE_KEY, str(time.time()))
        )
        await db.commit()


async def get_repost_allowed():
    """Репосты: можно ли постить сейчас (интервал + тишина)."""
    now = get_msk_time()
    hour = now.hour
    is_quiet_hours = (hour >= QUIET_START) or (hour < QUIET_END)
    last_repost_ts = await get_last_repost_time()
    seconds_since_last = time.time() - last_repost_ts
    is_interval_passed = seconds_since_last >= POST_INTERVAL
    return not is_quiet_hours and is_interval_passed


async def get_next_rewrite_post():
    """Взять следующий rewrite-пост из очереди (без карусели)."""
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            "SELECT id, source_channel, original_text, media_paths, group_id, post_type, forward_msg_ids, rewritten_text "
            "FROM queue WHERE status = 'pending' AND post_type = 'rewrite' "
            f"ORDER BY {QUEUE_ORDER} ASC, id ASC LIMIT 1"
        )
        row = await cursor.fetchone()
        if row:
            return {
                "id": row[0], "source": row[1], "text": row[2],
                "media": json.loads(row[3]), "group_id": row[4],
                "post_type": row[5] or 'rewrite',
                "forward_msg_ids": json.loads(row[6]) if row[6] else None,
                "rewritten_text": row[7]
            }
    return None


async def get_next_repost_post():
    """Взять следующий repost-пост из очереди."""
    async with aiosqlite.connect(DB_NAME) as db:
        cursor = await db.execute(
            "SELECT id, source_channel, original_text, media_paths, group_id, post_type, forward_msg_ids "
            "FROM queue WHERE status = 'pending' AND post_type = 'repost' "
            "ORDER BY created_at ASC LIMIT 1"
        )
        row = await cursor.fetchone()
        if row:
            return {
                "id": row[0], "source": row[1], "text": row[2],
                "media": json.loads(row[3]), "group_id": row[4],
                "post_type": row[5] or 'repost',
                "forward_msg_ids": json.loads(row[6]) if row[6] else None
            }
    return None


async def stall_watchdog():
    """Страховка от любых зависаний: перезапуск процесса через systemd (Restart=always)."""
    while True:
        await asyncio.sleep(60)
        stalled = time.monotonic() - _last_loop_tick
        if stalled > LOOP_STALL_LIMIT:
            logger.error(f"❌ Цикл публикации не проходил {int(stalled // 60)} мин — перезапускаю scheduler.")
            for handler in logger.handlers:
                handler.flush()
            os._exit(1)


async def main():
    global _last_loop_tick
    logger.info("🚀 Scheduler (умный публикатор v2) запущен...")
    logger.info(f"   Рерайт: {len(REWRITE_SLOTS)} слота/день: {REWRITE_SLOTS} МСК, модели: {MODEL_NAMES}")
    logger.info("   Репосты: сразу после появления в repost-источнике")
    logger.info("   Фесты: дайджест Пн 09:00 / Пт 13:00, напоминания за 5/1 день в 10:00 МСК")
    await init_db()
    stuck = await reset_stuck_rewrite_posts()
    if stuck:
        logger.info(f"♻️ Вернул в очередь {stuck} rewrite-пост(ов), зависших в публикации после перезапуска.")
    await client.start(phone=config['phone_number'])
    asyncio.get_running_loop().create_task(stall_watchdog())

    while True:
        _last_loop_tick = time.monotonic()
        try:
            now = get_msk_time()
            await publish_festival_jobs(now)

            # 1. Проверяем флаг "Опубликовать сейчас" (от Админа)
            is_forced = await should_force_publish()
            forced_post_id = None
            forced_skip_rewrite = False
            if is_forced:
                forced_post_id = await get_force_publish_post_id()
                forced_skip_rewrite = await get_skip_rewrite()

            # 2. Определяем режим
            hour = now.hour
            is_quiet_hours = (hour >= QUIET_START) or (hour < QUIET_END)
            should_post = False
            post = None
            no_rewrite = False
            rewrite_slot_to_mark = None

            if is_forced:
                logger.info("⚡ ПОЛУЧЕН ПРИКАЗ: Опубликовать немедленно!")
                should_post = True
                post = None
                no_rewrite = forced_skip_rewrite
                if forced_post_id:
                    post = await get_post_by_id(forced_post_id)
                    # Удалённые/вытесненные посты остаются в базе со своим статусом — их не публикуем
                    if post and post.get('status') in ('pending', 'publishing'):
                        logger.info(f"🎯 Публикую конкретный пост #{forced_post_id}")
                    else:
                        reason = f"статус {post.get('status')}" if post else "не найден"
                        logger.warning(f"⚠️ Запрошенный пост #{forced_post_id} {reason}, сбрасываю флаг force publish.")
                        await set_force_publish(False)
                        is_forced = False
                if not is_forced:
                    await set_force_publish(False)
                    continue

            else:
                # Репосты без рерайта публикуются сразу: без слотов, интервала и тихих часов.
                # Обычно их мгновенно пересылает listener.py; scheduler здесь добирает только fallback-очередь.
                repost = await get_next_repost_post()
                if repost:
                    post = repost
                    should_post = True
                    logger.info(f"✅ Срочный репост без рерайта — пост #{repost['id']}")
                elif not is_quiet_hours:
                    # Проверяем слот рерайта
                    in_rewrite_slot, slot_hour = await get_rewrite_slot_status()
                    if in_rewrite_slot:
                        # Слот рерайта: публикуем максимум один rewrite-пост за дату+слот.
                        if await was_rewrite_slot_used(slot_hour):
                            logger.info(f"⏳ Рерайт-слот {slot_hour}:00 МСК уже использован — rewrite ждут следующего слота.")
                            post = None
                            should_post = False
                        else:
                            post = await get_next_rewrite_post()
                            no_rewrite = False
                            if post:
                                should_post = True
                                rewrite_slot_to_mark = slot_hour
                                logger.info(f"✅ Рерайт-слот {slot_hour}:00 МСК — один rewrite-пост #{post['id']}")
                            else:
                                logger.info(f"📭 Рерайт-слот {slot_hour}:00 — rewrite-очередь пуста.")
                    else:
                        post = None
                        should_post = False
                else:
                    # Тишина действует только на rewrite-посты.
                    post = None
                    should_post = False

            # 3. Публикация
            if should_post:
                if post:
                    published = await publish_post(post, skip_rewrite=no_rewrite, allow_raw_fallback=is_forced)
                    if published and rewrite_slot_to_mark is not None and post.get('post_type', 'rewrite') == 'rewrite':
                        await mark_rewrite_slot_used(rewrite_slot_to_mark)
                    if is_forced:
                        # Ручная публикация — одна попытка: при неудаче не повторяем каждую минуту,
                        # иначе приказ блокирует слоты расписания
                        if not published:
                            logger.warning(f"⚠️ Ручная публикация поста #{post['id']} не удалась — нажмите «Опубликовать» ещё раз.")
                        await set_force_publish(False)
                else:
                    logger.info("📭 Очередь пуста, нечего постить.")
                    if is_forced:
                        await set_force_publish(False)

        except Exception as e:
            logger.error(f"Ошибка цикла: {e}", exc_info=True)

        # Проверка каждую минуту
        await asyncio.sleep(60)

if __name__ == '__main__':
    asyncio.run(main())
