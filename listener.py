import asyncio
import json
import logging
import os
import shutil
import sys
import datetime

from telethon import TelegramClient, events, utils

from database import (
    add_post,
    cleanup_orphan_media,
    get_all_sources,
    get_posts_without_rewrite,
    get_source_types_map,
    get_spam_words,
    init_db,
    mark_as_published,
    set_post_status,
    set_rewritten_text,
    update_last_publish_time,
)
from rewriter import rewrite_text

# rewriter пишет в логгер 'scheduler'; здесь выводим его в общий лог listener
_rewrite_log = logging.getLogger('scheduler')
_rewrite_log.setLevel(logging.INFO)
_rewrite_log.addHandler(logging.StreamHandler(sys.stdout))

with open("config.json", "r", encoding="utf-8") as f:
    config = json.load(f)

TEMP_DIR = "downloads"
ALBUM_FETCH_RADIUS = 10
BACKFILL_LIMIT = 30
BACKFILL_LOOKBACK_HOURS = 24
BACKFILL_INTERVAL = 600
MEDIA_CLEANUP_INTERVAL = 3600
REWRITE_WORKER_INTERVAL = 30
REWRITE_RETRY_DELAY = 600

os.makedirs(TEMP_DIR, exist_ok=True)

client = TelegramClient(
    "muza_session",
    config["api_id"],
    config["api_hash"],
    proxy=("socks5", "127.0.0.1", 8768),
    connection_retries=None,
    retry_delay=5,
    auto_reconnect=True,
    request_retries=5,
)

album_buffer = {}
repost_album_buffer = {}
_spam_words_cache = []
_spam_cache_time = 0
_source_types = {}


async def load_spam_words():
    """Load spam words from DB with a small TTL cache."""
    global _spam_words_cache, _spam_cache_time
    now = asyncio.get_running_loop().time()
    if now - _spam_cache_time > 60:
        _spam_words_cache = await get_spam_words()
        _spam_cache_time = now
    return _spam_words_cache


def is_spam(text, spam_words):
    """Check text against the spam dictionary."""
    if not text:
        return False
    text_lower = text.lower()
    return any(word in text_lower for word in spam_words)


def get_source_type(chat_id):
    """Resolve source type for a Telegram chat id."""
    return _source_types.get(chat_id, "rewrite")


def extract_message_text(message):
    """Read text/caption from either an event or a Telethon Message."""
    if not message:
        return ""

    if isinstance(message, str):
        return message.strip()

    nested_message = getattr(message, "message", None)
    if nested_message is not None and nested_message is not message and not isinstance(nested_message, str):
        message = nested_message

    for attr in ("raw_text", "message", "text"):
        value = getattr(message, attr, None)
        if isinstance(value, str) and value.strip():
            return value.strip()

    return ""


def message_date(message):
    """Дата поста в канале-источнике в формате SQLite (UTC) — по ней упорядочена очередь."""
    msg_date = getattr(getattr(message, "message", None), "date", None) or getattr(message, "date", None)
    if not isinstance(msg_date, datetime.datetime):
        return None
    if msg_date.tzinfo is not None:
        msg_date = msg_date.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return msg_date.strftime("%Y-%m-%d %H:%M:%S")


def cleanup_files(paths):
    """Remove temporary files created for a post that was skipped."""
    for path in paths:
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def make_unique_download_path(path, message_id):
    """Rename a freshly-downloaded media file so album items never overwrite each other."""
    if not path or not os.path.exists(path):
        return path

    base_dir = os.path.dirname(path)
    base_name = os.path.basename(path)
    unique_name = f"{message_id}_{base_name}"
    unique_path = os.path.join(base_dir, unique_name)

    if os.path.abspath(path) == os.path.abspath(unique_path):
        return path

    name, ext = os.path.splitext(unique_name)
    counter = 1
    while os.path.exists(unique_path):
        unique_path = os.path.join(base_dir, f"{name}_{counter}{ext}")
        counter += 1

    shutil.move(path, unique_path)
    return unique_path


