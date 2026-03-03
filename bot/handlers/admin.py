"""
handlers/admin.py — Admin panel for the Anime Cosplay bot.

Features:
  - View/paginate pending applications
  - Approve → schedule to next free 19:00 slot
  - Reject → send reason to cosplayer
  - Send feedback to cosplayer
  - Set monthly prize text
  - View stats
"""

import os
import json
import logging
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup
)
from telegram.ext import (
    ContextTypes, ConversationHandler, CommandHandler,
    MessageHandler, CallbackQueryHandler, filters
)

from database import (
    get_pending_applications, get_pending_count,
    get_application, approve_application, reject_application,
    get_scheduled_count, get_published_count,
    get_prize_text, set_prize_text, get_current_week
)

logger = logging.getLogger(__name__)

# Admin conversation states
ADMIN_REJECT_REASON = 100
ADMIN_PRIZE_INPUT = 101
ADMIN_FEEDBACK_INPUT = 102

# Load config
_config_path = os.path.join(os.path.dirname(__file__) or '.', '..', 'config.json')
with open(_config_path, 'r', encoding='utf-8') as _f:
    _config = json.load(_f)

ADMIN_IDS = _config.get('admin_ids', [])


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


# ═══════════════════════════════════════════════════
#  /admin — MAIN MENU
# ═══════════════════════════════════════════════════

async def admin_command(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show admin main menu."""
    user_id = update.effective_user.id
    if not is_admin(user_id):
        await update.message.reply_text('⛔ У тебя нет доступа.')
        return

    pending = await get_pending_count()
    scheduled = await get_scheduled_count()
    published = await get_published_count()
    week = await get_current_week()

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(f'📋 Заявки ({pending})', callback_data='adm_applications')],
        [InlineKeyboardButton('📊 Статистика', callback_data='adm_stats')],
        [InlineKeyboardButton('🎁 Приз месяца', callback_data='adm_prize')],
    ])

    await update.message.reply_text(
        '🛡️ <b>Админ-панель</b>\n\n'
        f'📋 Заявок на модерации: <b>{pending}</b>\n'
        f'📅 В очереди публикации: <b>{scheduled}</b>\n'
        f'📰 Опубликовано: <b>{published}</b>\n'
        f'📆 Текущая неделя: <b>{week}</b>',
        parse_mode='HTML',
        reply_markup=keyboard
    )


# ═══════════════════════════════════════════════════
#  CALLBACKS: APPLICATIONS
# ═══════════════════════════════════════════════════

async def applications_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show first pending application."""
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user.id):
        return

    context.user_data['admin_app_offset'] = 0
    await show_application(query, context, offset=0)


async def show_application(query, context, offset: int):
    """Display a pending application at the given offset."""
    total = await get_pending_count()

    if total == 0:
        await query.edit_message_text(
            '📋 Нет заявок на модерации! ✅',
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton('« Назад', callback_data='adm_back')]
            ])
        )
        return

    apps = await get_pending_applications(limit=1, offset=offset)
    if not apps:
        # Offset exceeded, go back to first
        offset = 0
        apps = await get_pending_applications(limit=1, offset=0)

    app = apps[0]
    app_id = app['id']
    context.user_data['admin_app_offset'] = offset
    context.user_data['admin_current_app_id'] = app_id

    # Format tags
    tag_list = [t.strip().lstrip('#') for t in app['tags'].replace(',', ' ').split() if t.strip()]
    tags_str = ' '.join(f'#{t}' for t in tag_list) if tag_list else '—'

    text = (
        f'📋 <b>Заявка #{app_id}</b> ({offset + 1}/{total})\n\n'
        f'👤 Ник: <b>{app["nickname"]}</b>\n'
        f'📱 Канал: {app["tg_channel"]}\n'
        f'📖 {app["description"]}\n'
        f'🏷️ {tags_str}\n'
        f'📅 Подана: {app["created_at"]}'
    )

    # Navigation + action buttons
    nav_buttons = []
    if offset > 0:
        nav_buttons.append(InlineKeyboardButton('◀️', callback_data='adm_app_prev'))
    nav_buttons.append(InlineKeyboardButton(f'{offset + 1}/{total}', callback_data='adm_noop'))
    if offset < total - 1:
        nav_buttons.append(InlineKeyboardButton('▶️', callback_data='adm_app_next'))

    keyboard = InlineKeyboardMarkup([
        nav_buttons,
        [
            InlineKeyboardButton('✅ Опубликовать', callback_data=f'adm_approve_{app_id}'),
            InlineKeyboardButton('❌ Отклонить', callback_data=f'adm_reject_{app_id}'),
        ],
        [
            InlineKeyboardButton('💬 Написать', callback_data=f'adm_msg_{app_id}'),
            InlineKeyboardButton('🖼 Фото', callback_data=f'adm_photos_{app_id}'),
        ],
        [InlineKeyboardButton('« Назад', callback_data='adm_back')],
    ])

    try:
        await query.edit_message_text(text, parse_mode='HTML', reply_markup=keyboard)
    except Exception:
        # If edit fails (e.g., media message), send new message
        await context.bot.send_message(
            chat_id=query.from_user.id,
            text=text, parse_mode='HTML', reply_markup=keyboard
        )


