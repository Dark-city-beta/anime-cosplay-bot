import asyncio
import re
import json
import os
import sys
import logging
import subprocess
import traceback
import html
import datetime
import aiosqlite
from telethon import TelegramClient, events, Button
from telethon.errors import FloodWaitError
from database import (
    init_db, set_force_publish, get_pending_posts, get_pending_count,
    get_post_by_id, delete_post, add_spam_words, get_spam_words,
    get_admin_ids, get_all_admins, add_admin, remove_admin,
    get_all_sources, get_all_sources_with_types, add_source, remove_source,
    DB_NAME,
    get_upcoming_festivals, get_festival, add_festival, update_festival, delete_festival,
    set_force_publish_fest_digest
)
from rewriter import prepare_telegram_text

logging.basicConfig(level=logging.INFO)

with open("config.json", 'r', encoding='utf-8') as f:
    config = json.load(f)

BOT_TOKEN = config['bot_token']
MAIN_ADMIN_ID = config.get('admin_id')  # главный админ (резервный)

BASE_DIR = os.path.dirname(__file__) or '.'
FEST_LOGO_DIR = os.path.join(BASE_DIR, 'fest_logos')
FEST_DEFAULT_LOGO_PATH = os.path.join(BASE_DIR, 'fest_assets', 'default_logo.jpg')
os.makedirs(FEST_LOGO_DIR, exist_ok=True)

bot = TelegramClient(
    'muza_admin_bot',
    config['api_id'],
    config['api_hash'],
    proxy=("socks5", "127.0.0.1", 8768),
    connection_retries=None,
    retry_delay=5,
    auto_reconnect=True,
    request_retries=5
)

# Кэш списка админов (обновляется при изменениях)
_admin_ids_cache = []

async def load_admin_ids():
    """Загрузить/обновить кэш админов из БД."""
    global _admin_ids_cache
    _admin_ids_cache = await get_admin_ids()
    # На всякий случай добавляем главного из конфига
    if MAIN_ADMIN_ID and MAIN_ADMIN_ID not in _admin_ids_cache:
        _admin_ids_cache.append(MAIN_ADMIN_ID)
    return _admin_ids_cache

async def is_admin(user_id):
    """Проверить, является ли пользователь админом."""
    if not _admin_ids_cache:
        await load_admin_ids()
    if user_id in _admin_ids_cache:
        return True

    # Если админа добавили во время работы бота или напрямую в БД,
    # перечитываем список при первом промахе, чтобы доступ и кнопки появились без ребута.
    await load_admin_ids()
    return user_id in _admin_ids_cache

# Словарь для хранения состояний ввода (ожидание данных от админа)
pending_input = {}

# Админы, у которых сейчас строится карточка (защита от гонок при быстром кликании)
_preview_busy = set()
# Последняя карточка очереди у каждого админа: при показе новой старую удаляем,
# чтобы в чате всегда была одна карточка
_last_preview_msg = {}

# ─── Главное меню ───
MAIN_MENU = [
    [Button.text("📋 Очередь"), Button.text("📊 Статистика")],
    [Button.text("🎪 Фесты"), Button.text("🔍 Спам-слова")],
    [Button.text("⚙️")],
]
MAIN_MENU_TEXT = (
    "👋 <b>Панель управления MUZA</b>\n\n"
    "📋 <b>Очередь</b> — обзор и модерация постов\n"
    "📊 <b>Статистика</b> — счётчики\n"
    "🎪 <b>Фесты</b> — список и напоминания\n"
    "🔍 <b>Спам-слова</b> — просмотр фильтра\n"
    "⚙️ — настройки (источники, админы)"
)
MAIN_MENU_TEXTS = {
    "📋 Очередь", "📊 Статистика", "🎪 Фесты", "Фесты",
    "🔍 Спам-слова", "⚙️", "/start", "/menu", "меню", "Меню"
}


async def send_main_menu(event, text=None):
    """Отправить админское меню с reply-кнопками."""
    await event.respond(text or MAIN_MENU_TEXT, parse_mode='html', buttons=MAIN_MENU)


async def send_menu_to_admin(user_id, text=None):
    """Выдать reply-клавиатуру конкретному админу, если Telegram разрешает написать ему."""
    try:
        await bot.send_message(user_id, text or MAIN_MENU_TEXT, parse_mode='html', buttons=MAIN_MENU)
        return True, None
    except Exception as exc:
        logging.warning("cannot send main menu to admin %s: %s", user_id, exc)
        return False, str(exc)

# Подменю настроек
SETTINGS_MENU = [
    [Button.inline("✏️ Источники с ИИ", data="settings:sources_rewrite")],
    [Button.inline("🔁 Репосты", data="settings:sources_repost")],
    [Button.inline("👤 Админы", data="settings:admins")],
    [Button.inline("◀ Назад в меню", data="settings:back")],
]

# ─── Шаблоны для извлечения спам-слов ───
SPAM_PATTERNS = [
    r'подпиш\w*', r'купи\w*', r'розыгрыш\w*', r'скидк\w*',
    r'акци[яюиейюю]\w*', r'по\s*ссылк\w*', r'перейд\w*', r'участву\w*',
    r'промокод\w*', r'бесплатн\w*', r'заказ\w*', r'оплат\w*',
    r'регистр\w*', r'подробн\w*\s*в\s*(описании|бот|канал)',
    r'https?://\S+', r't\.me/\S+',
]

def extract_spam_words(text):
    """Извлечь потенциальные спам-слова/фразы из текста поста."""
    if not text:
        return []
    found = []
    for pattern in SPAM_PATTERNS:
        matches = re.findall(pattern, text.lower())
        found.extend(matches)
    return list(set(w.strip() for w in found if len(w.strip()) >= 3))