async def hydrate_album_messages(msgs):
    """
    Backfill missing album items from channel history.

    This protects us when Telethon delivers only part of an album to the live
    buffer, which otherwise leads to lost captions or incomplete media sets.
    """
    if not msgs:
        return []

    grouped_id = getattr(msgs[0], "grouped_id", None)
    if not grouped_id:
        return sorted(msgs, key=lambda item: item.id)

    msg_ids = [msg.id for msg in msgs if getattr(msg, "id", None)]
    if not msg_ids:
        return sorted(msgs, key=lambda item: item.id)

    try:
        chat = await msgs[0].get_input_chat()
    except Exception:
        chat = getattr(msgs[0], "chat_id", None)

    lookup_from = max(1, min(msg_ids) - ALBUM_FETCH_RADIUS)
    lookup_to = max(msg_ids) + ALBUM_FETCH_RADIUS
    lookup_ids = list(range(lookup_from, lookup_to + 1))

    try:
        fetched_msgs = await client.get_messages(chat, ids=lookup_ids)
    except Exception as e:
        print(f"Warning: failed to hydrate album {grouped_id}: {e}")
        return sorted(msgs, key=lambda item: item.id)

    merged = {msg.id: msg for msg in msgs if getattr(msg, "id", None)}
    for msg in fetched_msgs or []:
        if msg and getattr(msg, "grouped_id", None) == grouped_id:
            merged[msg.id] = msg

    hydrated = sorted(merged.values(), key=lambda item: item.id)
    if len(hydrated) > len(msgs):
        print(f"Hydrated album {grouped_id}: +{len(hydrated) - len(msgs)} messages from history.")
    return hydrated


async def keep_alive():
    """Periodically ping Telegram and reconnect if needed."""
    while True:
        await asyncio.sleep(300)
        try:
            if not client.is_connected():
                print("Warning: listener lost connection, reconnecting...")
                await client.connect()
                if not await client.is_user_authorized():
                    await client.start(phone=config["phone_number"])
                print("Listener reconnected.")
            else:
                await client.get_me()
        except Exception as e:
            print(f"Warning: listener keep-alive failed: {e}")


async def forward_repost(source_chat, message_ids, label):
    """Forward repost messages immediately to the target channel."""
    if not source_chat or not message_ids:
        print(f"Skipped immediate repost {label}: no source or message ids.")
        return False

    source_id = int(source_chat)
    last_error = None
    for attempt in range(1, 4):
        try:
            await client.forward_messages(
                config["target_channel"],
                message_ids,
                source_id,
                drop_author=False,
                drop_media_captions=False,
            )
            print(f"Forwarded repost {label} immediately ({len(message_ids)} messages).")
            return True
        except Exception as e:
            last_error = e
            print(f"Warning: immediate repost {label} failed on attempt {attempt}: {e}")
            await asyncio.sleep(min(2 * attempt, 5))

    print(f"Error: immediate repost {label} failed after retries: {last_error}")
    return False


async def finish_repost_record(post_id, forwarded, label):
    """Finalize DB status for an immediate repost attempt."""
    if forwarded:
        await mark_as_published(post_id)
        await update_last_publish_time()
        print(f"Marked immediate repost {label} as published.")
    else:
        await set_post_status(post_id, "pending")
        print(f"Saved repost {label} to pending queue after immediate forward error.")


