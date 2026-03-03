"""
handlers/user.py — User-facing handlers for the Anime Cosplay bot.

ConversationHandler flow:
  /start → Welcome → Apply → Nickname → TG Channel → Photos (x3) →
  Description → Tags → Confirm → Save to DB → Notify admin
"""

import os
import logging
from telegram import (
    Update, ReplyKeyboardMarkup, ReplyKeyboardRemove,
    KeyboardButton, InlineKeyboardButton, InlineKeyboardMarkup
)
from telegram.ext import (
    ContextTypes, ConversationHandler, CommandHandler,
    MessageHandler, CallbackQueryHandler, filters
)

from database import add_application, MEDIA_DIR

logger = logging.getLogger(__name__)

# Conversation states
(STATE_NICKNAME, STATE_CHANNEL, STATE_PHOTOS, STATE_DESCRIPTION,
 STATE_TAGS, STATE_CONFIRM, STATE_FEEDBACK) = range(7)


# ═══════════════════════════════════════════════════
#  /start
# ═══════════════════════════════════════════════════

async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Welcome message with main menu."""
    keyboard = ReplyKeyboardMarkup(
        [
            [KeyboardButton('📋 Подать заявку')],
            [KeyboardButton('📩 Обратная связь')],
        ],
        resize_keyboard=True
    )
    await update.message.reply_text(
        '🎌 <b>Добро пожаловать в бот Anime Cosplay!</b>\n\n'
        'Здесь ты можешь подать заявку на публикацию '
        'своего косплея в нашем канале.\n\n'
        '📋 Нажми <b>«Подать заявку»</b>, чтобы начать!',
        parse_mode='HTML',
        reply_markup=keyboard
    )
    return ConversationHandler.END


# ═══════════════════════════════════════════════════
#  APPLICATION FLOW
# ═══════════════════════════════════════════════════

async def apply_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start the application process — ask for nickname."""
    context.user_data.clear()
    context.user_data['photos'] = []

    await update.message.reply_text(
        '📋 <b>Заявка на участие</b>\n\n'
        'Шаг 1/6: Введи свой <b>ник / псевдоним</b>:',
        parse_mode='HTML',
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton('❌ Отмена')]],
            resize_keyboard=True
        )
    )
    return STATE_NICKNAME


