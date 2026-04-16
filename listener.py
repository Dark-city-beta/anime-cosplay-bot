import asyncio
import os
import json
from telethon import TelegramClient, events
from database import init_db, add_post, get_spam_words, get_all_sources, is_queue_full, get_source_types_map

with open("config.json", 'r', encoding='utf-8') as f:
    config = json.load(f)

TEMP_DIR = "downloads"
os.makedirs(TEMP_DIR, exist_ok=True)

TARGET_CHANNEL = config['target_channel']

client = TelegramClient('muza_session', config['api_id'], config['api_hash'])

album_buffer = {}

# Кэш спам-слов (обновляется каждые 60 секунд)
_spam_words_cache = []
_spam_cache_time = 0

# Кэш типов источников {channel_id (int): source_type}
_source_types = {}

async def load_spam_words():
    """Загрузить спам-слова из БД (с кэшированием на 60 сек)."""
    global _spam_words_cache, _spam_cache_time
    now = asyncio.get_running_loop().time()
    if now - _spam_cache_time > 60:
        _spam_words_cache = await get_spam_words()
        _spam_cache_time = now
    return _spam_words_cache

def is_spam(text, spam_words):
    """Проверка текста на спам по списку слов."""
    if not text:
        return False
    text_lower = text.lower()
    return any(w in text_lower for w in spam_words)


def get_source_type(chat_id):
    """Определить тип источника по chat_id."""
    return _source_types.get(chat_id, 'rewrite')


# ═══════════════════════════════════════════════════════════════════════════
# Поток 2: Репосты (в очередь на премодерацию)
# ═══════════════════════════════════════════════════════════════════════════

# Буфер для сбора альбомов из repost-каналов
repost_album_buffer = {}

async def repost_album_collector_loop():
    """Сборщик альбомов для repost-каналов: сохраняет в очередь с msg_ids."""
    while True:
        await asyncio.sleep(2)
        current_time = asyncio.get_running_loop().time()

        ready_groups = []
        for gid, data in repost_album_buffer.items():
            if current_time - data['last_update'] > 5:
                ready_groups.append(gid)

        for gid in ready_groups:
            data = repost_album_buffer.pop(gid)
            msgs = sorted(data['msgs'], key=lambda x: x.id)

            # Спам-фильтр для альбома
            full_text = ""
            for m in msgs:
                if m.text and not full_text:
                    full_text = m.text

            spam_words = await load_spam_words()
            if is_spam(full_text, spam_words):
                print(f"❌ [REPOST] Спам (альбом). Пропускаю.")
                continue

            # Проверяем лимит очереди
            if await is_queue_full():
                print(f"⚠️ [REPOST] Очередь полна (20). Альбом пропущен.")
                continue

            # Сохраняем в очередь с ID сообщений для будущей пересылки
            msg_ids = [m.id for m in msgs]
            await add_post(
                source=str(msgs[0].chat_id),
                text=full_text,
                media_list=[],
                group_id=gid,
                post_type='repost',
                forward_msg_ids=msg_ids
            )
            print(f"✅ [REPOST] Альбом ({len(msgs)} фото) добавлен в очередь.")


# ═══════════════════════════════════════════════════════════════════════════
# Поток 1: Рерайт-очередь (без изменений)
# ═══════════════════════════════════════════════════════════════════════════

async def album_collector_loop():
    while True:
        await asyncio.sleep(2)
        current_time = asyncio.get_running_loop().time()

        ready_groups = []
        for gid, data in album_buffer.items():
            if current_time - data['last_update'] > 5:
                ready_groups.append(gid)

        for gid in ready_groups:
            data = album_buffer.pop(gid)
            msgs = sorted(data['msgs'], key=lambda x: x.id)

            print(f"📦 Собираю альбом {gid}...")

            full_text = ""
            media_paths = []

            for m in msgs:
                if m.text and not full_text:
                    full_text = m.text
                if m.media:
                    path = await m.download_media(file=TEMP_DIR)
                    if path:
                        media_paths.append(path)

            # Динамический спам-фильтр из БД
            spam_words = await load_spam_words()
            if is_spam(full_text, spam_words):
                print(f"❌ Спам (альбом). Удаляю.")
                for p in media_paths:
                    if p and os.path.exists(p):
                        os.remove(p)
                continue

            # Проверяем лимит очереди
            if await is_queue_full():
                print(f"⚠️ Очередь полна (20). Альбом {gid} пропущен.")
                for p in media_paths:
                    if p and os.path.exists(p):
                        os.remove(p)
                continue

            await add_post(str(msgs[0].chat_id), full_text, media_paths, gid)
            print("✅ Альбом сохранен в базу.")