def build_post_buttons(post_id, offset, total, post_type='rewrite'):
    """Сгенерировать inline-кнопки для превью поста."""
    buttons = [
        [
            Button.inline("🗑 Удалить", data=f"del:{post_id}:{offset}"),
            Button.inline("🚫 Спам", data=f"spam:{post_id}:{offset}"),
        ],
    ]
    if post_type == 'repost':
        # Для репостов: только кнопка пересылки
        buttons.append([
            Button.inline("🔁 Переслать сейчас", data=f"pub_raw:{post_id}"),
        ])
    else:
        # Для рерайта: полный набор
        buttons.append([
            Button.inline("🚀 Опубликовать", data=f"pub:{post_id}"),
            Button.inline("📝 Без рерайта", data=f"pub_raw:{post_id}"),
        ])
    nav = []
    if offset > 0:
        nav.append(Button.inline("◀ Назад", data=f"page:{offset - 1}"))
    nav.append(Button.inline(f"📄 {offset + 1}/{total}", data="noop"))
    if offset < total - 1:
        nav.append(Button.inline("Вперёд ▶", data=f"page:{offset + 1}"))
    buttons.append(nav)
    return buttons


def format_post_text(post, offset, total):
    """Сформировать текст превью поста."""
    post_type = post.get('post_type', 'rewrite')
    rewritten = post.get('rewritten_text')
    rewrite_info = ""
    if post_type == 'rewrite' and rewritten is not None:
        # Показываем ровно тот текст, который уйдёт в канал
        text = rewritten or "[Без текста — только медиа]"
        rewrite_info = "✨ Итоговая версия поста (рерайт готов)\n"
    else:
        text = post['text'] or "[Без текста — только медиа]"
        if post_type == 'rewrite':
            rewrite_info = "⏳ Рерайт готовится — пока показан оригинал\n"
    if len(text) > 650:
        text = text[:650] + "..."
    text = prepare_telegram_text(text)

    type_badge = "🔁 Репост" if post_type == 'repost' else "✏️ Рерайт"

    media_info = ""
    if post_type == 'repost':
        fwd_count = len(post.get('forward_msg_ids') or [])
        media_info = f"🔁 Пересылка: {fwd_count} сообщ."
    elif post['media']:
        media_info = f"🖼 Медиа: {len(post['media'])} файл(ов)"
    else:
        media_info = "📝 Без медиа"

    header = (
        f"📋 <b>Пост #{post['id']}</b>  •  {offset + 1} из {total}\n"
        f"🏷 Тип: <b>{type_badge}</b>\n"
        f"📅 {post['created_at']}\n"
        f"📡 Источник: <code>{post['source']}</code>\n"
        f"{media_info}\n"
        f"{rewrite_info}"
        f"{'─' * 30}\n\n"
    )
    return header + text


async def drop_old_preview(event, edit):
    """Удалить прежнюю карточку админа: ту, где нажали кнопку, и последнюю показанную."""
    ids = set()
    if edit:
        query = getattr(event, 'query', None)
        if getattr(query, 'msg_id', None):
            ids.add(query.msg_id)
    last_id = _last_preview_msg.pop(event.sender_id, None)
    if last_id:
        ids.add(last_id)
    if not ids:
        return
    try:
        await bot.delete_messages(event.chat_id, list(ids))
    except Exception as exc:
        logging.warning("cannot delete old preview %s: %s", ids, exc)


async def send_post_preview(event, offset=0, edit=False):
    """Показать карточку поста. Старую карточку удаляем: edit не может сменить медиа."""
    user_id = event.sender_id
    if user_id in _preview_busy:
        return
    _preview_busy.add(user_id)
    try:
        total = await get_pending_count()
        if total == 0:
            text = "📭 <b>Очередь пуста.</b>\nНовые посты появятся автоматически."
            await drop_old_preview(event, edit)
            await event.respond(text, parse_mode='html', buttons=MAIN_MENU)
            return

        if offset >= total:
            offset = total - 1
        if offset < 0:
            offset = 0

        posts = await get_pending_posts(limit=1, offset=offset)
        if not posts:
            text = "📭 <b>Очередь пуста.</b>"
            await drop_old_preview(event, edit)
            await event.respond(text, parse_mode='html', buttons=MAIN_MENU)
            return

        post = posts[0]
        preview_text = format_post_text(post, offset, total)
        buttons = build_post_buttons(post['id'], offset, total, post.get('post_type', 'rewrite'))

        await drop_old_preview(event, edit)

        # Всегда отправляем новое сообщение с правильным контентом
        first_media = post['media'][0] if post['media'] else None
        if first_media and os.path.exists(first_media):
            card = await event.respond(
                preview_text[:1024],
                file=first_media,
                parse_mode='html',
                buttons=buttons
            )
        else:
            card = await event.respond(preview_text, parse_mode='html', buttons=buttons)
        _last_preview_msg[user_id] = card.id
    finally:
        _preview_busy.discard(user_id)




# ══════════════════════════════════════════════════════
#  ФЕСТЫ: форматирование, ввод и карточки
# ══════════════════════════════════════════════════════

FEST_SKIP_WORDS = {"-", "–", "—", "－", "нет", "не", "no", "skip", "пропустить", "без", "без лого", "без логотипа"}
FEST_FIELD_LABELS = {
    "name": "Название",
    "description": "Описание",
    "link": "Telegram-ссылка",
    "date": "Дата",
    "logo": "Логотип",
}

def html_escape(value):
    return html.escape(str(value or ""), quote=True)

def normalize_festival_link(value):
    value = (value or "").strip()
    if value.lower() in FEST_SKIP_WORDS:
        return ""
    if value.startswith("@"):
        return "https://t.me/" + value[1:]
    if value.startswith("t.me/"):
        return "https://" + value
    if value.startswith("https://t.me/") or value.startswith("http://t.me/"):
        return value
    if re.fullmatch(r"[A-Za-z0-9_]{4,}", value):
        return "https://t.me/" + value
    return value