async def app_prev_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    offset = context.user_data.get('admin_app_offset', 0)
    offset = max(0, offset - 1)
    await show_application(query, context, offset)


async def app_next_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    offset = context.user_data.get('admin_app_offset', 0)
    offset += 1
    await show_application(query, context, offset)


async def photos_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send the 3 photos of the application."""
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user.id):
        return

    app_id = int(query.data.split('_')[-1])
    app = await get_application(app_id)
    if not app:
        await query.answer('Заявка не найдена', show_alert=True)
        return

    photos = [app['photo1'], app['photo2'], app['photo3']]
    for i, photo_path in enumerate(photos, 1):
        if os.path.exists(photo_path):
            with open(photo_path, 'rb') as f:
                await context.bot.send_photo(
                    chat_id=query.from_user.id,
                    photo=f,
                    caption=f'📸 Фото {i}/3 — {app["nickname"]}'
                )
        else:
            await context.bot.send_message(
                chat_id=query.from_user.id,
                text=f'⚠️ Фото {i} не найдено: {photo_path}'
            )


# ═══════════════════════════════════════════════════
#  APPROVE
# ═══════════════════════════════════════════════════

async def approve_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Approve an application — schedule to next free slot."""
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user.id):
        return

    app_id = int(query.data.split('_')[-1])
    app = await get_application(app_id)
    if not app:
        await query.answer('Заявка не найдена', show_alert=True)
        return

    scheduled_date = await approve_application(app_id)

    await query.edit_message_text(
        f'✅ <b>Заявка #{app_id} одобрена!</b>\n\n'
        f'👤 {app["nickname"]}\n'
        f'📅 Пост запланирован на: <b>{scheduled_date} в 19:00 МСК</b>',
        parse_mode='HTML',
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton('📋 Следующая заявка', callback_data='adm_applications')],
            [InlineKeyboardButton('« Меню', callback_data='adm_back')],
        ])
    )

    # Notify cosplayer
    try:
        await context.bot.send_message(
            chat_id=app['user_id'],
            text=(
                f'🎉 <b>Твоя заявка одобрена!</b>\n\n'
                f'📅 Твой пост будет опубликован <b>{scheduled_date}</b> в 19:00 МСК.\n'
                'Следи за нашим каналом! ✨'
            ),
            parse_mode='HTML'
        )
    except Exception as e:
        logger.error(f"Failed to notify user {app['user_id']}: {e}")


# ═══════════════════════════════════════════════════
#  REJECT
# ═══════════════════════════════════════════════════

async def reject_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start reject flow — ask for reason."""
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user.id):
        return

    app_id = int(query.data.split('_')[-1])
    context.user_data['admin_reject_app_id'] = app_id

    await query.edit_message_text(
        f'❌ <b>Отклонение заявки #{app_id}</b>\n\n'
        'Напиши причину отклонения:',
        parse_mode='HTML'
    )
    return ADMIN_REJECT_REASON


async def receive_reject_reason(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receive reject reason and save."""
    reason = update.message.text.strip()
    app_id = context.user_data.get('admin_reject_app_id')

    if not app_id:
        await update.message.reply_text('⚠️ Ошибка. Попробуй ещё раз через /admin')
        return ConversationHandler.END

    app = await get_application(app_id)
    if not app:
        await update.message.reply_text('⚠️ Заявка не найдена.')
        return ConversationHandler.END

    await reject_application(app_id, reason)

    await update.message.reply_text(
        f'❌ <b>Заявка #{app_id} отклонена.</b>\n'
        f'Причина: {reason}',
        parse_mode='HTML'
    )

    # Notify cosplayer
    try:
        await context.bot.send_message(
            chat_id=app['user_id'],
            text=(
                f'😔 <b>Твоя заявка отклонена</b>\n\n'
                f'Причина: {reason}\n\n'
                'Ты можешь подать новую заявку в любое время!'
            ),
            parse_mode='HTML'
        )
    except Exception as e:
        logger.error(f"Failed to notify user {app['user_id']}: {e}")

    context.user_data.pop('admin_reject_app_id', None)
    return ConversationHandler.END


# ═══════════════════════════════════════════════════
#  FEEDBACK TO COSPLAYER
# ═══════════════════════════════════════════════════