# ═══════════════════════════════════════════════════════════════════════════
# Единый обработчик сообщений
# ═══════════════════════════════════════════════════════════════════════════

async def setup_handler(source_channels):
    """Настроить обработчик сообщений для указанных каналов."""

    @client.on(events.NewMessage(chats=source_channels))
    async def handler(event):
        source_type = get_source_type(event.chat_id)

        # ── ПОТОК 2: Репост (в очередь на модерацию) ──
        if source_type == 'repost':
            # Альбом — собираем в repost-буфер
            if event.grouped_id:
                if event.grouped_id not in repost_album_buffer:
                    repost_album_buffer[event.grouped_id] = {'msgs': [], 'last_update': 0}
                repost_album_buffer[event.grouped_id]['msgs'].append(event)
                repost_album_buffer[event.grouped_id]['last_update'] = asyncio.get_running_loop().time()
                return

            # Одиночное сообщение — спам-фильтр + в очередь
            text = event.text or ""
            spam_words = await load_spam_words()
            if is_spam(text, spam_words):
                print(f"❌ [REPOST] Спам (одиночный). Пропускаю.")
                return

            if not text and not event.media:
                return

            # Проверяем лимит очереди
            if await is_queue_full():
                print("⚠️ [REPOST] Очередь полна (20). Пост пропущен.")
                return

            await add_post(
                source=str(event.chat_id),
                text=text,
                media_list=[],
                group_id=0,
                post_type='repost',
                forward_msg_ids=[event.message.id]
            )
            print(f"✅ [REPOST] Пост добавлен в очередь.")
            return

        # ── ПОТОК 1: Рерайт (существующая логика) ──
        if event.grouped_id:
            if event.grouped_id not in album_buffer:
                album_buffer[event.grouped_id] = {'msgs': [], 'last_update': 0}

            album_buffer[event.grouped_id]['msgs'].append(event)
            album_buffer[event.grouped_id]['last_update'] = asyncio.get_running_loop().time()
            return

        text = event.text or ""

        # Динамический спам-фильтр из БД
        spam_words = await load_spam_words()
        if is_spam(text, spam_words):
            print(f"❌ Спам (одиночный). Пропускаю.")
            return

        media_paths = []
        if event.media:
            path = await event.download_media(file=TEMP_DIR)
            if path:
                media_paths.append(path)

        if not text and not media_paths:
            return

        # Проверяем лимит очереди
        if await is_queue_full():
            print("⚠️ Очередь полна (20). Пост пропущен.")
            for p in media_paths:
                if p and os.path.exists(p):
                    os.remove(p)
            return

        await add_post(str(event.chat_id), text, media_paths, 0)
        print(f"✅ Пост сохранен в базу.")


async def main():
    """Основная функция запуска listener."""
    global _source_types

    print("🎧 Listener запускается...")
    await init_db()
    await client.start(phone=config['phone_number'])

    # Загружаем каналы-источники из БД
    source_channels = await get_all_sources()

    # Если в БД пусто — используем config.json как запасной вариант
    if not source_channels:
        source_channels = config.get('source_channels', [])
        print(f"⚠️ В БД нет источников, используем config.json: {source_channels}")
    else:
        print(f"📡 Каналы из БД: {source_channels}")

    if not source_channels:
        print("❌ Нет каналов для прослушивания! Добавьте через ⚙️ → Источники.")
        return

    # Загружаем карту типов источников из БД {username -> type}
    source_types_by_name = await get_source_types_map()

    # Резолвим username в числовой chat_id для быстрого lookup
    for ch in source_channels:
        try:
            entity = await client.get_entity(ch)
            chat_id = entity.id
            stype = source_types_by_name.get(ch, 'rewrite')
            _source_types[chat_id] = stype
            type_label = "🔁 Репост" if stype == 'repost' else "✏️ Рерайт"
            print(f"  {type_label} | {ch} (ID: {chat_id})")
        except Exception as e:
            print(f"  ⚠️ Не удалось получить ID для {ch}: {e}")

    # Устанавливаем обработчик для каналов из БД
    await setup_handler(source_channels)

    # Запускаем сборщики альбомов (оба потока)
    asyncio.get_running_loop().create_task(album_collector_loop())
    asyncio.get_running_loop().create_task(repost_album_collector_loop())

    rewrite_count = sum(1 for t in _source_types.values() if t == 'rewrite')
    repost_count = sum(1 for t in _source_types.values() if t == 'repost')
    print(f"✅ Listener слушает {len(source_channels)} канал(ов): "
          f"{rewrite_count} рерайт, {repost_count} репост. Работаю...")
    await client.run_until_disconnected()


if __name__ == '__main__':
    asyncio.run(main())