"""
templates.py — Post templates for the Anime Cosplay bot.

All 5 post types from bot_logic.md:
  Type 1:  Daily cosplayer post (19:00 every day)
  Type 2a: Weekly vote (Monday 12:00)
  Type 2b: Weekly winner (Sunday 12:00)
  Type 3a: Monthly vote (Monday 12:00 after 4th week)
  Type 3b: Monthly winner (Sunday 12:00)
"""


def format_daily_post(nickname: str, tg_channel: str, description: str,
                      tags: str, bot_username: str) -> str:
    """Type 1: Daily cosplayer post."""
    # Format tags as hashtags
    tag_list = [t.strip().lstrip('#') for t in tags.replace(',', ' ').split() if t.strip()]
    tags_str = ' '.join(f'#{t}' for t in tag_list) if tag_list else ''

    text = f'<a href="{tg_channel}">{nickname}</a>\n'
    text += f'\n📖 {description}\n'
    if tags_str:
        text += f'\n🏷️ {tags_str}\n'
    text += f'\n━━━━━━━━━━━━━━━\n'
    text += f'🤖 Хочешь попасть в наш топ? Отправь заявку → @{bot_username}'

    return text


def format_weekly_vote_text() -> str:
    """Type 2a: Weekly vote post text."""
    return (
        '🏆 <b>Топ Недели!</b>\n'
        '\n'
        'Наш топ потрясающих косплееров этой недели!\n'
        'Голосуй за лучшего — именно ты решаешь, '
        'кто займёт 1 место! 🔥\n'
        '\n'
        '📊 Итоги ждём в это воскресенье в 12:00!'
    )


def format_weekly_winner(nickname: str, tg_channel: str, description: str,
                         tags: str, prize_text: str, bot_username: str) -> str:
    """Type 2b: Weekly winner post."""
    tag_list = [t.strip().lstrip('#') for t in tags.replace(',', ' ').split() if t.strip()]
    tags_str = ' '.join(f'#{t}' for t in tag_list) if tag_list else ''

    text = '🎉 <b>Победитель Топа Недели!</b>\n'
    text += f'\n👑 <a href="{tg_channel}">{nickname}</a>\n'
    text += f'\n📖 {description}\n'
    text += '\n🔥 Наши зрители выбрали лучшего — поздравляем!\n'
    text += f'\n🎁 А лучший косплеер месяца получает:\n«{prize_text}»\n'
    text += f'\n✨ Хочешь побороться за приз?\nОтправь заявку → @{bot_username}\n'
    if tags_str:
        text += f'\n🏷️ {tags_str}'

    return text


def format_monthly_vote_text() -> str:
    """Type 3a: Monthly vote post text."""
    return (
        '👑 <b>Топ Месяца!</b>\n'
        '\n'
        '4 невероятных косплеера прошли через еженедельные '
        'голосования — и только ВЫ можете выбрать лучшего!\n'
        '\n'
        '📊 Итоги в это воскресенье в 12:00! 🗳️'
    )


def format_monthly_winner(nickname: str, tg_channel: str, description: str,
                          tags: str, prize_text: str, bot_username: str) -> str:
    """Type 3b: Monthly winner post."""
    tag_list = [t.strip().lstrip('#') for t in tags.replace(',', ' ').split() if t.strip()]
    tags_str = ' '.join(f'#{t}' for t in tag_list) if tag_list else ''

    text = '🏆👑 <b>Лучший косплеер месяца!</b>\n'
    text += f'\n🎊 <a href="{tg_channel}">{nickname}</a>\n'
    text += f'\n📖 {description}\n'
    text += '\n🎉 Поздравляем! Ты покорил сердца зрителей '
    text += 'и стал лучшим косплеером месяца!\n'
    text += f'\n🎁 Твой приз: «{prize_text}»\n'
    text += 'Забрать можно у представителя администрации\n'
    text += 'DARK CITY_beta → https://t.me/user_noname\n'
    if tags_str:
        text += f'\n🏷️ {tags_str}\n'
    text += '\n━━━━━━━━━━━━━━━\n'
    text += f'🤖 Хочешь попасть в наш топ? Отправь заявку → @{bot_username}'

    return text


def format_poll_question_weekly() -> str:
    return 'Кто лучший косплеер недели?'


def format_poll_question_monthly() -> str:
    return 'Кто лучший косплеер месяца?'