async def repost_album_collector_loop():
    """Collect repost albums and forward them immediately."""
    while True:
        await asyncio.sleep(2)
        current_time = asyncio.get_running_loop().time()

        ready_groups = []
        for gid, data in repost_album_buffer.items():
            if current_time - data["last_update"] > 5:
                ready_groups.append(gid)

        for gid in ready_groups:
            data = repost_album_buffer.pop(gid)
            msgs = sorted(data["msgs"], key=lambda item: item.id)
            msgs = await hydrate_album_messages(msgs)

            full_text = ""
            for msg in msgs:
                msg_text = extract_message_text(msg)
                if msg_text and not full_text:
                    full_text = msg_text

            spam_words = await load_spam_words()
            if is_spam(full_text, spam_words):
                print("Skipped repost album as spam.")
                continue

            msg_ids = [msg.id for msg in msgs]
            post_id = await add_post(
                source=str(msgs[0].chat_id),
                text=full_text,
                media_list=[],
                group_id=gid,
                post_type="repost",
                forward_msg_ids=msg_ids,
                status="publishing",
                source_msg_ids=msg_ids,
            )
            if post_id:
                forwarded = await forward_repost(str(msgs[0].chat_id), msg_ids, f"album {gid}")
                await finish_repost_record(post_id, forwarded, f"album {gid}")
            else:
                print(f"Skipped duplicate repost album {gid}.")


async def album_collector_loop():
    """Collect rewrite albums, preserving both caption and all media files."""
    while True:
        await asyncio.sleep(2)
        current_time = asyncio.get_running_loop().time()

        ready_groups = []
        for gid, data in album_buffer.items():
            if current_time - data["last_update"] > 5:
                ready_groups.append(gid)

        for gid in ready_groups:
            data = album_buffer.pop(gid)
            msgs = sorted(data["msgs"], key=lambda item: item.id)
            msgs = await hydrate_album_messages(msgs)

            print(f"Collecting album {gid}...")

            full_text = ""
            media_paths = []

            for msg in msgs:
                msg_text = extract_message_text(msg)
                if msg_text and not full_text:
                    full_text = msg_text
                if msg.media:
                    path = await msg.download_media(file=TEMP_DIR)
                    if path:
                        path = make_unique_download_path(path, msg.id)
                        media_paths.append(path)

            spam_words = await load_spam_words()
            if is_spam(full_text, spam_words):
                print("Skipped rewrite album as spam.")
                cleanup_files(media_paths)
                continue

            saved = await add_post(
                str(msgs[0].chat_id),
                full_text,
                media_paths,
                gid,
                source_msg_ids=[msg.id for msg in msgs if getattr(msg, "id", None)],
                source_date=message_date(msgs[0]),
            )
            if saved:
                print("Album saved to queue.")
            else:
                cleanup_files(media_paths)
                print(f"Skipped duplicate rewrite album {gid}.")



def is_recent_message(message):
    """Не импортируем старую историю целиком, догоняем только свежие посты."""
    msg_date = getattr(message, "date", None)
    if not msg_date:
        return True
    if msg_date.tzinfo is None:
        msg_date = msg_date.replace(tzinfo=datetime.timezone.utc)
    age = datetime.datetime.now(datetime.timezone.utc) - msg_date
    return age.total_seconds() <= BACKFILL_LOOKBACK_HOURS * 3600


async def save_rewrite_messages_to_queue(msgs, source_chat_id, label):
    """Положить одиночный ИИ-пост или альбом в премодерку."""
    if not msgs:
        return False

    msgs = sorted(msgs, key=lambda item: item.id)
    if getattr(msgs[0], "grouped_id", None):
        msgs = await hydrate_album_messages(msgs)
        msgs = sorted(msgs, key=lambda item: item.id)

    full_text = ""
    media_paths = []
    for msg in msgs:
        msg_text = extract_message_text(msg)
        if msg_text and not full_text:
            full_text = msg_text

    if not full_text and not any(getattr(msg, "media", None) for msg in msgs):
        return False

    spam_words = await load_spam_words()
    if is_spam(full_text, spam_words):
        print(f"Skipped backfill rewrite {label} as spam.", flush=True)
        return False

    for msg in msgs:
        if getattr(msg, "media", None):
            path = await msg.download_media(file=TEMP_DIR)
            if path:
                path = make_unique_download_path(path, msg.id)
                media_paths.append(path)

    msg_ids = [msg.id for msg in msgs if getattr(msg, "id", None)]
    group_id = int(getattr(msgs[0], "grouped_id", 0) or 0)
    saved = await add_post(
        str(source_chat_id),
        full_text,
        media_paths,
        group_id,
        post_type="rewrite",
        source_msg_ids=msg_ids,
        source_date=message_date(msgs[0]),
    )
    if saved:
        print(f"Backfilled rewrite {label} to premoderation queue.", flush=True)
        return True

    cleanup_files(media_paths)
    return False