def parse_festival_date(value):
    value = (value or "").strip()
    formats = ("%Y-%m-%d", "%d.%m.%Y", "%Y.%m.%d", "%Y %m %d", "%d %m %Y", "%d/%m/%Y", "%Y/%m/%d")
    for fmt in formats:
        try:
            return datetime.datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            pass
    return None

def format_festival_date(value):
    try:
        return datetime.date.fromisoformat(value).strftime("%d.%m.%Y")
    except Exception:
        return html_escape(value or "дата не указана")

def festival_link_html(festival):
    name = html_escape(festival.get("name") or "Без названия")
    url = festival.get("telegram_url") or ""
    if url:
        return f'<a href="{html_escape(url)}">{name}</a>'
    return f"<b>{name}</b>"

def short_text(value, limit=420):
    value = (value or "").strip()
    if len(value) <= limit:
        return value
    return value[:limit - 3].rstrip() + "..."

def festival_image_path(festival):
    logo_path = festival.get("logo_path")
    if logo_path and os.path.exists(logo_path):
        return logo_path
    if os.path.exists(FEST_DEFAULT_LOGO_PATH):
        return FEST_DEFAULT_LOGO_PATH
    return None

async def save_festival_logo(event, festival_id=None):
    if not event.media:
        return None
    path = await event.download_media(file=FEST_LOGO_DIR)
    if not path:
        return None
    ext = os.path.splitext(path)[1] or ".jpg"
    stamp = int(datetime.datetime.now().timestamp())
    dest = os.path.join(FEST_LOGO_DIR, f"fest_{festival_id or event.sender_id}_{stamp}{ext}")
    if os.path.abspath(path) != os.path.abspath(dest):
        os.replace(path, dest)
    return dest

def build_festival_card_text(festival, title="🎪 Карточка феста"):
    description = html_escape(short_text(festival.get("description") or "Описание не заполнено."))
    link = festival_link_html(festival)
    raw_link = festival.get("telegram_url") or "не указана"
    logo_note = "загружен" if festival.get("logo_path") else "будет использован 3.jpg по умолчанию"
    return (
        f"{title}\n\n"
        f"🏷 <b>Название:</b> {html_escape(festival.get('name') or 'не указано')}\n"
        f"📅 <b>Дата:</b> {format_festival_date(festival.get('event_date'))}\n"
        f"🔗 <b>Канал:</b> {html_escape(raw_link)}\n"
        f"🖼 <b>Логотип:</b> {logo_note}\n\n"
        f"📝 <b>Описание:</b>\n{description}\n\n"
        f"Как будет в посте: {link}"
    )

def festival_edit_buttons(festival_id):
    return [
        [
            Button.inline("✏️ Название", data=f"fest:edit:{festival_id}:name"),
            Button.inline("📅 Дата", data=f"fest:edit:{festival_id}:date"),
        ],
        [
            Button.inline("🔗 Канал", data=f"fest:edit:{festival_id}:link"),
            Button.inline("🖼 Лого", data=f"fest:edit:{festival_id}:logo"),
        ],
        [Button.inline("📝 Описание", data=f"fest:edit:{festival_id}:description")],
        [Button.inline("🗑 Удалить", data=f"fest:delete:{festival_id}")],
        [Button.inline("◀ К списку фестов", data="fest:list")],
    ]

def festival_new_buttons():
    return [
        [Button.inline("✅ Готово", data="fest:save_new")],
        [
            Button.inline("✏️ Название", data="fest:newedit:name"),
            Button.inline("📅 Дата", data="fest:newedit:date"),
        ],
        [
            Button.inline("🔗 Канал", data="fest:newedit:link"),
            Button.inline("🖼 Лого", data="fest:newedit:logo"),
        ],
        [Button.inline("📝 Описание", data="fest:newedit:description")],
        [Button.inline("❌ Отмена", data="fest:cancel_new")],
    ]

async def send_festival_photo_or_text(event, festival, text, buttons):
    image = festival_image_path(festival)
    if image:
        try:
            await event.respond(text, file=image, parse_mode='html', buttons=buttons)
        except Exception:
            await bot.send_file(event.chat_id, image, caption=text, parse_mode='html', buttons=buttons)
    else:
        await event.respond(text, parse_mode='html', buttons=buttons)

async def show_festivals(event, edit=False):
    today = datetime.date.today().isoformat()
    festivals = await get_upcoming_festivals(today)
    lines = ["🎪 <b>Фесты</b>\n"]
    buttons = []
    if festivals:
        lines.append("Добавленные фестивали:")
        for fest in festivals:
            lines.append(f"• {festival_link_html(fest)} — <b>{format_festival_date(fest['event_date'])}</b>")
            label = f"{fest['name'][:28]} — {format_festival_date(fest['event_date'])}"
            buttons.append([Button.inline(label, data=f"fest:view:{fest['id']}")])
        buttons.append([Button.inline("📢 Опубликовать дайджест сейчас", data="fest:publish_digest")])
    else:
        lines.append("Пока список пуст. Добавьте первый фест.")
    buttons.append([Button.inline("➕ Добавить фест", data="fest:add")])
    buttons.append([Button.inline("◀ В меню", data="fest:back_main")])
    text = "\n".join(lines)
    if edit:
        try:
            await event.edit(text, parse_mode='html', buttons=buttons)
        except Exception:
            await event.respond(text, parse_mode='html', buttons=buttons)
    else:
        await event.respond(text, parse_mode='html', buttons=buttons)

async def show_festival_card(event, festival_id):
    fest = await get_festival(festival_id)
    if not fest:
        await event.respond("⚠️ Фест не найден или уже удалён.", buttons=MAIN_MENU)
        return
    await send_festival_photo_or_text(event, fest, build_festival_card_text(fest), festival_edit_buttons(festival_id))