async def receive_nickname(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive nickname, ask for TG channel."""
    nickname = update.message.text.strip()
    if len(nickname) > 100:
        await update.message.reply_text('⚠️ Ник слишком длинный (макс. 100 символов). Попробуй ещё:')
        return STATE_NICKNAME

    context.user_data['nickname'] = nickname

    await update.message.reply_text(
        f'✅ Ник: <b>{nickname}</b>\n\n'
        'Шаг 2/6: Отправь <b>ссылку на свой ТГ-канал</b>\n'
        '(формат: <code>https://t.me/username</code> или <code>@username</code>):',
        parse_mode='HTML'
    )
    return STATE_CHANNEL


async def receive_channel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive TG channel link, ask for photos."""
    text = update.message.text.strip()

    # Normalize channel link
    if text.startswith('@'):
        tg_channel = f'https://t.me/{text[1:]}'
    elif text.startswith('https://t.me/') or text.startswith('http://t.me/'):
        tg_channel = text
    elif text.startswith('t.me/'):
        tg_channel = f'https://{text}'
    else:
        await update.message.reply_text(
            '⚠️ Не похоже на ссылку на Telegram-канал.\n'
            'Отправь в формате <code>@username</code> или <code>https://t.me/username</code>:',
            parse_mode='HTML'
        )
        return STATE_CHANNEL

    context.user_data['tg_channel'] = tg_channel

    await update.message.reply_text(
        f'✅ Канал: {tg_channel}\n\n'
        'Шаг 3/6: Отправь <b>3 фотографии</b> своего косплея.\n'
        '📸 Можно по одной или все три сразу:',
        parse_mode='HTML'
    )
    return STATE_PHOTOS


async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive photos (up to 3)."""
    photos = context.user_data.get('photos', [])

    if update.message.photo:
        # Get the largest photo
        photo = update.message.photo[-1]
        photo_file = await photo.get_file()

        # Save to media directory
        user_id = update.effective_user.id
        user_dir = os.path.join(MEDIA_DIR, str(user_id))
        os.makedirs(user_dir, exist_ok=True)

        filename = f'photo_{len(photos) + 1}_{photo.file_unique_id}.jpg'
        filepath = os.path.join(user_dir, filename)
        await photo_file.download_to_drive(filepath)

        photos.append(filepath)
        context.user_data['photos'] = photos

        remaining = 3 - len(photos)
        if remaining > 0:
            await update.message.reply_text(
                f'📸 Фото {len(photos)}/3 принято! Осталось: {remaining}',
            )
            return STATE_PHOTOS
        else:
            await update.message.reply_text(
                '✅ Все 3 фото получены!\n\n'
                'Шаг 4/6: Напиши <b>описание</b> своего костюма/персонажа:',
                parse_mode='HTML'
            )
            return STATE_DESCRIPTION
    else:
        await update.message.reply_text('⚠️ Отправь фотографию, а не текст.')
        return STATE_PHOTOS


async def receive_description(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive description, ask for tags."""
    description = update.message.text.strip()
    if len(description) > 500:
        await update.message.reply_text('⚠️ Описание слишком длинное (макс. 500 символов). Сократи:')
        return STATE_DESCRIPTION

    context.user_data['description'] = description

    await update.message.reply_text(
        '✅ Описание сохранено!\n\n'
        'Шаг 5/6: Укажи <b>теги</b> (аниме, персонаж и т.д.)\n'
        'Через пробел или запятую, например: <code>наруто косплей аниме</code>',
        parse_mode='HTML'
    )
    return STATE_TAGS


async def receive_tags(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive tags, show confirmation."""
    tags = update.message.text.strip()
    context.user_data['tags'] = tags

    # Format tags for preview
    tag_list = [t.strip().lstrip('#') for t in tags.replace(',', ' ').split() if t.strip()]
    tags_preview = ' '.join(f'#{t}' for t in tag_list)

    data = context.user_data
    confirm_text = (
        '📋 <b>Проверь свою заявку:</b>\n\n'
        f'👤 Ник: <b>{data["nickname"]}</b>\n'
        f'📱 Канал: {data["tg_channel"]}\n'
        f'📸 Фото: {len(data["photos"])} шт.\n'
        f'📖 Описание: {data["description"]}\n'
        f'🏷️ Теги: {tags_preview}\n\n'
        'Всё верно?'
    )

    keyboard = ReplyKeyboardMarkup(
        [
            [KeyboardButton('✅ Отправить'), KeyboardButton('❌ Отмена')],
        ],
        resize_keyboard=True
    )

    await update.message.reply_text(confirm_text, parse_mode='HTML', reply_markup=keyboard)
    return STATE_CONFIRM


async def confirm_application(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Save application to DB and notify admin."""
    data = context.user_data
    user_id = update.effective_user.id

    # Save to database
    app_id = await add_application(
        user_id=user_id,
        nickname=data['nickname'],
        tg_channel=data['tg_channel'],
        photo1=data['photos'][0],
        photo2=data['photos'][1],
        photo3=data['photos'][2],
        description=data['description'],
        tags=data['tags']
    )

    logger.info(f"New application #{app_id} from user {user_id} ({data['nickname']})")

    # Notify admins
    import json
    config_path = os.path.join(os.path.dirname(os.path.dirname(__file__) or '.'), 'config.json')
    # Fallback — config could also be in the same dir
    if not os.path.exists(config_path):
        config_path = os.path.join(os.path.dirname(__file__) or '.', '..', 'config.json')

    with open(config_path, 'r', encoding='utf-8') as f:
        config = json.load(f)

    for admin_id in config.get('admin_ids', []):
        try:
            await context.bot.send_message(
                chat_id=admin_id,
                text=(
                    f'📬 <b>Новая заявка #{app_id}!</b>\n\n'
                    f'👤 Ник: {data["nickname"]}\n'
                    f'📱 Канал: {data["tg_channel"]}\n'
                    f'📖 {data["description"]}\n\n'
                    'Проверь в /admin'
                ),
                parse_mode='HTML'
            )
        except Exception as e:
            logger.error(f"Failed to notify admin {admin_id}: {e}")

    keyboard = ReplyKeyboardMarkup(
        [
            [KeyboardButton('📋 Подать заявку')],
            [KeyboardButton('📩 Обратная связь')],
        ],
        resize_keyboard=True
    )

    await update.message.reply_text(
        f'🎉 <b>Заявка #{app_id} отправлена!</b>\n\n'
        'Она попадёт к модератору. Мы уведомим тебя о результате! ✨',
        parse_mode='HTML',
        reply_markup=keyboard
    )

    context.user_data.clear()
    return ConversationHandler.END


async def cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancel the application flow."""
    context.user_data.clear()

    keyboard = ReplyKeyboardMarkup(
        [
            [KeyboardButton('📋 Подать заявку')],
            [KeyboardButton('📩 Обратная связь')],
        ],
        resize_keyboard=True
    )

    await update.message.reply_text(
        '❌ Заявка отменена. Можешь начать заново в любой момент!',
        reply_markup=keyboard
    )
    return ConversationHandler.END


# ═══════════════════════════════════════════════════
#  FEEDBACK
# ═══════════════════════════════════════════════════

async def feedback_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start feedback flow."""
    await update.message.reply_text(
        '📩 <b>Обратная связь</b>\n\n'
        'Напиши своё сообщение, и оно будет отправлено администратору:',
        parse_mode='HTML',
        reply_markup=ReplyKeyboardMarkup(
            [[KeyboardButton('❌ Отмена')]],
            resize_keyboard=True
        )
    )
    return STATE_FEEDBACK


async def receive_feedback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send feedback to admin."""
    text = update.message.text.strip()
    user = update.effective_user
    user_name = user.full_name or user.username or str(user.id)

    import json
    config_path = os.path.join(os.path.dirname(__file__) or '.', '..', 'config.json')
    with open(config_path, 'r', encoding='utf-8') as f:
        config = json.load(f)

    for admin_id in config.get('admin_ids', []):
        try:
            await context.bot.send_message(
                chat_id=admin_id,
                text=(
                    f'📩 <b>Обратная связь</b>\n\n'
                    f'От: {user_name} (ID: <code>{user.id}</code>)\n\n'
                    f'{text}'
                ),
                parse_mode='HTML'
            )
        except Exception as e:
            logger.error(f"Failed to send feedback to admin {admin_id}: {e}")

    keyboard = ReplyKeyboardMarkup(
        [
            [KeyboardButton('📋 Подать заявку')],
            [KeyboardButton('📩 Обратная связь')],
        ],
        resize_keyboard=True
    )

    await update.message.reply_text(
        '✅ Спасибо! Твоё сообщение отправлено администратору.',
        reply_markup=keyboard
    )
    return ConversationHandler.END


# ═══════════════════════════════════════════════════
#  BUILD CONVERSATION HANDLER
# ═══════════════════════════════════════════════════

def get_user_conversation_handler() -> ConversationHandler:
    """Build and return the user ConversationHandler."""

    cancel_handler = MessageHandler(
        filters.Regex('^❌ Отмена$'), cancel
    )

    return ConversationHandler(
        entry_points=[
            CommandHandler('start', start_command),
            MessageHandler(filters.Regex('^📋 Подать заявку$'), apply_start),
            MessageHandler(filters.Regex('^📩 Обратная связь$'), feedback_start),
        ],
        states={
            STATE_NICKNAME: [
                cancel_handler,
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_nickname),
            ],
            STATE_CHANNEL: [
                cancel_handler,
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_channel),
            ],
            STATE_PHOTOS: [
                cancel_handler,
                MessageHandler(filters.PHOTO, receive_photo),
                MessageHandler(filters.TEXT & ~filters.COMMAND,
                               lambda u, c: u.message.reply_text('⚠️ Отправь фотографию!')),
            ],
            STATE_DESCRIPTION: [
                cancel_handler,
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_description),
            ],
            STATE_TAGS: [
                cancel_handler,
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_tags),
            ],
            STATE_CONFIRM: [
                cancel_handler,
                MessageHandler(filters.Regex('^✅ Отправить$'), confirm_application),
            ],
            STATE_FEEDBACK: [
                cancel_handler,
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_feedback),
            ],
        },
        fallbacks=[
            CommandHandler('start', start_command),
            cancel_handler,
        ],
    )