async def backfill_rewrite_source(channel):
    """Догнать свежие ИИ-посты из истории канала, если live listener их пропустил."""
    try:
        entity = await client.get_entity(channel)
        chat_id = utils.get_peer_id(entity)
    except Exception as e:
        print(f"Warning: backfill failed to resolve {channel}: {e}", flush=True)
        return 0

    if get_source_type(chat_id) != "rewrite":
        return 0

    try:
        history = []
        async for msg in client.iter_messages(entity, limit=BACKFILL_LIMIT):
            if not msg or not is_recent_message(msg):
                continue
            if not extract_message_text(msg) and not getattr(msg, "media", None):
                continue
            history.append(msg)
    except Exception as e:
        print(f"Warning: backfill failed for {channel}: {e}", flush=True)
        return 0

    history.sort(key=lambda item: item.id)
    processed_groups = set()
    saved_count = 0

    for msg in history:
        grouped_id = getattr(msg, "grouped_id", None)
        if grouped_id:
            if grouped_id in processed_groups:
                continue
            processed_groups.add(grouped_id)
            album = [item for item in history if getattr(item, "grouped_id", None) == grouped_id]
            if await save_rewrite_messages_to_queue(album, chat_id, f"{channel} album {grouped_id}"):
                saved_count += 1
        else:
            if await save_rewrite_messages_to_queue([msg], chat_id, f"{channel} message {msg.id}"):
                saved_count += 1

    if saved_count:
        print(f"Backfill {channel}: saved {saved_count} missed rewrite posts.", flush=True)
    return saved_count


async def backfill_rewrite_sources(source_channels, reason="periodic"):
    total = 0
    for channel in source_channels:
        total += await backfill_rewrite_source(channel)
    if total:
        print(f"Backfill {reason}: saved {total} missed rewrite posts.", flush=True)


async def rewrite_backfill_loop(source_channels):
    while True:
        await asyncio.sleep(BACKFILL_INTERVAL)
        await backfill_rewrite_sources(source_channels)


async def rewrite_worker_loop():
    """Сразу делать ИИ-рерайт новых постов в очереди, чтобы админ видел итоговую версию."""
    retry_at = {}
    while True:
        await asyncio.sleep(REWRITE_WORKER_INTERVAL)
        try:
            posts = await get_posts_without_rewrite(limit=5)
        except Exception as e:
            print(f"Warning: rewrite worker failed to read queue: {e}", flush=True)
            continue

        now = asyncio.get_running_loop().time()
        for post in posts:
            if retry_at.get(post["id"], 0) > now:
                continue
            new_text = await asyncio.to_thread(rewrite_text, post["text"])
            if new_text is None:
                retry_at[post["id"]] = asyncio.get_running_loop().time() + REWRITE_RETRY_DELAY
                print(f"Warning: rewrite of post #{post['id']} failed, retry in {REWRITE_RETRY_DELAY // 60} min.", flush=True)
                continue
            await set_rewritten_text(post["id"], new_text)
            retry_at.pop(post["id"], None)
            print(f"Rewrite ready for post #{post['id']}.", flush=True)


async def media_cleanup_loop():
    """Раз в час подчищать медиа, оставшиеся от вытесненных и удалённых постов."""
    while True:
        await asyncio.sleep(MEDIA_CLEANUP_INTERVAL)
        try:
            removed = await cleanup_orphan_media()
            if removed:
                print(f"Media cleanup: removed {removed} unused files/folders.", flush=True)
        except Exception as e:
            print(f"Warning: media cleanup failed: {e}", flush=True)


