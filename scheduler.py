import asyncio
import os
import json
import time
import datetime
import shutil
import logging
from logging.handlers import RotatingFileHandler
from telethon import TelegramClient
from database import (
    init_db, get_next_pending_post, get_next_carousel_post,
    mark_as_published, delete_post,
    should_force_publish, set_force_publish,
    get_last_publish_time, update_last_publish_time,
    get_force_publish_post_id, get_post_by_id,
    get_skip_rewrite,
    QUEUE_DATA_DIR
)
from rewriter import rewrite_text

# Логирование в файл + консоль
logger = logging.getLogger('scheduler')
logger.setLevel(logging.INFO)
formatter = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S')

file_handler = RotatingFileHandler('scheduler.log', maxBytes=5*1024*1024, backupCount=3, encoding='utf-8')
file_handler.setFormatter(formatter)
logger.addHandler(file_handler)

console_handler = logging.StreamHandler()
console_handler.setFormatter(formatter)
logger.addHandler(console_handler)

# Настройки времени
MSK_OFFSET = 3  # UTC+3
QUIET_START = 23 # 23:00 начало тишины
QUIET_END = 7    # 07:00 конец тишины
POST_INTERVAL = 7200 # 2 часа в секундах (2 * 60 * 60)

with open("config.json", 'r', encoding='utf-8') as f:
    config = json.load(f)

client = TelegramClient('muza_poster', config['api_id'], config['api_hash'])

def get_msk_time():
    return datetime.datetime.utcnow() + datetime.timedelta(hours=MSK_OFFSET)

async def publish_post(post, skip_rewrite=False):
    """Опубликовать один пост."""
    post_type = post.get('post_type', 'rewrite')
    logger.info(f"Нашел пост ID {post['id']}. Тип: {post_type}. Обработка...")

    # ── РЕПОСТ: пересылка оригинала ──
    if post_type == 'repost':
        forward_msg_ids = post.get('forward_msg_ids')
        source_chat = post.get('source')

        if not forward_msg_ids or not source_chat:
            logger.warning(f"ПРОПУЩЕН пост #{post['id']} — нет данных для пересылки")
            await delete_post(post['id'])
            return

        try:
            source_id = int(source_chat)
            await client.forward_messages(config['target_channel'], forward_msg_ids, source_id)
            logger.info(f"🔁 Репост #{post['id']} переслан! ({len(forward_msg_ids)} сообщ.)")
            await mark_as_published(post['id'])
            await update_last_publish_time()
        except Exception as e:
            logger.error(f"❌ Ошибка пересылки #{post['id']}: {e}")
        return

    # ── РЕРАЙТ: стандартная обработка ──
    if skip_rewrite:
        logger.info("Без рерайта — публикую оригинальный текст")
        new_text = post['text'] or ""
    else:
        new_text = rewrite_text(post['text'])

    footer = (
        "\n\n"
        "<a href='https://muzaphoto.ru/'>Фотостудия MUZA Сайт</a> | "
        "<a href='https://t.me/MUZA_photo'>Телеграм</a> | "
        "<a href='https://vk.com/muza_studios'>ВКонтакте</a> | "
        "<a href='https://www.instagram.com/muza_studios/'>Instagram</a>"
    )

    final_caption = new_text + footer

    # Медиа хранятся в queue_data/post_{id}/ — всегда на месте
    existing_media = [p for p in post['media'] if os.path.exists(p)]

    if not existing_media:
        title = (post['text'] or '').split('\n')[0][:80] or '(без текста)'
        logger.warning(f"ПРОПУЩЕН И УДАЛЁН пост #{post['id']} | Источник: {post['source']} | Заголовок: {title} | Причина: нет медиа-файлов на диске")
        await delete_post(post['id'])
        return

    await client.send_file(config['target_channel'], file=existing_media, caption=final_caption, parse_mode='html')

    logger.info(f"✨ Пост #{post['id']} опубликован!")
    await mark_as_published(post['id'])
    await update_last_publish_time()

    # Удаляем папку с медиа целиком
    post_dir = os.path.join(QUEUE_DATA_DIR, f"post_{post['id']}")
    if os.path.exists(post_dir):
        shutil.rmtree(post_dir, ignore_errors=True)
        logger.info(f"🗑 Папка {post_dir} удалена.")

async def main():
    logger.info("🚀 Scheduler (умный публикатор) запущен...")
    await init_db()
    await client.start(phone=config['phone_number'])

    while True:
        try:
            # 1. Проверяем флаг "Опубликовать сейчас" (от Админа)
            is_forced = await should_force_publish()

            # 2. Проверяем время и интервалы
            now = get_msk_time()
            hour = now.hour

            # Ночной режим: True если сейчас от 23:00 до 06:59
            is_quiet_hours = (hour >= QUIET_START) or (hour < QUIET_END)

            # Интервал
            last_pub_ts = await get_last_publish_time()
            seconds_since_last = time.time() - last_pub_ts
            is_interval_passed = seconds_since_last >= POST_INTERVAL

            # Логика решения: ПОСТИТЬ ИЛИ НЕТ?
            should_post = False

            if is_forced:
                logger.info("⚡ ПОЛУЧЕН ПРИКАЗ: Опубликовать немедленно!")
                should_post = True
                await set_force_publish(False)  # Сбрасываем флаг

            elif not is_quiet_hours and is_interval_passed:
                logger.info(f"✅ Время пришло (Сейчас {hour}:00 МСК, прошло {int(seconds_since_last/60)} мин).")
                should_post = True

            # 3. Публикация
            if should_post:
                post = None
                no_rewrite = False

                # Проверяем, есть ли конкретный пост для публикации
                if is_forced:
                    specific_id = await get_force_publish_post_id()
                    if specific_id:
                        post = await get_post_by_id(specific_id)
                        if post:
                            logger.info(f"🎯 Публикую конкретный пост #{specific_id}")
                    no_rewrite = await get_skip_rewrite()

                # Если конкретного нет — карусель по источникам
                if not post:
                    post = await get_next_carousel_post()

                if post:
                    await publish_post(post, skip_rewrite=no_rewrite)
                else:
                    logger.info("📭 Очередь пуста, нечего постить.")

        except Exception as e:
            logger.error(f"Ошибка цикла: {e}", exc_info=True)

        # Проверка каждую минуту
        await asyncio.sleep(60)

if __name__ == '__main__':
    asyncio.run(main())