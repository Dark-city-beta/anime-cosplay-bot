"""
scheduler.py — Automated posting and voting scheduler for the Anime Cosplay bot.

Jobs:
  - daily_post:        Every day at 19:00 MSK — publish Type 1 post
  - weekly_vote_start: Monday 12:00 MSK — start weekly vote (Type 2a)
  - weekly_vote_end:   Sunday 12:00 MSK — end weekly vote, announce winner (Type 2b)
  - Monthly top is triggered after 4th weekly cycle
"""

import os
import logging
from datetime import datetime, timedelta, timezone

from telegram.ext import ContextTypes

from database import (
    get_todays_post, mark_post_published,
    get_week_participants, add_weekly_winner,
    get_current_week, set_current_week,
    is_monthly_voting_active, set_monthly_voting_active,
    get_weekly_winners_for_month, get_prize_text,
    get_setting, set_setting,
    MEDIA_DIR
)
from templates import (
    format_daily_post, format_weekly_vote_text, format_weekly_winner,
    format_monthly_vote_text, format_monthly_winner,
    format_poll_question_weekly, format_poll_question_monthly
)

logger = logging.getLogger(__name__)

MSK = timezone(timedelta(hours=3))


def load_config():
    import json
    config_path = os.path.join(os.path.dirname(__file__) or '.', 'config.json')
    with open(config_path, 'r', encoding='utf-8') as f:
        return json.load(f)


# ═══════════════════════════════════════════════════
#  TYPE 1: DAILY POST (19:00 MSK)
# ═══════════════════════════════════════════════════

async def daily_post_job(context: ContextTypes.DEFAULT_TYPE):
    """Publish today's scheduled cosplayer post (Type 1)."""
    config = load_config()
    channel = config['target_channel']
    bot_username = config.get('bot_username', 'anime_cosplay_bot')

    post = await get_todays_post()
    if not post:
        logger.info("📭 Нет поста на сегодня.")
        return

    app_id = post['application_id']
    nickname = post['nickname']
    tg_channel = post['tg_channel']
    description = post['description']
    tags = post['tags']

    # Format caption
    caption = format_daily_post(nickname, tg_channel, description, tags, bot_username)

    # Collect photos
    photos = [post['photo1'], post['photo2'], post['photo3']]
    existing = [p for p in photos if os.path.exists(p)]

    if not existing:
        logger.warning(f"⚠️ Фото не найдены для заявки #{app_id}, пропускаем.")
        return

    try:
        # Send media group (3 photos + caption on the first one)
        from telegram import InputMediaPhoto
        media_group = []
        for i, photo_path in enumerate(existing):
            with open(photo_path, 'rb') as f:
                photo_bytes = f.read()
            if i == 0:
                media_group.append(InputMediaPhoto(
                    media=photo_bytes,
                    caption=caption,
                    parse_mode='HTML'
                ))
            else:
                media_group.append(InputMediaPhoto(media=photo_bytes))

        await context.bot.send_media_group(chat_id=channel, media=media_group)
        await mark_post_published(app_id)
        logger.info(f"✨ Пост #{app_id} ({nickname}) опубликован!")

    except Exception as e:
        logger.error(f"Ошибка публикации #{app_id}: {e}", exc_info=True)


# ═══════════════════════════════════════════════════
#  TYPE 2a: WEEKLY VOTE (Monday 12:00)
# ═══════════════════════════════════════════════════

async def weekly_vote_start_job(context: ContextTypes.DEFAULT_TYPE):
    """Start weekly voting — send media group + poll (Type 2a)."""
    # Check if monthly voting is active — skip weekly during monthly
    if await is_monthly_voting_active():
        logger.info("⏸ Топ Месяца активен, Топ Недели пропущен.")
        return

    config = load_config()
    channel = config['target_channel']
    week = await get_current_week()

    participants = await get_week_participants(week)
    if len(participants) < 2:
        logger.info(f"📭 Недостаточно участников ({len(participants)}) для Топа Недели.")
        return

    try:
        from telegram import InputMediaPhoto

        # Build media group: 1 photo per participant
        media_group = []
        nicknames = []
        for i, p in enumerate(participants):
            nickname = p['nickname']
            nicknames.append(nickname)
            photo_path = p['photo1']  # Use first photo for the collage

            if os.path.exists(photo_path):
                with open(photo_path, 'rb') as f:
                    photo_bytes = f.read()
                if i == 0:
                    media_group.append(InputMediaPhoto(
                        media=photo_bytes,
                        caption=format_weekly_vote_text(),
                        parse_mode='HTML'
                    ))
                else:
                    media_group.append(InputMediaPhoto(media=photo_bytes))

        if media_group:
            await context.bot.send_media_group(chat_id=channel, media=media_group)

        # Send poll
        poll_msg = await context.bot.send_poll(
            chat_id=channel,
            question=format_poll_question_weekly(),
            options=nicknames,
            is_anonymous=True,
            allows_multiple_answers=False
        )

        # Save poll message ID for later retrieval
        await set_setting('weekly_poll_message_id', str(poll_msg.message_id))
        await set_setting('weekly_poll_chat_id', str(poll_msg.chat.id))

        logger.info(f"🏆 Топ Недели #{week} — голосование запущено! ({len(nicknames)} участников)")

    except Exception as e:
        logger.error(f"Ошибка Топа Недели: {e}", exc_info=True)