async def setup_handler(source_channels):
    """Attach message handlers for all configured source channels."""

    @client.on(events.NewMessage(chats=source_channels))
    async def handler(event):
        source_type = get_source_type(event.chat_id)

        if source_type == "repost":
            if event.grouped_id:
                if event.grouped_id not in repost_album_buffer:
                    repost_album_buffer[event.grouped_id] = {"msgs": [], "last_update": 0}
                repost_album_buffer[event.grouped_id]["msgs"].append(event)
                repost_album_buffer[event.grouped_id]["last_update"] = asyncio.get_running_loop().time()
                return

            text = extract_message_text(event.message)
            spam_words = await load_spam_words()
            if is_spam(text, spam_words):
                print("Skipped repost message as spam.")
                return

            if not text and not event.media:
                return

            post_id = await add_post(
                source=str(event.chat_id),
                text=text,
                media_list=[],
                group_id=0,
                post_type="repost",
                forward_msg_ids=[event.id],
                status="publishing",
                source_msg_ids=[event.id],
            )
            if post_id:
                forwarded = await forward_repost(str(event.chat_id), [event.id], f"message {event.id}")
                await finish_repost_record(post_id, forwarded, f"message {event.id}")
            else:
                print(f"Skipped duplicate repost message {event.id}.")
            return

        if event.grouped_id:
            if event.grouped_id not in album_buffer:
                album_buffer[event.grouped_id] = {"msgs": [], "last_update": 0}
            album_buffer[event.grouped_id]["msgs"].append(event)
            album_buffer[event.grouped_id]["last_update"] = asyncio.get_running_loop().time()
            return

        text = extract_message_text(event.message)
        spam_words = await load_spam_words()
        if is_spam(text, spam_words):
            print("Skipped rewrite message as spam.")
            return

        media_paths = []
        if event.media:
            path = await event.download_media(file=TEMP_DIR)
            if path:
                path = make_unique_download_path(path, event.id)
                media_paths.append(path)

        if not text and not media_paths:
            return

        saved = await add_post(
            str(event.chat_id), text, media_paths, 0,
            source_msg_ids=[event.id], source_date=message_date(event),
        )
        if saved:
            print("Saved rewrite message to queue.")
        else:
            cleanup_files(media_paths)
            print(f"Skipped duplicate rewrite message {event.id}.")


async def main():
    """Main listener entrypoint."""
    global _source_types

    print("Listener starting...")
    await init_db()
    await client.start(phone=config["phone_number"])

    source_channels = await get_all_sources()
    if not source_channels:
        source_channels = config.get("source_channels", [])
        print(f"Using source channels from config.json: {source_channels}")
    else:
        print(f"Loaded source channels from DB: {source_channels}")

    if not source_channels:
        print("No source channels configured.")
        return

    source_types_by_name = await get_source_types_map()

    for channel in source_channels:
        try:
            entity = await client.get_entity(channel)
            chat_id = utils.get_peer_id(entity)
            source_type = source_types_by_name.get(channel, "rewrite")
            _source_types[chat_id] = source_type
            if getattr(entity, "id", None):
                _source_types[entity.id] = source_type
            print(f"Source {channel}: {source_type} ({chat_id})")
        except Exception as e:
            print(f"Warning: failed to resolve source {channel}: {e}")

    await setup_handler(source_channels)

    asyncio.get_running_loop().create_task(backfill_rewrite_sources(source_channels, reason="startup"))
    asyncio.get_running_loop().create_task(rewrite_backfill_loop(source_channels))
    asyncio.get_running_loop().create_task(album_collector_loop())
    asyncio.get_running_loop().create_task(repost_album_collector_loop())
    asyncio.get_running_loop().create_task(media_cleanup_loop())
    asyncio.get_running_loop().create_task(rewrite_worker_loop())
    asyncio.get_running_loop().create_task(keep_alive())

    rewrite_count = sum(1 for source_type in _source_types.values() if source_type == "rewrite")
    repost_count = sum(1 for source_type in _source_types.values() if source_type == "repost")
    print(
        f"Listener watching {len(source_channels)} channels: "
        f"{rewrite_count} rewrite, {repost_count} repost."
    )
    await client.run_until_disconnected()


if __name__ == "__main__":
    asyncio.run(main())
