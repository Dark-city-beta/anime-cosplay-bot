import asyncio
import re
import json
import os
import sys
import logging
import subprocess
import traceback
import aiosqlite
from telethon import TelegramClient, events, Button
from telethon.errors import FloodWaitError
from database import (
    init_db, set_force_publish, get_pending_posts, get_pending_count,
    get_post_by_id, delete_post, add_spam_words, get_spam_words,
    get_admin_ids, get_all_admins, add_admin, remove_admin,
    get_all_sources, get_all_sources_with_types, add_source, remove_source,
    DB_NAME
)

logging.basicConfig(level=logging.INFO)

with open("config.json", 'r', encoding='utf-8') as f:
    config = json.load(f)

BOT_TOKEN = config['bot_token']
MAIN_ADMIN_ID = config.get('admin_id')  # главный админ (резервный)

bot = TelegramClient(
    'muza_admin_bot',
    config['api_id'],
    config['api_hash'],
    connection_retries=10,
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
    return user_id in _admin_ids_cache

# Словарь для хранения состояний ввода (ожидание данных от админа)
pending_input = {}

# ─── Главное меню ───
MAIN_MENU = [
    [Button.text("📋 Очередь"), Button.text("📊 Статистика")],
    [Button.text("🔍 Спам-слова"), Button.text("⚙️")],
]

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
    text = post['text'] or "[Без текста — только медиа]"
    if len(text) > 800:
        text = text[:800] + "..."

    post_type = post.get('post_type', 'rewrite')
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
        f"{'─' * 30}\n\n"
    )
    return header + text


async def send_post_preview(event, offset=0, edit=False):
    """Отправить превью поста (новое сообщение или редактирование)."""
    total = await get_pending_count()
    if total == 0:
        text = "📭 <b>Очередь пуста.</b>\nНовые посты появятся автоматически."
        if edit:
            try:
                await event.delete()
            except Exception:
                pass
            await event.respond(text, parse_mode='html', buttons=MAIN_MENU)
        else:
            await event.respond(text, parse_mode='html', buttons=MAIN_MENU)
        return

    if offset >= total:
        offset = total - 1
    if offset < 0:
        offset = 0

    posts = await get_pending_posts(limit=1, offset=offset)
    if not posts:
        text = "📭 <b>Очередь пуста.</b>"
        if edit:
            try:
                await event.delete()
            except Exception:
                pass
        await event.respond(text, parse_mode='html', buttons=MAIN_MENU)
        return

    post = posts[0]
    preview_text = format_post_text(post, offset, total)
    buttons = build_post_buttons(post['id'], offset, total, post.get('post_type', 'rewrite'))

    # При навигации удаляем старое сообщение (edit не может сменить медиа)
    if edit:
        try:
            await event.delete()
        except Exception:
            pass

    # Всегда отправляем новое сообщение с правильным контентом
    if post['media']:
        first_media = post['media'][0]
        if os.path.exists(first_media):
            caption = preview_text[:1024]
            await event.respond(
                file=first_media,
                message=caption,
                parse_mode='html',
                buttons=buttons
            )
        else:
            await event.respond(preview_text, parse_mode='html', buttons=buttons)
    else:
        await event.respond(preview_text, parse_mode='html', buttons=buttons)


# ══════════════════════════════════════════════════════
#  ОБРАБОТЧИКИ ГЛАВНОГО МЕНЮ
# ══════════════════════════════════════════════════════

@bot.on(events.NewMessage(pattern='/start'))
async def start_handler(event):
    if await is_admin(event.sender_id):
        await event.respond(
            "👋 <b>Панель управления MUZA</b>\n\n"
            "📋 <b>Очередь</b> — обзор и модерация постов\n"
            "📊 <b>Статистика</b> — счётчики\n"
            "🔍 <b>Спам-слова</b> — просмотр фильтра\n"
            "⚙️ — настройки (источники, админы)",
            parse_mode='html', buttons=MAIN_MENU
        )
    else:
        await event.respond(f"⛔ Доступ запрещен. Ваш ID: <code>{event.sender_id}</code>", parse_mode='html')


@bot.on(events.NewMessage(pattern='📋 Очередь'))
async def queue_handler(event):
    if not await is_admin(event.sender_id):
        return
    await send_post_preview(event, offset=0, edit=False)


@bot.on(events.NewMessage(pattern='📊 Статистика'))
async def stats_handler(event):
    if not await is_admin(event.sender_id):
        return
    async with aiosqlite.connect(DB_NAME) as db:
        pending = (await (await db.execute("SELECT COUNT(*) FROM queue WHERE status = 'pending'")).fetchone())[0]
        published = (await (await db.execute("SELECT COUNT(*) FROM queue WHERE status = 'published'")).fetchone())[0]
        spam_count = (await (await db.execute("SELECT COUNT(*) FROM spam_words")).fetchone())[0]
    await event.respond(
        f"📊 <b>Статистика</b>\n\n"
        f"📋 В очереди: <b>{pending}</b>\n"
        f"✅ Опубликовано: <b>{published}</b>\n"
        f"🚫 Спам-слов в фильтре: <b>{spam_count}</b>",
        parse_mode='html', buttons=MAIN_MENU
    )


@bot.on(events.NewMessage(pattern='🔍 Спам-слова'))
async def spam_words_list_handler(event):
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


@bot.on(events.NewMessage(pattern='⚙️'))
async def settings_handler(event):
    if not await is_admin(event.sender_id):
        return
    await event.respond(
        "⚙️ <b>Настройки</b>\n\nВыберите раздел:",
        parse_mode='html', buttons=SETTINGS_MENU
    )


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
        "👋 <b>Панель управления MUZA</b>\n\nИспользуйте кнопки меню ниже.",
        parse_mode='html'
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
        desc = "AI рерайт текста + публикация по расписанию (каждые 2 часа)"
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
            subprocess.Popen(
                'taskkill /F /FI "WINDOWTITLE eq listener*" >nul 2>&1 & '
                'start "listener" /min python listener.py',
                shell=True, cwd=os.path.dirname(__file__) or '.'
            )
        else:
            subprocess.Popen(
                'systemctl --user restart anime-listener.service',
                shell=True, cwd=os.path.dirname(__file__) or '.'
            )

        await event.edit(
            "✅ <b>Listener перезапущен!</b>\n\n"
            "Новые каналы-источники активны.",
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
        del pending_input[event.sender_id]
        await event.respond("❌ Действие отменено.", buttons=MAIN_MENU)


@bot.on(events.NewMessage())
async def input_handler(event):
    """Обработка текстового ввода для добавления источников и админов."""
    if event.sender_id not in pending_input:
        return
    if not await is_admin(event.sender_id):
        return

    action = pending_input.pop(event.sender_id)
    text = event.text.strip()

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
            await event.respond(
                f"✅ Админ <code>{new_admin_id}</code> добавлен!\n"
                "Теперь он имеет полный доступ к панели.",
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
        "<i>Авто-постинг: каждые 2 часа, тишина 23:00–07:00 МСК.\n"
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