# ═══════════════════════════════════════════════════
#  TYPE 2b: WEEKLY WINNER (Sunday 12:00)
# ═══════════════════════════════════════════════════

async def weekly_vote_end_job(context: ContextTypes.DEFAULT_TYPE):
    """End weekly voting — stop poll, announce winner (Type 2b)."""
    if await is_monthly_voting_active():
        logger.info("⏸ Топ Месяца активен, итоги недели пропущены.")
        return

    config = load_config()
    channel = config['target_channel']
    bot_username = config.get('bot_username', 'anime_cosplay_bot')
    week = await get_current_week()

    # Stop the poll
    poll_msg_id = await get_setting('weekly_poll_message_id')
    poll_chat_id = await get_setting('weekly_poll_chat_id')

    if not poll_msg_id or not poll_chat_id:
        logger.warning("⚠️ Нет активного голосования для закрытия.")
        return

    try:
        poll_result = await context.bot.stop_poll(
            chat_id=int(poll_chat_id),
            message_id=int(poll_msg_id)
        )

        # Find the winner (most votes)
        participants = await get_week_participants(week)
        if not participants or not poll_result.options:
            logger.warning("⚠️ Нет результатов голосования.")
            return

        # Map poll options to participants
        max_votes = 0
        winner_idx = 0
        for i, option in enumerate(poll_result.options):
            if option.voter_count > max_votes:
                max_votes = option.voter_count
                winner_idx = i

        if winner_idx < len(participants):
            winner = participants[winner_idx]
        else:
            winner = participants[0]

        # Record winner
        await add_weekly_winner(
            application_id=winner['application_id'],
            week=week,
            votes_count=max_votes,
            poll_message_id=int(poll_msg_id)
        )

        # Publish winner post (Type 2b)
        prize_text = await get_prize_text()
        caption = format_weekly_winner(
            winner['nickname'], winner['tg_channel'],
            winner['description'], winner['tags'],
            prize_text, bot_username
        )

        photos = [winner['photo1'], winner['photo2'], winner['photo3']]
        existing = [p for p in photos if os.path.exists(p)]

        if existing:
            from telegram import InputMediaPhoto
            media_group = []
            for i, photo_path in enumerate(existing):
                with open(photo_path, 'rb') as f:
                    photo_bytes = f.read()
                if i == 0:
                    media_group.append(InputMediaPhoto(
                        media=photo_bytes, caption=caption, parse_mode='HTML'
                    ))
                else:
                    media_group.append(InputMediaPhoto(media=photo_bytes))
            await context.bot.send_media_group(chat_id=channel, media=media_group)

        logger.info(f"🎉 Победитель Недели #{week}: {winner['nickname']} ({max_votes} голосов)")

        # Advance week counter
        next_week = week + 1
        if next_week > 4:
            # Time for monthly top!
            await set_monthly_voting_active(True)
            await set_current_week(1)
            logger.info("👑 4 недели прошли — запускаем Топ Месяца!")
            # Schedule monthly vote for next Monday
        else:
            await set_current_week(next_week)

        # Clear weekly poll
        await set_setting('weekly_poll_message_id', '')
        await set_setting('weekly_poll_chat_id', '')

    except Exception as e:
        logger.error(f"Ошибка итогов недели: {e}", exc_info=True)


# ═══════════════════════════════════════════════════
#  TYPE 3a: MONTHLY VOTE (Monday 12:00 — when triggered)
# ═══════════════════════════════════════════════════

async def monthly_vote_start_job(context: ContextTypes.DEFAULT_TYPE):
    """Start monthly voting with 4 weekly winners (Type 3a)."""
    if not await is_monthly_voting_active():
        return

    config = load_config()
    channel = config['target_channel']

    finalists = await get_weekly_winners_for_month()
    if len(finalists) < 2:
        logger.info(f"📭 Недостаточно финалистов ({len(finalists)}) для Топа Месяца.")
        await set_monthly_voting_active(False)
        return

    try:
        from telegram import InputMediaPhoto

        media_group = []
        nicknames = []
        for i, f in enumerate(finalists):
            nickname = f['nickname']
            nicknames.append(nickname)
            photo_path = f['photo1']

            if os.path.exists(photo_path):
                with open(photo_path, 'rb') as fp:
                    photo_bytes = fp.read()
                if i == 0:
                    media_group.append(InputMediaPhoto(
                        media=photo_bytes,
                        caption=format_monthly_vote_text(),
                        parse_mode='HTML'
                    ))
                else:
                    media_group.append(InputMediaPhoto(media=photo_bytes))

        if media_group:
            await context.bot.send_media_group(chat_id=channel, media=media_group)

        poll_msg = await context.bot.send_poll(
            chat_id=channel,
            question=format_poll_question_monthly(),
            options=nicknames,
            is_anonymous=True,
            allows_multiple_answers=False
        )

        await set_setting('monthly_poll_message_id', str(poll_msg.message_id))
        await set_setting('monthly_poll_chat_id', str(poll_msg.chat.id))

        logger.info(f"👑 Топ Месяца — голосование запущено! ({len(nicknames)} финалистов)")

    except Exception as e:
        logger.error(f"Ошибка Топа Месяца: {e}", exc_info=True)


