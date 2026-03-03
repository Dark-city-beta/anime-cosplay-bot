"""
bot.py — Main entry point for the Anime Cosplay Telegram bot.

Usage:
    python bot.py
"""

import os
import sys
import json
import logging
from logging.handlers import RotatingFileHandler

from telegram.ext import ApplicationBuilder, CommandHandler

# Setup logging
logger = logging.getLogger('cosplay_bot')
logger.setLevel(logging.INFO)
formatter = logging.Formatter(
    '%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)

file_handler = RotatingFileHandler(
    os.path.join(os.path.dirname(__file__) or '.', 'bot.log'),
    maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf-8'
)
file_handler.setFormatter(formatter)
logger.addHandler(file_handler)

console_handler = logging.StreamHandler()
console_handler.setFormatter(formatter)
logger.addHandler(console_handler)

# Also configure root logger
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s: %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'
)


def main():
    # Load config
    config_path = os.path.join(os.path.dirname(__file__) or '.', 'config.json')
    if not os.path.exists(config_path):
        logger.error(f"❌ config.json не найден: {config_path}")
        sys.exit(1)

    with open(config_path, 'r', encoding='utf-8') as f:
        config = json.load(f)

    bot_token = config.get('bot_token')
    if not bot_token or bot_token == 'ВСТАВИТЬ_ТОКЕН':
        logger.error("❌ Укажи bot_token в config.json!")
        sys.exit(1)

    logger.info("🚀 Запуск Anime Cosplay Bot...")

    # Build application
    application = ApplicationBuilder().token(bot_token).build()

    # Init database (sync wrapper for startup)
    import asyncio
    from database import init_db
    asyncio.get_event_loop().run_until_complete(init_db())
    logger.info("✅ База данных инициализирована")

    # Register user handlers
    from handlers.user import get_user_conversation_handler
    application.add_handler(get_user_conversation_handler())
    logger.info("✅ User handlers зарегистрированы")

    # Register admin handlers
    from handlers.admin import admin_command, get_admin_handlers
    application.add_handler(CommandHandler('admin', admin_command))
    for handler in get_admin_handlers():
        application.add_handler(handler)
    logger.info("✅ Admin handlers зарегистрированы")

    # Setup scheduler (APScheduler via JobQueue)
    from scheduler import setup_scheduler
    setup_scheduler(application)
    logger.info("✅ Scheduler настроен")

    # Start polling
    logger.info("🤖 Бот запущен! Ожидание сообщений...")
    application.run_polling(drop_pending_updates=True)


if __name__ == '__main__':
    main()