async def prompt_festival_step(event, state):
    step = state["step"]
    if step == "name":
        msg = "🏷 Отправьте название фестиваля."
    elif step == "description":
        msg = "📝 Отправьте короткое описание фестиваля. Можно написать <code>-</code>, если описания пока нет."
    elif step == "link":
        msg = "🔗 Отправьте ссылку на Telegram-канал фестиваля: @username или https://t.me/username. Можно <code>-</code>, если ссылки нет."
    elif step == "logo":
        msg = "🖼 Отправьте картинку/логотип фестиваля. Можно написать <code>-</code>, тогда будет использован 3.jpg по умолчанию."
    elif step == "date":
        msg = "📅 Отправьте дату проведения: <code>ГГГГ-ММ-ДД</code> или <code>ДД.ММ.ГГГГ</code>."
    else:
        msg = "Отправьте значение."
    await event.respond(msg + "\n\n<i>/cancel — отменить</i>", parse_mode='html')

async def show_new_festival_preview(event, state):
    festival = dict(state.get("data") or {})
    await send_festival_photo_or_text(event, festival, build_festival_card_text(festival, title="🎪 Новый фест — проверьте карточку"), festival_new_buttons())

def festival_state_for_edit(festival_id, field):
    return {"type": "festival_edit", "festival_id": festival_id, "step": field, "data": {}}

async def handle_festival_input(event, state):
    user_id = event.sender_id
    text = (event.raw_text or event.text or "").strip()
    state_type = state.get("type")
    step = state.get("step")
    data = dict(state.get("data") or {})
    if state_type == "festival_new":
        if step == "name":
            if not text or text.startswith("/"):
                pending_input[user_id] = state
                await event.respond("❌ Название не должно быть пустым.")
                return
            data["name"] = text
            state.update({"step": "description", "data": data})
            pending_input[user_id] = state
            await prompt_festival_step(event, state)
            return
        if step == "description":
            data["description"] = "" if text.lower() in FEST_SKIP_WORDS else text
            state.update({"step": "link", "data": data})
            pending_input[user_id] = state
            await prompt_festival_step(event, state)
            return
        if step == "link":
            data["telegram_url"] = normalize_festival_link(text)
            state.update({"step": "logo", "data": data})
            pending_input[user_id] = state
            await prompt_festival_step(event, state)
            return
        if step == "logo":
            if event.media:
                logo_path = await save_festival_logo(event)
                if not logo_path:
                    pending_input[user_id] = state
                    await event.respond("❌ Не получилось скачать картинку. Отправьте ещё раз или напишите <code>-</code>.", parse_mode='html')
                    return
                data["logo_path"] = logo_path
            elif text.lower() in FEST_SKIP_WORDS:
                data["logo_path"] = None
            else:
                pending_input[user_id] = state
                await event.respond("❌ Отправьте картинку или напишите <code>-</code> для лого по умолчанию.", parse_mode='html')
                return
            state.update({"step": "date", "data": data})
            pending_input[user_id] = state
            await prompt_festival_step(event, state)
            return
        if step == "date":
            event_date = parse_festival_date(text)
            if not event_date:
                pending_input[user_id] = state
                await event.respond("❌ Не понял дату. Пример: <code>2026-10-05</code> или <code>05.10.2026</code>.", parse_mode='html')
                return
            data["event_date"] = event_date
            state.update({"step": "confirm", "data": data})
            pending_input[user_id] = state
            await show_new_festival_preview(event, state)
            return
    if state_type == "festival_edit":
        festival_id = state.get("festival_id")
        fest = await get_festival(festival_id)
        if not fest:
            pending_input.pop(user_id, None)
            await event.respond("⚠️ Фест уже удалён.", buttons=MAIN_MENU)
            return
        updates = {}
        if step == "name":
            if not text or text.startswith("/"):
                pending_input[user_id] = state
                await event.respond("❌ Название не должно быть пустым.")
                return
            updates["name"] = text
        elif step == "description":
            updates["description"] = "" if text.lower() in FEST_SKIP_WORDS else text
        elif step == "link":
            updates["telegram_url"] = normalize_festival_link(text)
        elif step == "date":
            event_date = parse_festival_date(text)
            if not event_date:
                pending_input[user_id] = state
                await event.respond("❌ Не понял дату. Пример: <code>2026-10-05</code> или <code>05.10.2026</code>.", parse_mode='html')
                return
            updates["event_date"] = event_date
        elif step == "logo":
            if event.media:
                updates["logo_path"] = await save_festival_logo(event, festival_id=festival_id)
            elif text.lower() in FEST_SKIP_WORDS:
                updates["logo_path"] = None
            else:
                pending_input[user_id] = state
                await event.respond("❌ Отправьте картинку или напишите <code>-</code>, чтобы использовать 3.jpg.", parse_mode='html')
                return
        await update_festival(festival_id, **updates)
        pending_input.pop(user_id, None)
        await event.respond("✅ Фест обновлён.")
        await show_festival_card(event, festival_id)
        return
    pending_input.pop(user_id, None)
    await event.respond("⚠️ Неизвестное действие, начните заново.", buttons=MAIN_MENU)


# ══════════════════════════════════════════════════════
#  ОБРАБОТЧИКИ ГЛАВНОГО МЕНЮ
# ══════════════════════════════════════════════════════

@bot.on(events.NewMessage(pattern=r'^/(?:start|menu)$'))
async def start_handler(event):
    pending_input.pop(event.sender_id, None)
    if await is_admin(event.sender_id):
        await send_main_menu(event)
    else:
        await event.respond(f"⛔ Доступ запрещен. Ваш ID: <code>{event.sender_id}</code>", parse_mode='html')


@bot.on(events.NewMessage(pattern='📋 Очередь'))
async def queue_handler(event):
    pending_input.pop(event.sender_id, None)
    if not await is_admin(event.sender_id):
        return
    await send_post_preview(event, offset=0, edit=False)