async def msg_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Start feedback to cosplayer flow."""
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user.id):
        return

    app_id = int(query.data.split('_')[-1])
    context.user_data['admin_msg_app_id'] = app_id

    app = await get_application(app_id)
    if not app:
        await query.answer('Заявка не найдена', show_alert=True)
        return

    await query.edit_message_text(
        f'💬 <b>Сообщение для {app["nickname"]}</b>\n\n'
        'Напиши текст:',
        parse_mode='HTML'
    )
    return ADMIN_FEEDBACK_INPUT


async def receive_admin_feedback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Send admin's message to cosplayer."""
    text = update.message.text.strip()
    app_id = context.user_data.get('admin_msg_app_id')

    if not app_id:
        await update.message.reply_text('⚠️ Ошибка. Попробуй через /admin')
        return ConversationHandler.END

    app = await get_application(app_id)
    if not app:
        await update.message.reply_text('⚠️ Заявка не найдена.')
        return ConversationHandler.END

    try:
        await context.bot.send_message(
            chat_id=app['user_id'],
            text=(
                f'💬 <b>Сообщение от модератора:</b>\n\n'
                f'{text}'
            ),
            parse_mode='HTML'
        )
        await update.message.reply_text('✅ Cообщение отправлено!')
    except Exception as e:
        await update.message.reply_text(f'⚠️ Не удалось отправить: {e}')

    context.user_data.pop('admin_msg_app_id', None)
    return ConversationHandler.END


# ═══════════════════════════════════════════════════
#  STATS
# ═══════════════════════════════════════════════════

async def stats_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user.id):
        return

    pending = await get_pending_count()
    scheduled = await get_scheduled_count()
    published = await get_published_count()
    week = await get_current_week()
    prize = await get_prize_text()

    await query.edit_message_text(
        '📊 <b>Статистика</b>\n\n'
        f'📋 На модерации: <b>{pending}</b>\n'
        f'📅 В очереди: <b>{scheduled}</b>\n'
        f'📰 Опубликовано: <b>{published}</b>\n'
        f'📆 Неделя: <b>{week}</b>\n'
        f'🎁 Приз: <i>{prize}</i>',
        parse_mode='HTML',
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton('« Назад', callback_data='adm_back')]
        ])
    )


# ═══════════════════════════════════════════════════
#  PRIZE
# ═══════════════════════════════════════════════════

async def prize_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user.id):
        return

    current = await get_prize_text()

    await query.edit_message_text(
        '🎁 <b>Приз месяца</b>\n\n'
        f'Текущий: <i>{current}</i>\n\n'
        'Отправь новый текст приза:',
        parse_mode='HTML'
    )
    return ADMIN_PRIZE_INPUT


async def receive_prize_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Save new prize text."""
    text = update.message.text.strip()
    await set_prize_text(text)

    await update.message.reply_text(
        f'✅ Приз месяца обновлён:\n<i>{text}</i>',
        parse_mode='HTML'
    )
    return ConversationHandler.END


# ═══════════════════════════════════════════════════
#  BACK TO MENU
# ═══════════════════════════════════════════════════

async def back_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()

    if not is_admin(query.from_user.id):
        return

    pending = await get_pending_count()
    scheduled = await get_scheduled_count()
    published = await get_published_count()
    week = await get_current_week()

    keyboard = InlineKeyboardMarkup([
        [InlineKeyboardButton(f'📋 Заявки ({pending})', callback_data='adm_applications')],
        [InlineKeyboardButton('📊 Статистика', callback_data='adm_stats')],
        [InlineKeyboardButton('🎁 Приз месяца', callback_data='adm_prize')],
    ])

    await query.edit_message_text(
        '🛡️ <b>Админ-панель</b>\n\n'
        f'📋 Заявок: <b>{pending}</b>\n'
        f'📅 В очереди: <b>{scheduled}</b>\n'
        f'📰 Опубликовано: <b>{published}</b>\n'
        f'📆 Неделя: <b>{week}</b>',
        parse_mode='HTML',
        reply_markup=keyboard
    )


async def noop_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer()


# ═══════════════════════════════════════════════════
#  BUILD HANDLERS
# ═══════════════════════════════════════════════════

def get_admin_handlers():
    """Return list of admin handlers to register."""

    # ConversationHandler for reject/prize/feedback flows
    admin_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(reject_callback, pattern=r'^adm_reject_\d+$'),
            CallbackQueryHandler(prize_callback, pattern=r'^adm_prize$'),
            CallbackQueryHandler(msg_callback, pattern=r'^adm_msg_\d+$'),
        ],
        states={
            ADMIN_REJECT_REASON: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_reject_reason),
            ],
            ADMIN_PRIZE_INPUT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_prize_text),
            ],
            ADMIN_FEEDBACK_INPUT: [
                MessageHandler(filters.TEXT & ~filters.COMMAND, receive_admin_feedback),
            ],
        },
        fallbacks=[
            CommandHandler('admin', admin_command),
        ],
        per_message=False,
    )

    # Regular callback handlers
    callbacks = [
        CallbackQueryHandler(applications_callback, pattern=r'^adm_applications$'),
        CallbackQueryHandler(app_prev_callback, pattern=r'^adm_app_prev$'),
        CallbackQueryHandler(app_next_callback, pattern=r'^adm_app_next$'),
        CallbackQueryHandler(approve_callback, pattern=r'^adm_approve_\d+$'),
        CallbackQueryHandler(photos_callback, pattern=r'^adm_photos_\d+$'),
        CallbackQueryHandler(stats_callback, pattern=r'^adm_stats$'),
        CallbackQueryHandler(back_callback, pattern=r'^adm_back$'),
        CallbackQueryHandler(noop_callback, pattern=r'^adm_noop$'),
    ]

    return [admin_conv] + callbacks