# ═══════════════════════════════════════════════════
#  TYPE 3b: MONTHLY WINNER (Sunday 12:00)
# ═══════════════════════════════════════════════════

async def monthly_vote_end_job(context: ContextTypes.DEFAULT_TYPE):
    """End monthly voting — announce winner (Type 3b)."""
    if not await is_monthly_voting_active():
        return

    config = load_config()
    channel = config['target_channel']
    bot_username = config.get('bot_username', 'anime_cosplay_bot')

    poll_msg_id = await get_setting('monthly_poll_message_id')
    poll_chat_id = await get_setting('monthly_poll_chat_id')

    if not poll_msg_id or not poll_chat_id:
        logger.warning("⚠️ Нет активного месячного голосования.")
        return

    try:
        poll_result = await context.bot.stop_poll(
            chat_id=int(poll_chat_id),
            message_id=int(poll_msg_id)
        )

        finalists = await get_weekly_winners_for_month()
        if not finalists or not poll_result.options:
            logger.warning("⚠️ Нет результатов месячного голосования.")
            return

        max_votes = 0
        winner_idx = 0
        for i, option in enumerate(poll_result.options):
            if option.voter_count > max_votes:
                max_votes = option.voter_count
                winner_idx = i

        if winner_idx < len(finalists):
            winner = finalists[winner_idx]
        else:
            winner = finalists[0]

        # Publish monthly winner post (Type 3b)
        prize_text = await get_prize_text()
        caption = format_monthly_winner(
            winner['nickname'], winner['tg_channel'],
            winner['description'], winner['tags'],
            prize_text, bot_username
        )

        photos = [winner['photo1'], winner['photo2'], winner['photo3']]
        existing = [p for p in photos if os.path.exists(p)]

        if existing:
            from telegram import InputMediaPhoto
            media_group = []
            for i, photo_path in enumerate(existing):
                with open(photo_path, 'rb') as f:
                    photo_bytes = f.read()
                if i == 0:
                    media_group.append(InputMediaPhoto(
                        media=photo_bytes, caption=caption, parse_mode='HTML'
                    ))
                else:
                    media_group.append(InputMediaPhoto(media=photo_bytes))
            await context.bot.send_media_group(chat_id=channel, media=media_group)

        logger.info(f"🏆👑 Победитель Месяца: {winner['nickname']} ({max_votes} голосов)")

        # Reset monthly state
        await set_monthly_voting_active(False)
        await set_setting('monthly_poll_message_id', '')
        await set_setting('monthly_poll_chat_id', '')
        await set_current_week(1)

        logger.info("🔄 Новый цикл стартует!")

    except Exception as e:
        logger.error(f"Ошибка итогов месяца: {e}", exc_info=True)


# ═══════════════════════════════════════════════════
#  SETUP JOBS
# ═══════════════════════════════════════════════════

def setup_scheduler(application):
    """Register all scheduled jobs with the bot's JobQueue."""
    job_queue = application.job_queue

    # Daily post at 19:00 MSK (16:00 UTC)
    from datetime import time as dt_time
    job_queue.run_daily(
        daily_post_job,
        time=dt_time(hour=16, minute=0, second=0),  # 19:00 MSK = 16:00 UTC
        name='daily_post'
    )

    # Weekly vote start: Monday 12:00 MSK (09:00 UTC)
    job_queue.run_daily(
        weekly_vote_start_job,
        time=dt_time(hour=9, minute=0, second=0),
        days=(0,),  # Monday = 0
        name='weekly_vote_start'
    )

    # Weekly vote end: Sunday 12:00 MSK (09:00 UTC)
    job_queue.run_daily(
        weekly_vote_end_job,
        time=dt_time(hour=9, minute=0, second=0),
        days=(6,),  # Sunday = 6
        name='weekly_vote_end'
    )

    # Monthly vote start: Monday 12:00 MSK (when monthly flag is active)
    # This reuses the weekly slot — monthly_vote_start checks the flag
    job_queue.run_daily(
        monthly_vote_start_job,
        time=dt_time(hour=9, minute=5, second=0),  # 5 min after weekly check
        days=(0,),
        name='monthly_vote_start'
    )

    # Monthly vote end: Sunday 12:00 MSK (when monthly flag is active)
    job_queue.run_daily(
        monthly_vote_end_job,
        time=dt_time(hour=9, minute=5, second=0),
        days=(6,),
        name='monthly_vote_end'
    )

    logger.info("⏰ Scheduler настроен: ежедневный пост 19:00, голосования ПН/ВС 12:00 МСК")