@bot.on(events.NewMessage(pattern='📊 Статистика'))
async def stats_handler(event):
    pending_input.pop(event.sender_id, None)
    if not await is_admin(event.sender_id):
        return
    async with aiosqlite.connect(DB_NAME) as db:
        pending = (await (await db.execute("SELECT COUNT(*) FROM queue WHERE status = 'pending'")).fetchone())[0]
        published = (await (await db.execute("SELECT COUNT(*) FROM queue WHERE status = 'published'")).fetchone())[0]
        spam_count = (await (await db.execute("SELECT COUNT(*) FROM spam_words")).fetchone())[0]
    fest_count = len(await get_upcoming_festivals(datetime.date.today().isoformat()))
    await event.respond(
        f"📊 <b>Статистика</b>\n\n"
        f"📋 В очереди: <b>{pending}</b>\n"
        f"✅ Опубликовано: <b>{published}</b>\n"
        f"🚫 Спам-слов в фильтре: <b>{spam_count}</b>\n"
        f"🎪 Фестов в списке: <b>{fest_count}</b>",
        parse_mode='html', buttons=MAIN_MENU
    )


@bot.on(events.NewMessage(pattern='🔍 Спам-слова'))
async def spam_words_list_handler(event):
    pending_input.pop(event.sender_id, None)
    if not await is_admin(event.sender_id):
        return
    words = await get_spam_words()
    if words:
        words_text = ", ".join(f"<code>{w}</code>" for w in words[:50])
        count_note = f"\n\n<i>Показано {min(50, len(words))} из {len(words)}</i>" if len(words) > 50 else ""
        await event.respond(
            f"🚫 <b>Спам-фильтр ({len(words)} слов):</b>\n\n{words_text}{count_note}",
            parse_mode='html', buttons=MAIN_MENU
        )
    else:
        await event.respond("🚫 Спам-фильтр пуст.", buttons=MAIN_MENU)




@bot.on(events.NewMessage(pattern=r'^(?:🎪\ufe0f?\s*)?Фесты\s*$'))
async def festivals_menu_handler(event):
    pending_input.pop(event.sender_id, None)
    if not await is_admin(event.sender_id):
        return
    await show_festivals(event, edit=False)

@bot.on(events.NewMessage(pattern='⚙️'))
async def settings_handler(event):
    pending_input.pop(event.sender_id, None)
    if not await is_admin(event.sender_id):
        return
    await event.respond(
        "⚙️ <b>Настройки</b>\n\nВыберите раздел:",
        parse_mode='html', buttons=SETTINGS_MENU
    )




# ══════════════════════════════════════════════════════
#  CALLBACK: ФЕСТЫ
# ══════════════════════════════════════════════════════

@bot.on(events.CallbackQuery(pattern=b'fest:list'))
async def festivals_list_callback(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    await show_festivals(event, edit=True)
    await event.answer()

@bot.on(events.CallbackQuery(pattern=b'fest:publish_digest'))
async def fest_publish_digest_callback(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    await set_force_publish_fest_digest(True)
    await event.answer("📢 Команда на публикацию дайджеста отправлена! Пост выйдет в течение минуты.", alert=True)

@bot.on(events.CallbackQuery(pattern=b'fest:back_main'))
async def festivals_back_main_callback(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    await event.edit(MAIN_MENU_TEXT, parse_mode='html', buttons=MAIN_MENU)
    await event.answer()

@bot.on(events.CallbackQuery(pattern=b'fest:add'))
async def festival_add_callback(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    pending_input[event.sender_id] = {"type": "festival_new", "step": "name", "data": {}}
    await event.answer()
    await prompt_festival_step(event, pending_input[event.sender_id])

@bot.on(events.CallbackQuery(pattern=rb'fest:view:(\d+)'))
async def festival_view_callback(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    festival_id = int(event.pattern_match.group(1))
    await event.answer()
    await show_festival_card(event, festival_id)

@bot.on(events.CallbackQuery(pattern=rb'fest:edit:(\d+):(name|description|link|date|logo)'))
async def festival_edit_callback(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    festival_id = int(event.pattern_match.group(1))
    field = event.pattern_match.group(2).decode()
    pending_input[event.sender_id] = festival_state_for_edit(festival_id, field)
    await event.answer()
    await prompt_festival_step(event, pending_input[event.sender_id])

@bot.on(events.CallbackQuery(pattern=rb'fest:newedit:(name|description|link|date|logo)'))
async def festival_new_edit_callback(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    field = event.pattern_match.group(1).decode()
    state = pending_input.get(event.sender_id)
    if not isinstance(state, dict) or state.get("type") != "festival_new":
        state = {"type": "festival_new", "step": field, "data": {}}
    state["step"] = field
    pending_input[event.sender_id] = state
    await event.answer()
    await prompt_festival_step(event, state)

@bot.on(events.CallbackQuery(pattern=b'fest:save_new'))
async def festival_save_new_callback(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    state = pending_input.get(event.sender_id)
    data = dict(state.get("data") or {}) if isinstance(state, dict) else {}
    if not data.get("name") or not data.get("event_date"):
        await event.answer("Заполните название и дату", alert=True)
        return
    festival_id = await add_festival(data.get("name"), data.get("description", ""), data.get("telegram_url", ""), data.get("event_date"), data.get("logo_path"))
    pending_input.pop(event.sender_id, None)
    await event.answer("Фест сохранён", alert=True)
    await event.respond("✅ Фест сохранён.")
    await show_festival_card(event, festival_id)

@bot.on(events.CallbackQuery(pattern=b'fest:cancel_new'))
async def festival_cancel_new_callback(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    pending_input.pop(event.sender_id, None)
    await event.edit("❌ Добавление феста отменено.", buttons=[[Button.inline("◀ К списку фестов", data="fest:list")]])
    await event.answer()

@bot.on(events.CallbackQuery(pattern=rb'fest:delete:(\d+)'))
async def festival_delete_callback(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    festival_id = int(event.pattern_match.group(1))
    ok = await delete_festival(festival_id)
    await event.answer("Удалено" if ok else "Не найдено", alert=True)
    await show_festivals(event, edit=False)


# ══════════════════════════════════════════════════════
#  CALLBACK: ПОСТЫ (удалить, спам, опубликовать, листать)
# ══════════════════════════════════════════════════════

@bot.on(events.CallbackQuery(pattern=b'noop'))
async def noop_handler(event):
    await event.answer()


@bot.on(events.CallbackQuery(pattern=rb'page:(\d+)'))
async def page_handler(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    offset = int(event.pattern_match.group(1))
    await send_post_preview(event, offset=offset, edit=True)
    await event.answer()


@bot.on(events.CallbackQuery(pattern=rb'del:(\d+):(\d+)'))
async def delete_callback_handler(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    post_id = int(event.pattern_match.group(1))
    offset = int(event.pattern_match.group(2))

    # delete_post() сам удаляет папку queue_data/post_{id}/
    await delete_post(post_id)
    await event.answer(f"🗑 Пост #{post_id} удалён")

    total = await get_pending_count()
    if offset >= total and offset > 0:
        offset = total - 1
    await send_post_preview(event, offset=offset, edit=True)


@bot.on(events.CallbackQuery(pattern=rb'spam:(\d+):(\d+)'))
async def spam_callback_handler(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    post_id = int(event.pattern_match.group(1))
    offset = int(event.pattern_match.group(2))

    post = await get_post_by_id(post_id)
    new_words = []
    if post and post['text']:
        extracted = extract_spam_words(post['text'])
        if extracted:
            await add_spam_words(extracted)
            new_words = extracted

    # delete_post() сам удаляет папку queue_data/post_{id}/
    await delete_post(post_id)

    if new_words:
        await event.answer(f"🚫 Спам! +{len(new_words)} слов", alert=True)
    else:
        await event.answer("🚫 Пост удалён (новых спам-слов не найдено)", alert=True)

    total = await get_pending_count()
    if offset >= total and offset > 0:
        offset = total - 1
    await send_post_preview(event, offset=offset, edit=True)


@bot.on(events.CallbackQuery(pattern=rb'pub:(\d+)'))
async def publish_callback_handler(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    post_id = int(event.pattern_match.group(1))

    post = await get_post_by_id(post_id)
    if not post:
        await event.answer("❌ Пост не найден")
        return

    await set_force_publish(True, post_id)
    await event.answer(f"🚀 Пост #{post_id} — публикация с рерайтом в течение минуты!", alert=True)


@bot.on(events.CallbackQuery(pattern=rb'pub_raw:(\d+)'))
async def publish_raw_callback_handler(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    post_id = int(event.pattern_match.group(1))

    post = await get_post_by_id(post_id)
    if not post:
        await event.answer("❌ Пост не найден")
        return

    await set_force_publish(True, post_id, skip_rewrite=True)
    await event.answer(f"📝 Пост #{post_id} — публикация БЕЗ рерайта в течение минуты!", alert=True)


# ══════════════════════════════════════════════════════
#  CALLBACK: НАСТРОЙКИ ⚙️
# ══════════════════════════════════════════════════════

@bot.on(events.CallbackQuery(pattern=b'settings:back'))
async def settings_back_handler(event):
    if not await is_admin(event.sender_id):
        return
    await event.edit(
        MAIN_MENU_TEXT,
        parse_mode='html',
        buttons=MAIN_MENU
    )
    await event.answer()


# ── Источники с ИИ / Репосты ──

@bot.on(events.CallbackQuery(pattern=b'settings:sources_rewrite'))
async def sources_rewrite_handler(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    await show_sources_by_type(event, source_type='rewrite', edit=True)
    await event.answer()


@bot.on(events.CallbackQuery(pattern=b'settings:sources_repost'))
async def sources_repost_handler(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    await show_sources_by_type(event, source_type='repost', edit=True)
    await event.answer()


async def show_sources_by_type(event, source_type, edit=False):
    """Показать список источников определённого типа с кнопками управления."""
    from database import get_sources_by_type
    channels = await get_sources_by_type(source_type)

    if source_type == 'rewrite':
        title = "✏️ Источники с ИИ"
        desc = "AI рерайт текста + премодерка; автопубликация по 1 посту в 9/13/17/21 МСК"
    else:
        title = "🔁 Репосты"
        desc = "Пересылка без изменений (после модерации)"

    text = f"{title}\n"
    text += f"<i>{desc}</i>\n\n"

    if channels:
        for i, ch in enumerate(channels, 1):
            text += f"{i}. <code>{ch}</code>\n"
    else:
        text += "<i>Список пуст</i>\n"

    text += f"\n📊 Каналов: <b>{len(channels)}</b>"

    buttons = []
    for ch in channels:
        short_name = ch[:20] if len(ch) > 20 else ch
        buttons.append([Button.inline(f"❌ {short_name}", data=f"src_del:{source_type}:{ch}")])

    buttons.append([Button.inline("➕ Добавить канал", data=f"src_add:{source_type}")])
    buttons.append([Button.inline("🔄 Применить (перезапуск listener)", data="src_apply")])
    buttons.append([Button.inline("◀ Назад", data="settings:back_settings")])

    if edit:
        try:
            await event.edit(text, parse_mode='html', buttons=buttons)
        except Exception:
            await event.respond(text, parse_mode='html', buttons=buttons)
    else:
        await event.respond(text, parse_mode='html', buttons=buttons)


@bot.on(events.CallbackQuery(pattern=b'settings:back_settings'))
async def back_to_settings_handler(event):
    if not await is_admin(event.sender_id):
        return
    await event.edit(
        "⚙️ <b>Настройки</b>\n\nВыберите раздел:",
        parse_mode='html', buttons=SETTINGS_MENU
    )
    await event.answer()


@bot.on(events.CallbackQuery(pattern=rb'src_del:(rewrite|repost):(.+)'))
async def source_delete_handler(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    source_type = event.pattern_match.group(1).decode('utf-8')
    channel = event.pattern_match.group(2).decode('utf-8')
    ok = await remove_source(channel)
    if ok:
        await event.answer(f"❌ Канал {channel} удалён")
    else:
        await event.answer("Канал не найден")
    await show_sources_by_type(event, source_type=source_type, edit=True)


@bot.on(events.CallbackQuery(pattern=rb'src_add:(rewrite|repost)'))
async def source_add_handler(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    source_type = event.pattern_match.group(1).decode('utf-8')
    pending_input[event.sender_id] = f"add_source:{source_type}"
    type_label = "Источники с ИИ" if source_type == 'rewrite' else "Репосты"
    await event.edit(
        f"📡 <b>Добавление канала → {type_label}</b>\n\n"
        "Отправьте @username канала или ссылку.\n"
        "Например: <code>@animetarakans</code>\n\n"
        "<i>Для отмены отправьте /cancel</i>",
        parse_mode='html'
    )
    await event.answer()


@bot.on(events.CallbackQuery(pattern=b'src_apply'))
async def source_apply_handler(event):
    """Перезапустить listener.py для применения новых источников."""
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return

    await event.answer("🔄 Перезапускаю listener...", alert=True)

    try:
        # Убиваем старый процесс listener (если есть)
        if sys.platform == 'win32':
            await asyncio.to_thread(
                subprocess.run,
                'taskkill /F /FI "WINDOWTITLE eq listener*" >nul 2>&1 & '
                'start "listener" /min python listener.py',
                shell=True,
                cwd=os.path.dirname(__file__) or '.',
                check=True
            )
        else:
            await asyncio.to_thread(
                subprocess.run,
                ['sudo', '-n', '/usr/bin/systemctl', 'restart', 'anime-forwarder-listener.service'],
                cwd=os.path.dirname(__file__) or '.',
                check=True,
                capture_output=True,
                text=True
            )

        await event.edit(
            "✅ <b>Listener перезапущен!</b>\n\n"
            "Новые каналы-источники активны.",
            parse_mode='html',
            buttons=[[Button.inline("◀ Назад в настройки", data="settings:back_settings")]]
        )
    except subprocess.CalledProcessError as e:
        error_text = (e.stderr or e.stdout or str(e)).strip()
        if len(error_text) > 500:
            error_text = error_text[:500] + "..."
        await event.edit(
            f"❌ <b>Ошибка перезапуска:</b>\n<code>{error_text}</code>\n\n"
            "Перезапустите listener.py вручную.",
            parse_mode='html',
            buttons=[[Button.inline("◀ Назад в настройки", data="settings:back_settings")]]
        )
    except Exception as e:
        await event.edit(
            f"❌ <b>Ошибка перезапуска:</b>\n<code>{e}</code>\n\n"
            "Перезапустите listener.py вручную.",
            parse_mode='html',
            buttons=[[Button.inline("◀ Назад в настройки", data="settings:back_settings")]]
        )


# ── Админы ──

@bot.on(events.CallbackQuery(pattern=b'settings:admins'))
async def admins_menu_handler(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    await show_admins(event, edit=True)
    await event.answer()


async def show_admins(event, edit=False):
    """Показать список админов с кнопками управления."""
    admins = await get_all_admins()

    text = "👤 <b>Администраторы</b>\n\n"
    for a in admins:
        role = "👑 Главный" if a['is_main'] else "👤 Суб-админ"
        text += f"• <code>{a['user_id']}</code> — {role}\n"

    if not admins:
        text += "<i>Список пуст</i>\n"

    text += f"\n📊 Всего: <b>{len(admins)}</b>"

    buttons = []
    # Кнопки удаления только для суб-админов
    for a in admins:
        if not a['is_main']:
            buttons.append([
                Button.inline(f"❌ Удалить {a['user_id']}", data=f"adm_del:{a['user_id']}")
            ])

    buttons.append([Button.inline("➕ Добавить админа", data="adm_add")])
    buttons.append([Button.inline("◀ Назад", data="settings:back_settings")])

    if edit:
        try:
            await event.edit(text, parse_mode='html', buttons=buttons)
        except Exception:
            await event.respond(text, parse_mode='html', buttons=buttons)
    else:
        await event.respond(text, parse_mode='html', buttons=buttons)


@bot.on(events.CallbackQuery(pattern=rb'adm_del:(\d+)'))
async def admin_delete_handler(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    user_id = int(event.pattern_match.group(1))
    ok = await remove_admin(user_id)
    if ok:
        await load_admin_ids()  # обновляем кэш
        await event.answer(f"❌ Админ {user_id} удалён")
    else:
        await event.answer("Невозможно удалить (главный админ или не найден)")
    await show_admins(event, edit=True)


@bot.on(events.CallbackQuery(pattern=b'adm_add'))
async def admin_add_handler(event):
    if not await is_admin(event.sender_id):
        await event.answer("⛔ Нет доступа")
        return
    pending_input[event.sender_id] = "add_admin"
    await event.edit(
        "👤 <b>Добавление админа</b>\n\n"
        "Отправьте <b>User ID</b> нового админа (число).\n\n"
        "<i>Как узнать ID: пусть пользователь напишет боту /start — "
        "бот покажет его ID.</i>\n\n"
        "<i>Для отмены отправьте /cancel</i>",
        parse_mode='html'
    )
    await event.answer()


# ══════════════════════════════════════════════════════
#  ОБРАБОТЧИК ТЕКСТОВОГО ВВОДА (для добавления источников/админов)
# ══════════════════════════════════════════════════════

@bot.on(events.NewMessage(pattern='/cancel'))
async def cancel_handler(event):
    if event.sender_id in pending_input:
        pending_input.pop(event.sender_id, None)
        await event.respond("❌ Действие отменено.", buttons=MAIN_MENU)


@bot.on(events.NewMessage())
async def input_handler(event):
    """Обработка текстового ввода для добавления источников, админов и фестов."""
    text = (event.raw_text or event.text or "").strip()
    if text in MAIN_MENU_TEXTS:
        pending_input.pop(event.sender_id, None)
        return

    if event.sender_id not in pending_input:
        return
    if not await is_admin(event.sender_id):
        return

    action = pending_input.get(event.sender_id)
    if isinstance(action, dict) and str(action.get("type", "")).startswith("festival"):
        await handle_festival_input(event, action)
        return

    action = pending_input.pop(event.sender_id)

    if action.startswith("add_source:"):
        # Добавляем канал-источник с заранее известным типом
        source_type = action.split(":", 1)[1]  # 'rewrite' или 'repost'
        type_label = "Источники с ИИ" if source_type == 'rewrite' else "Репосты"

        if not text.startswith("@") and not text.startswith("https://"):
            if text and not text.startswith("/"):
                text = "@" + text
            else:
                await event.respond(
                    "❌ Неверный формат. Отправьте @username или ссылку.",
                    buttons=MAIN_MENU
                )
                return

        ok = await add_source(text, source_type=source_type)
        if ok:
            await event.respond(
                f"✅ Канал <code>{text}</code> добавлен в <b>{type_label}</b>!\n\n"
                "⚠️ <b>Не забудьте нажать «🔄 Применить»</b>,\n"
                "чтобы listener начал слушать новый канал.",
                parse_mode='html', buttons=MAIN_MENU
            )
        else:
            await event.respond(
                f"⚠️ Канал <code>{text}</code> уже в списке.",
                parse_mode='html', buttons=MAIN_MENU
            )

    elif action == "add_admin":
        # Добавляем админа
        try:
            new_admin_id = int(text)
        except ValueError:
            await event.respond(
                "❌ User ID должен быть числом. Попробуйте снова через ⚙️ → Админы.",
                buttons=MAIN_MENU
            )
            return

        ok = await add_admin(new_admin_id)
        if ok:
            await load_admin_ids()  # обновляем кэш
            delivered, _ = await send_menu_to_admin(
                new_admin_id,
                "✅ Вам выдан доступ к админ-панели MUZA.\n\n" + MAIN_MENU_TEXT,
            )
            delivery_note = (
                "\n\n📨 Кнопки меню отправлены новому админу."
                if delivered
                else "\n\n⚠️ Не смог сразу отправить ему кнопки. Пусть напишет боту /start или /menu."
            )
            await event.respond(
                f"✅ Админ <code>{new_admin_id}</code> добавлен!\n"
                "Теперь он имеет полный доступ к панели."
                f"{delivery_note}",
                parse_mode='html', buttons=MAIN_MENU
            )
        else:
            await event.respond(
                f"⚠️ Админ <code>{new_admin_id}</code> уже в списке.",
                parse_mode='html', buttons=MAIN_MENU
            )


# ══════════════════════════════════════════════════════
#  СПРАВКА
# ══════════════════════════════════════════════════════

@bot.on(events.NewMessage(pattern='ℹ️ Помощь'))
async def help_handler(event):
    await event.respond(
        "ℹ️ <b>Справка</b>\n\n"
        "📋 <b>Очередь</b> — листайте посты кнопками ◀ ▶\n"
        "  🗑 <b>Удалить</b> — убрать пост из очереди\n"
        "  🚫 <b>Спам</b> — удалить + добавить слова в фильтр\n"
        "  🚀 <b>Опубликовать</b> — немедленная публикация\n\n"
        "🔍 <b>Спам-слова</b> — текущий список фильтра\n"
        "📊 <b>Статистика</b> — счётчики постов\n"
        "⚙️ — управление источниками и админами\n\n"
        "<i>Авто-постинг: по 1 посту в 9/13/17/21 МСК, в очереди держатся 20 самых свежих.\n"
        "Спам-фильтр самообучается при нажатии 🚫.</i>",
        parse_mode='html', buttons=MAIN_MENU
    )


# ══════════════════════════════════════════════════════
#  ЗАПУСК
# ══════════════════════════════════════════════════════

async def keep_alive():
    """Периодический пинг для поддержки соединения."""
    while True:
        await asyncio.sleep(300)  # каждые 5 минут
        try:
            if not bot.is_connected():
                print("⚠️ Соединение потеряно, переподключаюсь...")
                await bot.connect()
                print("✅ Переподключено!")
            else:
                # Пинг через простой API-вызов
                await bot.get_me()
        except Exception as e:
            print(f"⚠️ Keep-alive ошибка: {e}")
            try:
                await bot.connect()
            except Exception:
                pass


async def startup():
    """Инициализация при запуске."""
    # Очищаем stale journal-файл
    journal = 'muza_admin_bot.session-journal'
    if os.path.exists(journal):
        try:
            os.remove(journal)
            print(f"🧹 Удалён stale {journal}")
        except OSError:
            pass

    # Подключаемся с retry
    for attempt in range(5):
        try:
            await bot.start(bot_token=BOT_TOKEN)
            break
        except Exception as e:
            print(f"⚠️ Попытка {attempt+1}/5 подключения: {e}")
            if attempt < 4:
                await asyncio.sleep(3)
            else:
                print("❌ Не удалось подключиться после 5 попыток")
                sys.exit(1)

    # Инициализация
    await init_db()
    await load_admin_ids()
    print(f"✅ Админ-бот запущен. Админы: {_admin_ids_cache}")

    # Запускаем keep-alive пинг
    asyncio.get_running_loop().create_task(keep_alive())


if __name__ == '__main__':
    bot.loop.run_until_complete(startup())
    bot.run_until_disconnected()
