"""Non-command Delta Chat event handlers: DC->TG relay for new/edited/deleted messages and reactions, info
messages, and the custom command-prefix parser installed on the bot.

handle_dc_info_message, handle_dc_message,
handle_dc_message_changed, handle_dc_msg_deleted, and handle_dc_reaction
are registered on dc_cli explicitly in bot.py (via dc_cli.on(...)(handler),
the plain-call equivalent of the @dc_cli.on(...) decorator) rather than
decorated here directly. dc_cli is a decorator target that must exist
before the decoration runs, but it currently still lives in bot.py
(moving to dc_commands.py in a later extraction step) and a decorator
evaluates at module-import time — unlike every other cross-module
reference in this refactor, which is deferred into a function body and
therefore safe to resolve via a late `import bot as _bot_module`, a
decorator can't be deferred that way. Registering explicitly in bot.py,
after both dc_cli and these handler functions already exist, sidesteps
the problem entirely.

Every other reference to the pervasive bot.py singletons and to names
the test suite patches directly on bot.py (or that still live in
bot.py) goes through a function-local `import bot as _bot_module`,
same pattern as the rest of this refactor.
"""
import asyncio
import collections
import contextvars
import heapq
import html
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from typing import Optional
from functools import wraps
from weakref import WeakKeyDictionary

import database
import sticker_packs
from deltachat2 import MessageViewtype, MsgData, SystemMessageType
from telegram import ReactionTypeEmoji

from formatting import TelegramRichPost, get_dc_help_text, _truncate, _format_telegram_entities, dc_sender_label
from caching import _get_content_hash
from media import _extract_telethon_rich_message, _with_rich_post_inputs
from dc_helpers import async_update_channels_dc, _get_tg_chat_desc, _dc_reply_with_stats, _parse_chat_info_is_private, reply_context, is_privileged_sender, cached_privilege
from security import allow_command_reply, _rate_limit_exceeded, allow_command as security_allow_command, owner_notice_allowed, filtered_sender_fp, _wait_for_global_dc_rate_limit, _is_rate_limited, DC_FALLBACK_PATTERN, _consume_bot_initiated_delete, _is_deletion_rate_limited, DELETE_SYNC_MAX, DELETE_SYNC_WINDOW, rate_notice_due, sync_delay, sync_room_in, sync_held, hold_sync, release_sync
from relay import async_relay_to_tg, _delete_tg_message, DC_MEDIA_VIEWTYPES

logger = logging.getLogger("tg_dc_bridge")


_preview_requests = {}
_preview_requests_lock = threading.Lock()
_preview_semaphores = WeakKeyDictionary()


def _allow_preview_request(contact_id):
    now = time.monotonic()
    with _preview_requests_lock:
        for sender, times in list(_preview_requests.items()):
            while times and now - times[0] >= 60:
                times.popleft()
            if not times:
                del _preview_requests[sender]
        times = _preview_requests.setdefault(contact_id, collections.deque())
        if len(times) >= 5:
            return False
        times.append(now)
        return True


# --- Global limits for link previews (any Delta Chat user can trigger them) ---------------------
#
# The per-contact limit (5 a minute) does not bound what many contacts cost together. Work that
# touches Telegram or the disk (a cache miss) shares a global budget; cache hits are free.
PREVIEW_GLOBAL_PER_HOUR = 30
PREVIEW_GLOBAL_PER_DAY = 300
_preview_work_times = collections.deque()
_preview_budget_lock = threading.Lock()


# Bytes delivered by previews that strangers asked for. Every delivered file is also copied into the
# core's blob directory (kept DELETE_DEVICE_AFTER, 7 days by default), which the cache-dir cap does
# not cover: worst case on disk is about PREVIEW_DAILY_MB x 7 days plus one 50 MB package per
# concurrent preview (the bytes are reserved when the file is about to be sent, so concurrent previews
# cannot overshoot). The owner and sub-admins are exempt.
def _env_mb(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


PREVIEW_DAILY_BYTES = _env_mb("PREVIEW_DAILY_MB", 1024) * 1024 * 1024
# Sticker packs have their own: at up to 20 MB each, one stranger could otherwise use up the preview budget of all
STICKER_PACK_DAILY_BYTES = _env_mb("STICKER_PACK_DAILY_MB", 500) * 1024 * 1024
_preview_bytes = collections.deque()   # (monotonic time, bytes)
_preview_privileged = contextvars.ContextVar("preview_privileged", default=False)
_pack_bytes = collections.deque()      # (monotonic time, bytes) of sticker packs sent to strangers
_counting_as_pack = contextvars.ContextVar("counting_as_pack", default=False)


class _PreviewBudgetExceeded(Exception):
    """The daily byte budget would be exceeded by this file."""


_preview_bytes_total = 0   # running sum of _preview_bytes


def _expire_preview_bytes(now) -> int:
    """Drop entries older than a day from the deque and the running total (call with the lock held)."""
    global _preview_bytes_total
    while _preview_bytes and now - _preview_bytes[0][0] >= 86400:
        _preview_bytes_total -= _preview_bytes.popleft()[1]
    if not _preview_bytes:
        _preview_bytes_total = 0
    return _preview_bytes_total


def _preview_bytes_today() -> int:
    with _preview_budget_lock:
        return _expire_preview_bytes(time.monotonic())


def _count_preview_bytes(path) -> None:
    global _preview_bytes_total
    try:
        size = os.path.getsize(path)
    except (OSError, TypeError):
        return
    with _preview_budget_lock:
        _preview_bytes.append((time.monotonic(), size))
        _preview_bytes_total += size


def _pack_bytes_today() -> int:
    """At most a few dozen entries (the budget divided by the size of a pack), so they are simply summed."""
    with _preview_budget_lock:
        now = time.monotonic()
        while _pack_bytes and now - _pack_bytes[0][0] >= 86400:
            _pack_bytes.popleft()
        return sum(size for _, size in _pack_bytes)


def _reserve_pack_bytes(path) -> bool:
    """_reserve_preview_bytes for a sticker pack, against STICKER_PACK_DAILY_BYTES."""
    try:
        size = os.path.getsize(path)
    except (OSError, TypeError):
        return True
    used = _pack_bytes_today()
    with _preview_budget_lock:
        if used + size > STICKER_PACK_DAILY_BYTES:
            return False
        _pack_bytes.append((time.monotonic(), size))
        return True


def _reserve_preview_bytes(path) -> bool:
    """Check and count the bytes of a file about to be delivered, in one step: concurrent previews
    cannot overshoot the daily budget (the check at the start of a preview is only an early exit)."""
    global _preview_bytes_total
    try:
        size = os.path.getsize(path)
    except (OSError, TypeError):
        return True
    with _preview_budget_lock:
        now = time.monotonic()
        if _expire_preview_bytes(now) + size > PREVIEW_DAILY_BYTES:
            return False
        _preview_bytes.append((now, size))
        _preview_bytes_total += size
        return True


def _allow_global_preview_work() -> bool:
    now = time.monotonic()
    with _preview_budget_lock:
        while _preview_work_times and now - _preview_work_times[0] >= 86400:
            _preview_work_times.popleft()
        if len(_preview_work_times) >= PREVIEW_GLOBAL_PER_DAY:
            return False
        hour = sum(1 for t in reversed(_preview_work_times) if now - t < 3600)
        if hour >= PREVIEW_GLOBAL_PER_HOUR:
            return False
        _preview_work_times.append(now)
        return True


# Username lookups (contacts.ResolveUsername) are what Telegram limits most strictly. A resolved
# channel is remembered for an hour (an unresolvable one for 10 minutes) and the number of real
# lookups per hour is capped; past the cap the preview uses the public web embed only.
PREVIEW_RESOLVE_PER_DAY = 100
PREVIEW_ENTITY_TTL = 3600
PREVIEW_ENTITY_NEG_TTL = 600
PREVIEW_ENTITY_CACHE_MAX = 500
_preview_entities = collections.OrderedDict()   # username.lower() -> (entity or None, expires monotonic)
_preview_resolve_times = collections.deque()


def _has_username(entity, name: str) -> bool:
    """Whether name is the entity's username, or an active one of its usernames (case-insensitive)."""
    wanted = name.lower()
    if (getattr(entity, "username", None) or "").lower() == wanted:
        return True
    return any(u.active and u.username.lower() == wanted for u in getattr(entity, "usernames", None) or [])


async def _resolve_preview_entity(client, username: str):
    """The userbot's entity for a public username, from cache or a lookup; None if unavailable.

    get_input_entity answers from Telethon's session cache when it knows the name and only then
    falls back to contacts.ResolveUsername. Every attempt counts against the daily cap, so the
    cap bounds the worst case (it is below the daily preview budget, so it really binds)."""
    key = username.lower()
    now = time.monotonic()
    hit = _preview_entities.get(key)
    if hit and hit[1] > now:
        return hit[0]
    while _preview_resolve_times and now - _preview_resolve_times[0] >= 86400:
        _preview_resolve_times.popleft()
    if len(_preview_resolve_times) >= PREVIEW_RESOLVE_PER_DAY:
        logger.info(f"Preview: username lookup budget used up ({PREVIEW_RESOLVE_PER_DAY}/day); not resolving @{username}")
        return None
    _preview_resolve_times.append(now)
    try:
        peer = await asyncio.wait_for(client.get_input_entity(username), timeout=15.0)
        entity = await asyncio.wait_for(client.get_entity(peer), timeout=15.0)
        if not _has_username(entity, username):
            logger.info(f"Preview: no public username @{username} found through the userbot")
            entity = None
    except Exception as e:
        logger.warning(f"Userbot entity lookup failed for @{username}: {e}")
        entity = None
    _preview_entities[key] = (entity, now + (PREVIEW_ENTITY_TTL if entity is not None else PREVIEW_ENTITY_NEG_TTL))
    _preview_entities.move_to_end(key)
    while len(_preview_entities) > PREVIEW_ENTITY_CACHE_MAX:
        _preview_entities.popitem(last=False)
    return entity


# A new value empties the preview cache once on every instance, so that everything is fetched again.
PREVIEW_CACHE_GENERATION = "2"


def _preview_cache_dir() -> str:
    db_dir = os.path.dirname(os.path.abspath(database.DB_PATH)) if database.DB_PATH != ":memory:" else "/tmp"
    return os.path.join(db_dir, "cache", "posts")


def reset_preview_cache_once() -> None:
    """Empty the preview cache (database entries and files) once per PREVIEW_CACHE_GENERATION.

    Called when `serve` starts, before any message is handled. The mark is written last, so a run
    that was interrupted or could not delete a file is repeated at the next start."""
    if database.get_config("preview_cache_generation") == PREVIEW_CACHE_GENERATION:
        return
    database.clear_tg_post_cache()
    failed = 0
    try:
        with os.scandir(_preview_cache_dir()) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    os.unlink(entry.path)
                except FileNotFoundError:
                    pass
                except OSError:
                    failed += 1
    except FileNotFoundError:
        pass   # fresh install: nothing was ever cached
    except OSError:
        failed += 1
    if failed:
        logger.warning(f"Preview cache: {failed} file(s) could not be removed; trying again at the next start")
        return
    database.set_config("preview_cache_generation", PREVIEW_CACHE_GENERATION)
    logger.info("Preview cache emptied")


# The preview cache directory is capped by size; the oldest files go first.
PREVIEW_CACHE_MAX_BYTES = 200 * 1024 * 1024


def _evict_preview_cache(cache_dir: str, max_bytes: int = PREVIEW_CACHE_MAX_BYTES, keep: Optional[str] = None) -> int:
    """Delete the oldest files of cache_dir until it fits max_bytes. Returns bytes freed."""
    try:
        entries = []
        total = 0
        for e in os.scandir(cache_dir):
            if e.is_file(follow_symlinks=False):
                st = e.stat(follow_symlinks=False)
                entries.append((st.st_mtime, st.st_size, e.path))
                total += st.st_size
    except OSError:
        return 0
    freed = 0
    for _mtime, size, path in sorted(entries):
        if total <= max_bytes:
            break
        if keep and os.path.abspath(path) == os.path.abspath(keep):
            continue
        try:
            os.unlink(path)
            total -= size
            freed += size
        except OSError:
            pass
    return freed


def _discard_uncached_file(path: Optional[str], cache_allowed: bool) -> None:
    """A preview file that was not registered in the cache would stay on disk forever; once it has
    been handed to the core (which copies it) it is deleted."""
    if cache_allowed or not path:
        return
    try:
        os.unlink(path)
    except OSError:
        pass


def _limit_preview_work(func):
    @wraps(func)
    async def limited(*args, **kwargs):
        loop = asyncio.get_running_loop()
        semaphore = _preview_semaphores.setdefault(loop, asyncio.Semaphore(3))
        async with semaphore:
            return await func(*args, **kwargs)
    return limited


async def _send_preview_reply(bot, accid, chat_id, msg_data):
    import bot as _bot_module
    if getattr(msg_data, "file", None) and not _preview_privileged.get():
        reserve = _reserve_pack_bytes if _counting_as_pack.get() else _reserve_preview_bytes
        if not reserve(msg_data.file):
            raise _PreviewBudgetExceeded()
    await _wait_for_global_dc_rate_limit()
    return await asyncio.to_thread(_bot_module._dc_send_msg_with_stats, bot, accid, chat_id, msg_data)


def _react(bot, accid, msg_id, reaction: str):
    """Set (or clear) a reaction on a Delta Chat message."""
    if not msg_id:
        return
    try:
        bot.rpc.send_reaction(accid, msg_id, [reaction] if reaction else [])
    except Exception as e:
        logger.debug(f"Failed to set reaction on msg {msg_id}: {e}")


@_limit_preview_work
@_with_rich_post_inputs
async def _async_handle_direct_tg_post(bot, accid: int, dc_chat_id: int, username: str, post_id: int, dc_msg_id: Optional[int] = None, owner_requested: bool = False, privileged: bool = False):
    """Fetch and deliver a direct Telegram post to a Delta Chat conversation."""
    import bot as _bot_module
    clean_username = str(username).lstrip('@').strip()
    cache_key = f"{clean_username.lower()}/{post_id}"
    _preview_privileged.set(bool(privileged or owner_requested))
    over_byte_budget = not _preview_privileged.get() and _preview_bytes_today() >= PREVIEW_DAILY_BYTES
    try:
        # 1. Periodic cleanup of expired cache entries
        try:
            database.clear_expired_tg_post_cache(86400)
        except Exception:
            pass

        # 2. Check database cache
        cached = database.get_cached_tg_post(cache_key)
        if cached:
            post_type = cached.get("post_type")
            text = cached.get("text") or ""
            file_path = cached.get("file_path")
            if post_type in ("webxdc", "photo", "text") and not _preview_privileged.get() and not allow_command_reply():
                # a cached preview costs no fetch, but it is still a send: strangers share one reply budget
                logger.info(f"Direct TG post @{clean_username}/{post_id}: cached reply dropped, global reply budget used up")
                _react(bot, accid, dc_msg_id, "⛔")
                return
            if post_type in ("webxdc", "photo") and file_path and os.path.exists(file_path):
                if over_byte_budget:
                    logger.info(f"Direct TG post @{clean_username}/{post_id}: daily preview byte budget used up; not sending the file")
                    _react(bot, accid, dc_msg_id, "⛔")
                    return
                await _send_preview_reply(bot, accid, dc_chat_id, MsgData(text=text, file=file_path))
                logger.info(f"Direct TG post @{clean_username}/{post_id}: served from cache ({post_type})")
                _react(bot, accid, dc_msg_id, "☑️")
                return
            elif post_type == "text":
                await _send_preview_reply(bot, accid, dc_chat_id, MsgData(text=text))
                logger.info(f"Direct TG post @{clean_username}/{post_id}: served from cache (text)")
                _react(bot, accid, dc_msg_id, "☑️")
                return

        # 3. Cache miss: this costs Telegram requests, CPU and disk, so it shares a global budget
        if over_byte_budget or (not _preview_privileged.get() and not _allow_global_preview_work()):
            logger.info(f"Direct TG post @{clean_username}/{post_id}: global preview budget used up; not fetching")
            _react(bot, accid, dc_msg_id, "⛔")
            return
        rich_post: Optional[TelegramRichPost] = None
        tg_msg = None
        cache_allowed = True  # never cache a bot dialog: the cache is shared with every sender

        if _bot_module.userbot_client and _bot_module.userbot_client.is_connected():
            try:
                from telethon.tl.types import Channel, User
                entity = await _resolve_preview_entity(_bot_module.userbot_client, clean_username)
                if entity is None:
                    pass  # not resolvable, or the lookup budget is used up: the web embed below is used
                elif isinstance(entity, Channel) or (
                        isinstance(entity, User) and entity.bot and owner_requested and database.get_channel_by_tg_id(entity.id) is not None):
                    cache_allowed = isinstance(entity, Channel)
                    msgs = await asyncio.wait_for(_bot_module.userbot_client.get_messages(entity, ids=post_id), timeout=15.0)
                    if msgs:
                        tg_msg = msgs[0] if isinstance(msgs, list) else msgs
                else:
                    logger.info(f"Userbot refused direct post entity @{clean_username}/{post_id}: {type(entity).__name__}")
            except Exception as ub_err:
                logger.warning(f"Userbot entity/message fetch failed for @{clean_username}/{post_id}: {ub_err}")

        # Native Telethon RichMessage support (Layer 229+)
        if tg_msg and getattr(tg_msg, 'rich_message', None):
            try:
                rich_post = await _extract_telethon_rich_message(tg_msg, _bot_module.userbot_client, dc_chat_id=dc_chat_id)
            except Exception as rm_err:
                logger.warning(f"Failed extracting telethon rich message for @{clean_username}/{post_id}: {rm_err}")

        # Fallback to public web embed extraction
        if not rich_post:
            try:
                rich_post = await _bot_module._extract_public_tg_post_rich(clean_username, post_id)
            except Exception as ex_err:
                logger.warning(f"Public rich post extraction failed for @{clean_username}/{post_id}: {ex_err}")

        # Cache storage directory setup
        cache_dir = _preview_cache_dir()
        os.makedirs(cache_dir, exist_ok=True)
        await asyncio.to_thread(_evict_preview_cache, cache_dir)

        rich_mode = database.get_rich_mode()

        if rich_post:
            clean_title = rich_post.author_name or f"@{clean_username}"
            has_rich_content = bool(rich_post.text_markdown.strip() or rich_post.image_urls or rich_post.videos)
            is_rich = bool(rich_post.is_rich or len(rich_post.image_urls) > 1 or len(rich_post.videos) > 0)

            if has_rich_content and is_rich and rich_mode in ("webxdc", "both"):
                # Package as WebXDC
                xdc_name = f"{clean_username.lower()}_{post_id}.xdc"
                xdc_path = os.path.join(cache_dir, xdc_name)
                if await _bot_module._package_tg_post_webxdc(rich_post, xdc_path, dc_chat_id=dc_chat_id):
                    caption = f"📰 **{clean_title}**\n\n{rich_post.teaser}\n\n🔗 t.me/{clean_username}/{post_id}" if rich_post.teaser else f"📰 **{clean_title}**\n\n🔗 t.me/{clean_username}/{post_id}"
                    if cache_allowed:
                        database.add_cached_tg_post(cache_key, "webxdc", caption, xdc_path)
                    await _send_preview_reply(bot, accid, dc_chat_id, MsgData(text=caption, file=xdc_path))
                    _discard_uncached_file(xdc_path, cache_allowed)
                    logger.info(f"Direct TG post @{clean_username}/{post_id}: packaged and delivered as WebXDC")
                    _react(bot, accid, dc_msg_id, "☑️")
                    return
                else:
                    if os.path.exists(xdc_path):
                        try:
                            os.unlink(xdc_path)
                        except Exception:
                            pass

            if rich_post.image_urls:
                # Single photo or split mode
                img_url = rich_post.image_urls[0]
                img_name = f"{clean_username.lower()}_{post_id}.jpg"
                img_dest = os.path.join(cache_dir, img_name)
                if await _bot_module._download_image_to_file(img_url, img_dest, max_dim=1280, fmt="JPEG", quality=85):
                    text_body = rich_post.text_markdown.strip()
                    caption = f"📷 **{clean_title}**\n\n{text_body}\n\n🔗 t.me/{clean_username}/{post_id}" if text_body else f"📷 **{clean_title}**\n\n🔗 t.me/{clean_username}/{post_id}"
                    caption = _truncate(caption, _bot_module.DC_MAX_MSG_LEN)
                    if cache_allowed:
                        database.add_cached_tg_post(cache_key, "photo", caption, img_dest)
                    await _send_preview_reply(bot, accid, dc_chat_id, MsgData(text=caption, file=img_dest))
                    _discard_uncached_file(img_dest, cache_allowed)
                    logger.info(f"Direct TG post @{clean_username}/{post_id}: delivered as photo")
                    _react(bot, accid, dc_msg_id, "☑️")
                    return

            if rich_post.text_markdown.strip():
                # Plain text post
                text_body = rich_post.text_markdown.strip()
                caption = f"💬 **{clean_title}**\n\n{text_body}\n\n🔗 t.me/{clean_username}/{post_id}"
                caption = _truncate(caption, _bot_module.DC_MAX_MSG_LEN)
                if cache_allowed:
                    database.add_cached_tg_post(cache_key, "text", caption, None)
                await _send_preview_reply(bot, accid, dc_chat_id, MsgData(text=caption))
                logger.info(f"Direct TG post @{clean_username}/{post_id}: delivered as text")
                _react(bot, accid, dc_msg_id, "☑️")
                return

        # Fallback: if rich_post failed or had no content, but tg_msg exists from userbot
        if tg_msg:
            clean_title = getattr(tg_msg.chat, 'title', '') or (f"@{clean_username}" if clean_username else "Telegram")
            raw_text = tg_msg.raw_text or ""
            entities = getattr(tg_msg, 'entities', None)
            formatted_text = _format_telegram_entities(raw_text, entities) if entities else raw_text

            if tg_msg.media and hasattr(_bot_module.userbot_client, 'download_media'):
                media_type = type(tg_msg.media).__name__
                if media_type == 'MessageMediaPhoto':
                    img_name = f"{clean_username.lower()}_{post_id}.jpg"
                    img_dest = os.path.join(cache_dir, img_name)
                    try:
                        downloaded = await asyncio.wait_for(_bot_module.userbot_client.download_media(tg_msg.media, file=img_dest), timeout=60.0)
                        if downloaded and os.path.exists(downloaded):
                            caption = f"📷 **{clean_title}**\n\n{formatted_text}\n\n🔗 t.me/{clean_username}/{post_id}" if formatted_text else f"📷 **{clean_title}**\n\n🔗 t.me/{clean_username}/{post_id}"
                            caption = _truncate(caption, _bot_module.DC_MAX_MSG_LEN)
                            if cache_allowed:
                                database.add_cached_tg_post(cache_key, "photo", caption, downloaded)
                            await _send_preview_reply(bot, accid, dc_chat_id, MsgData(text=caption, file=downloaded))
                            _discard_uncached_file(downloaded, cache_allowed)
                            _react(bot, accid, dc_msg_id, "☑️")
                            return
                    except Exception as dl_err:
                        logger.warning(f"Failed downloading userbot media for @{clean_username}/{post_id}: {dl_err}")

            if formatted_text.strip():
                caption = f"💬 **{clean_title}**\n\n{formatted_text}\n\n🔗 t.me/{clean_username}/{post_id}"
                caption = _truncate(caption, _bot_module.DC_MAX_MSG_LEN)
                if cache_allowed:
                    database.add_cached_tg_post(cache_key, "text", caption, None)
                await _send_preview_reply(bot, accid, dc_chat_id, MsgData(text=caption))
                _react(bot, accid, dc_msg_id, "☑️")
                return

        logger.warning(f"Could not extract content for direct post link @{clean_username}/{post_id}")
        _react(bot, accid, dc_msg_id, "❌")
    except _PreviewBudgetExceeded:
        logger.info(f"Direct TG post @{clean_username}/{post_id}: daily preview byte budget would be exceeded; not sending the file")
        _react(bot, accid, dc_msg_id, "⛔")
    except Exception as e:
        logger.error(f"Error handling direct Telegram post @{clean_username}/{post_id}: {e}", exc_info=True)
        _react(bot, accid, dc_msg_id, "❌")


STICKER_STATUS_INTERVAL = 60.0   # a long conversion shows "(done/total)" after this long, then refreshes at this rate
PACK_DELIVERY_WAIT = 600.0       # how long the sent pack is watched for "delivered" or "failed"
PACK_DELIVERY_POLL_MAX = 15.0    # the pauses between looks grow from 1 s to this: about 45 RPCs at the very most
_DC_OUT_FAILED, _DC_OUT_DELIVERED = 24, 26      # core message states (26 and above: it left for the server)


async def _pack_delivery(bot, accid: int, msg_id: int) -> str:
    """"delivered", "failed" or "pending": what became of a sent message. send_msg only queues; a relay that
    refuses the size is answered later, or never (the core retries), so nothing is a success before "delivered"."""
    deadline = time.monotonic() + PACK_DELIVERY_WAIT
    pause = 1.0
    while True:
        try:
            state = (await asyncio.to_thread(bot.rpc.get_message, accid, msg_id)).state
        except Exception as e:
            logger.debug(f"Could not read the state of msg {msg_id}: {type(e).__name__}")
            state = None
        if state == _DC_OUT_FAILED:
            return "failed"
        if isinstance(state, int) and state >= _DC_OUT_DELIVERED:
            return "delivered"
        if time.monotonic() >= deadline:
            return "pending"
        await asyncio.sleep(pause)
        pause = min(pause * 2, PACK_DELIVERY_POLL_MAX)


def _sticker_caption(res) -> str:
    import sticker_packs
    lines = [f"🎴 {res.title}", f"{res.count} stickers"]
    lines += sticker_packs.describe_notes(res)
    lines.append("Tap a sticker to enlarge it, long tap to send it to a chat.")
    return "\n".join(lines)


async def _async_handle_sticker_pack(bot, accid: int, dc_chat_id: int, name: str, dc_msg_id: Optional[int], privileged: bool = False):
    """A message that is only a t.me/addstickers/<name> link: build (or fetch from the cache) the
    WebXDC sticker app and send it. The caller has set the "⏳" reaction. The progress is a "⏳" status
    message that appears after a minute and is edited once a minute (a reaction cannot carry text)."""
    import bot as _bot_module
    import sticker_packs
    _preview_privileged.set(bool(privileged))
    _counting_as_pack.set(True)
    status_id = None

    async def areact(*args):
        await asyncio.to_thread(_react, *args)   # a synchronous RPC behind a lock: never on the event loop

    async def tell(text):
        try:
            await _send_preview_reply(bot, accid, dc_chat_id, MsgData(text=text))
        except Exception as e:
            logger.debug(f"Sticker pack {name}: reply failed: {e}")

    try:
        if not privileged:
            # the same stranger budgets as the post previews, checked before any Telegram call or download
            if _pack_bytes_today() >= STICKER_PACK_DAILY_BYTES or not allow_command_reply():
                logger.info(f"Sticker pack {name}: stranger budget used up; not converting")
                await areact(bot, accid, dc_msg_id, "⛔")
                return
        client = _bot_module.userbot_client
        if not (client and client.is_connected()):
            await areact(bot, accid, dc_msg_id, "❌")
            await tell("❌ The Telegram userbot is not connected; try again later.")
            return
        root = _sticker_cache_root()
        try:
            job, cached = sticker_packs.start_pack_job(client, name, root, privileged=privileged, max_bytes=_bot_module.MAX_STICKER_PACK_SIZE)
        except sticker_packs.StickerPackError as e:
            await areact(bot, accid, dc_msg_id, "⛔")
            await tell(f"⛔ {e}")
            return
        res = cached
        last_text = None
        if job is not None:
            while not job.task.done():
                await asyncio.wait({job.task}, timeout=STICKER_STATUS_INTERVAL)
                if job.task.done():
                    break
                text = f"⏳ converting ({job.done}/{job.total})" if job.total else "⏳ converting"
                if text == last_text:
                    continue     # an edit is a real message on the relay: not for identical text
                last_text = text
                try:
                    await _wait_for_global_dc_rate_limit()
                    if status_id is None:
                        status_id = await asyncio.to_thread(_bot_module._dc_send_msg_with_stats, bot, accid, dc_chat_id, MsgData(text=text))
                    else:
                        await asyncio.to_thread(bot.rpc.send_edit_request, accid, status_id, text)
                except Exception as e:
                    logger.debug(f"Sticker pack {name}: status update failed: {e}")
            res = job.task.result()   # raises what the job raised
        if not res or not os.path.isfile(res.path):
            raise sticker_packs.StickerPackError("The sticker app is gone from the cache; send the link again.")
        size = os.path.getsize(res.path)
        sent_id = await _send_preview_reply(bot, accid, dc_chat_id, MsgData(text=_sticker_caption(res), file=res.path))
        outcome = await _pack_delivery(bot, accid, sent_id) if isinstance(sent_id, int) else "delivered"
        described = f"{res.count}/{res.total} stickers, {size / 1048576:.1f} MB, {'cache' if res.from_cache else 'built'}"
        if outcome == "delivered":
            logger.info(f"Sticker pack {name}: delivered {described}")
            await areact(bot, accid, dc_msg_id, "☑️")
        elif outcome == "failed":
            logger.warning(f"Sticker pack {name}: msg {sent_id} could not be sent ({described}); a mail server may not accept a message of this size (MAX_STICKER_PACK_SIZE_MB)")
            await areact(bot, accid, dc_msg_id, "❌")
            await tell(f"❌ The sticker pack was not sent: the mail server did not accept it ({size / 1048576:.0f} MB). The bot's owner can lower MAX_STICKER_PACK_SIZE_MB.")
        else:
            logger.warning(f"Sticker pack {name}: msg {sent_id} still not sent after {PACK_DELIVERY_WAIT:.0f} s ({described})")
            await tell(f"⏳ The mail server has not accepted the sticker pack ({size / 1048576:.0f} MB) yet; it may be too large for it.")
    except _PreviewBudgetExceeded:
        await areact(bot, accid, dc_msg_id, "⛔")
        await tell("⛔ The daily limit for files sent to strangers is used up; try again tomorrow.")
    except sticker_packs.StickerPackError as e:
        logger.info(f"Sticker pack {name}: {e}")
        await areact(bot, accid, dc_msg_id, "❌")
        await tell(f"❌ {e}")
    except Exception as e:
        logger.error(f"Sticker pack {name} failed: {type(e).__name__}: {e}", exc_info=True)
        await areact(bot, accid, dc_msg_id, "❌")
        await tell("❌ Could not convert the sticker pack.")
    finally:
        if status_id is not None:
            try:
                await asyncio.to_thread(bot.rpc.delete_messages, accid, [status_id])
            except Exception as e:
                logger.debug(f"Sticker pack {name}: could not remove the status message: {e}")


def _sticker_cache_root() -> str:
    db_dir = os.path.dirname(os.path.abspath(database.DB_PATH)) if database.DB_PATH != ":memory:" else tempfile.gettempdir()
    return os.path.join(db_dir, "cache", "stickers")


def handle_dc_webxdc_update(bot, accid, event):
    """A webxdc status update arrived (2.42.0). Only a sticker request from our own sticker app does anything; every
    other update of every app costs one counter check here and is dropped. The work runs on the main loop."""
    import bot as _bot_module
    msg_id = getattr(event, "msg_id", None)
    serial = getattr(event, "status_update_serial", None)
    if isinstance(msg_id, bool) or not isinstance(msg_id, int) or isinstance(serial, bool) or not isinstance(serial, int) or serial < 1:
        logger.info(f"Webxdc update event ignored: no usable msg_id/serial ({type(msg_id).__name__}, {type(serial).__name__})")
        return
    if not _bot_module.main_loop or not _bot_module.main_loop.is_running():
        logger.info(f"Webxdc update event msg {msg_id} serial {serial} ignored: main loop not running")
        return
    if not sticker_packs.allow_tap_event():
        logger.info(f"Webxdc update event msg {msg_id} serial {serial} dropped: event rate limit")
        return
    logger.info(f"Webxdc update event: msg {msg_id} serial {serial}")
    asyncio.run_coroutine_threadsafe(_async_handle_sticker_tap(bot, accid, msg_id, serial), _bot_module.main_loop)


async def _async_handle_sticker_tap(bot, accid: int, msg_id: int, serial: int):
    """Answer a "send me sticker i" status update with the sticker as a Sticker message in the same chat, then ack.

    The sticker is shown under the tapper's name (override_sender_name, as bridged messages show their author):
    a sticker has no caption. Delta Chat does not give the bot the sender of an update, so the name is the one the
    tapper's client put in the request (webxdc.selfName), cleaned and cut to 64 characters; a member can claim
    another member's name.

    Trusted: only the app message itself (sent by the bot, a sticker app of the cache). The update says nothing but
    a request id and an index. Per tap: one RPC for the update, one for the app message, one zip read, one send,
    one ack, each off the event loop.

    2.42.1: every step logs one INFO line (ids only, never a name or a file), and a tap on a sticker app the bot did
    not send (a forwarded copy) is answered with an error at once instead of being dropped, so the app falls back
    to sendToChat in a second instead of after its timeout."""
    import bot as _bot_module

    async def answer(payload):
        try:
            await asyncio.to_thread(bot.rpc.send_webxdc_status_update, accid, msg_id, json.dumps({"payload": payload}), "")
        except Exception as e:
            logger.warning(f"Sticker tap msg {msg_id}: could not send the {payload.get('k')} answer: {type(e).__name__}: {e}")
            return False
        return True

    tmp = rid = None
    try:
        raw = await asyncio.to_thread(bot.rpc.get_webxdc_status_updates, accid, msg_id, serial - 1)
        tap = None
        for item in json.loads(raw) if isinstance(raw, str) and len(raw) < 1_000_000 else []:
            if isinstance(item, dict) and item.get("serial") == serial:
                tap = sticker_packs.parse_tap(item.get("payload"))
                break
        if tap is None:
            logger.debug(f"Webxdc update msg {msg_id} serial {serial}: not a sticker request (ack, other app, junk)")
            return                      # acks (our own), other apps, junk
        rid, index, who = tap
        logger.info(f"Sticker tap: msg {msg_id} serial {serial} request {rid} sticker #{index + 1}")
        msg = await asyncio.to_thread(bot.rpc.get_message, accid, msg_id)
        # The message snapshot names the type `view_type` (core's `viewType`, snake-cased by AttrDict); `viewtype` is only the
        # MsgData input field. 2.42.1 read `viewtype`, which is never there, and rejected every tap (2.42.2).
        if getattr(msg, "view_type", None) != MessageViewtype.WEBXDC or not getattr(msg, "file", None):
            logger.info(f"Sticker tap {rid}: rejected, msg {msg_id} is not a webxdc message")
            return
        ident = await asyncio.to_thread(sticker_packs.read_pack_identity, msg.file)
        if ident is None:
            logger.info(f"Sticker tap {rid}: rejected, msg {msg_id} is not a sticker app of this bot's format")
            return                      # not a sticker app
        if not sticker_packs.first_request(msg_id, rid):
            logger.info(f"Sticker tap {rid}: ignored, request already handled")
            return                      # delivered twice
        if getattr(msg, "from_id", None) != 1:
            # A forwarded copy or someone else's app: never serve it, but say so at once (the app then offers the picture).
            logger.info(f"Sticker tap {rid}: rejected, msg {msg_id} in chat {msg.chat_id} was not sent by the bot (from_id {getattr(msg, 'from_id', None)}); answering err/foreign")
            await answer({"k": "err", "id": rid, "r": "foreign"})
            return
        if not sticker_packs.allow_tap(msg.chat_id):
            logger.info(f"Sticker tap {rid} in chat {msg.chat_id}: rate limit")
            await answer({"k": "err", "id": rid, "r": "rate"})
            return
        tmp = await asyncio.to_thread(tempfile.mkdtemp, "tgb-sticker-")
        try:
            path = await asyncio.to_thread(sticker_packs.extract_sticker, _sticker_cache_root(), ident[0], ident[1], index, tmp)
        except sticker_packs.StickerPackError as e:
            logger.info(f"Sticker tap {rid} {ident[0]}#{index}: {e}")
            await answer({"k": "err", "id": rid, "r": str(e)})
            return
        await _wait_for_global_dc_rate_limit()
        await asyncio.to_thread(_bot_module._dc_send_msg_with_stats, bot, accid, msg.chat_id, MsgData(file=path, viewtype=MessageViewtype.STICKER, override_sender_name=who or None))
        logger.info(f"Sticker tap {rid}: sticker {ident[0]}#{index + 1} sent to chat {msg.chat_id}")
        if await answer({"k": "ack", "id": rid}):
            logger.info(f"Sticker tap {rid}: ack sent on msg {msg_id}")
    except Exception as e:
        logger.warning(f"Sticker tap on msg {msg_id} failed: {type(e).__name__}: {e}")
        if rid:
            await answer({"k": "err", "id": rid, "r": "send"})
    finally:
        if tmp:
            await asyncio.to_thread(shutil.rmtree, tmp, True)


def handle_dc_info_message(bot, accid, event):
    """Handle Delta Chat system/info messages (like member additions)."""
    import bot as _bot_module
    
    msg = event.msg
    dc_chat_id = msg.chat_id
    
    # Get the system_message_type in a robust way - it can be an int, enum, or string
    smt = msg.system_message_type
    smt_str = str(smt).lower() if smt is not None else ""
    
    # Log every info message to help debug - only at debug level to avoid noise
    logger.debug(f"DC info msg in chat {dc_chat_id}: system_message_type={smt!r} ({smt_str!r})")
    
    # Match member-added/joined events regardless of how the library represents them:
    # - As enum: SystemMessageType.MEMBER_ADDED_TO_GROUP / .MEMBER_JOINED_GROUP
    # - As string: "MemberAddedToGroup", "member_added_to_group", etc.
    # - As int: whatever the underlying value happens to be
    is_member_event = False
    try:
        if smt == SystemMessageType.MEMBER_ADDED_TO_GROUP:
            is_member_event = True
        elif hasattr(SystemMessageType, 'MEMBER_JOINED_GROUP') and smt == SystemMessageType.MEMBER_JOINED_GROUP:
            is_member_event = True
    except Exception:
        pass
    
    # Also match by string representation as a fallback
    if not is_member_event:
        member_keywords = ("memberadded", "member_added", "memberjoined", "member_joined")
        is_member_event = any(kw in smt_str.replace(" ", "").replace("_", "") for kw in
                              ("memberadded", "memberjoined"))
    
    if is_member_event:
        logger.info(f"Member event detected in DC chat {dc_chat_id} (type={smt!r}). History is resent automatically by core.")


# The "🔗 t.me/channel/123" footer the bridge appends to every relayed post.
_BOT_POST_FOOTER_RE = re.compile(r'^\s*🔗\s*t\.me/', re.MULTILINE)


def _find_direct_post_link(text):
    """Return the TG_POST_URL_RE match for a post link a user shared, or None.

    Only full links (https://t.me/channel/123, as copied from Telegram) count.
    Text carrying the bridge's own "🔗 t.me/..." footer is a relayed post being
    forwarded back into a chat, so it is ignored to avoid re-posting it.
    """
    import bot as _bot_module
    if not text or _BOT_POST_FOOTER_RE.search(text):
        return None
    for m in _bot_module.TG_POST_URL_RE.finditer(text):
        if re.match(r'https?://', m.group(0), re.IGNORECASE):
            return m
    return None


_GREETED_CONFIG_KEY = "greeted_contacts"
_GREETED_MAX = 2000
_greeted_ids = None   # ordered list of contact ids, loaded lazily from one config row
_greeted_lock = threading.Lock()


def _load_greeted():
    global _greeted_ids
    if _greeted_ids is None:
        try:
            _greeted_ids = [int(x) for x in json.loads(database.get_config(_GREETED_CONFIG_KEY) or "[]")]
        except Exception:
            _greeted_ids = []
    return _greeted_ids


def _already_greeted(contact_id) -> bool:
    with _greeted_lock:
        return contact_id in _load_greeted()


def _mark_greeted(contact_id) -> None:
    with _greeted_lock:
        ids = _load_greeted()
        ids.append(contact_id)
        del ids[:-_GREETED_MAX]
        try:
            database.set_config(_GREETED_CONFIG_KEY, json.dumps(ids))
        except Exception as e:
            logger.warning(f"Could not store the greeted contacts: {e}")


def handle_dc_message(bot, accid, event):
    """Relay Delta Chat messages to Telegram (replies made on the way are tied to the sender)."""
    with reply_context(bot, accid, getattr(getattr(event, "msg", None), "from_id", None)):
        return _handle_dc_message(bot, accid, event)


def _handle_dc_message(bot, accid, event):
    import bot as _bot_module

    msg = event.msg
    dc_chat_id = msg.chat_id
    from_id = msg.from_id

    # Detect new users in private chats and send help
    try:
        chat_info = bot.rpc.get_basic_chat_info(accid, dc_chat_id)
        if _parse_chat_info_is_private(chat_info):
            # Greet each contact once (the greeted ids are one bounded config row, not a row each)
            if not _already_greeted(from_id) and not bot.has_command(event.command):
                _mark_greeted(from_id)
                sender_email = bot.rpc.get_contact(accid, from_id).address
                help_text = get_dc_help_text(bot, accid, sender_email, from_id)
                _dc_reply_with_stats(bot, accid, dc_chat_id, MsgData(text=help_text))
    except Exception as e:
        logger.warning(f"Greeting check failed: {e}")

    if bot.has_command(event.command):
        return  # Ignore standard commands
    
    # Handle /channelN and /channelNqr commands for subscriptions
    text = msg.text or ""
    cmd = text.split()[0] if text else ""

    # /channelN, /channelNqr and /channelsyncN are commands too: the same per-sender limit applies
    if cmd.startswith("/channel") and any(c.isdigit() for c in cmd) and not security_allow_command((accid, from_id)) and cached_privilege(accid, from_id) is not True:
        logger.info(f"Command {cmd[:20]} from contact {from_id} dropped: per-sender command limit")
        return

    # Handle /channelssyncN and /channelsyncN commands
    if (cmd.startswith("/channelssync") or cmd.startswith("/channelsync")) and any(c.isdigit() for c in cmd):
        if not _bot_module._is_dc_admin(bot, accid, msg.from_id):
            _dc_reply_with_stats(bot, accid, dc_chat_id, MsgData(text="❌ Only administrators can sync channels."))
            return
        
        import re
        match = re.search(r'(\d+)', cmd)
        if match:
            channel_id = int(match.group(1))
            if _bot_module.main_loop:
                asyncio.run_coroutine_threadsafe(
                    async_update_channels_dc(bot, accid, dc_chat_id, channel_id),
                    _bot_module.main_loop
                )
            return
    
    if cmd.startswith("/channel") and any(c.isdigit() for c in cmd):
        try:
            is_qr = cmd.endswith("qr")
            id_str = cmd[8:-2] if is_qr else cmd[8:]
            if not id_str.isdigit():
                 # Handle cases like /channel123qr where id_str is "123"
                 import re
                 match = re.search(r'(\d+)', cmd[8:])
                 if match:
                     channel_id = int(match.group(1))
                 else:
                     return # Not a valid command
            else:
                channel_id = int(id_str)
                
            ch = database.get_channel_by_id(channel_id)
            if ch:
                # Security Check:
                # 1. If public, everyone can join. 
                # 2. If private, only admin/creator can join.
                is_public = bool(ch.get('tg_channel_username'))
                
                if not is_public:
                    # Check if sender is admin or sub-admin
                    is_admin = _bot_module._is_dc_admin(bot, accid, msg.from_id)
                    
                    # Also check if they are the creator of this bridge (optional but good)
                    # Note: sub-admins are identified by TG ID in the DB, so for DC we mostly rely on admin_dc_email
                    
                    if not is_admin:
                        sub_fp = _bot_module._dc_subadmin_fp(bot, accid, msg.from_id)
                        if sub_fp and database.get_channel_dc_creator(ch['id']) == sub_fp:
                            is_admin = True

                    if not is_admin:
                        # Deny access to private channels for regular users
                        _dc_reply_with_stats(bot, accid, dc_chat_id, MsgData(text=f"❌ Channel #{channel_id} not found."))
                        return

                if not is_public and not _bot_module._is_private_chat(bot, accid, dc_chat_id):
                    _dc_reply_with_stats(bot, accid, dc_chat_id, MsgData(text="❌ Ask for this invite in a private chat with the bot."))
                    return

                invite_link = ch.get('invite_link', '')
                if not invite_link:
                    _dc_reply_with_stats(bot, accid, dc_chat_id, MsgData(text="❌ No invite link available for this channel."))
                    return
                
                if is_qr:
                    import qrcode
                    import tempfile
                    import os
                    
                    qr = qrcode.QRCode(version=1, box_size=10, border=5)
                    qr.add_data(invite_link)
                    qr.make(fit=True)
                    img = qr.make_image(fill_color="black", back_color="white")
                    
                    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
                        tmp_path = tmp.name
                        img.save(tmp_path)
                    
                    title = ch.get('title')
                    if not title:
                         try:
                             chat_info = bot.rpc.get_basic_chat_info(accid, ch['dc_chat_id'])
                             title = chat_info.get("name", "channel")
                         except Exception:
                             title = "channel"
                    
                    # Format caption: Only include t.me link if it exists
                    tg_username = ch.get('tg_channel_username')
                    link_part = f" (t.me/{tg_username})" if tg_username else ""
                    
                    # The reply is queued and sent later: it deletes tmp_path itself afterwards
                    _dc_reply_with_stats(bot, accid, dc_chat_id, MsgData(
                        text=f"📷 QR Code for **{title}**{link_part}", 
                        file=tmp_path
                    ), cleanup=tmp_path)
                else:
                    title = ch.get('title')
                    if not title:
                         try:
                             chat_info = bot.rpc.get_basic_chat_info(accid, ch['dc_chat_id'])
                             title = chat_info.get("name", "channel")
                         except Exception:
                             title = "channel"
                    
                    tg_username = ch.get('tg_channel_username')
                    link_part = f" (t.me/{tg_username})" if tg_username else ""
                    _dc_reply_with_stats(bot, accid, dc_chat_id, MsgData(text=f"🔗 Join channel **{title}**{link_part}:\n\n{invite_link}"))
                return
            else:
                _dc_reply_with_stats(bot, accid, dc_chat_id, MsgData(text=f"❌ Channel #{channel_id} not found."))
                return
        except Exception as e:
            logger.error(f"Error handling /channelN(qr): {e}")
            return

    # Skip bot's own messages to prevent echo loops
    if msg.from_id == 1 or (_bot_module.bot_contact_id and msg.from_id == _bot_module.bot_contact_id):
        return

    # Check for direct Telegram post links (e.g. t.me/channel/123)
    raw_text = (msg.text or "").strip()
    # Anti-loop guard: never process links from bot preview cards or from bot accounts
    if raw_text and not raw_text.startswith(("/", "📰", "🌐", "🤖", "📷", "💬")):
        is_bot_sender = getattr(msg, "is_bot", False) is True
        if not is_bot_sender:
            try:
                c = bot.rpc.get_contact(accid, msg.from_id)
                if getattr(c, "is_bot", False) is True:
                    is_bot_sender = True
            except Exception:
                pass

        sticker_name = None if is_bot_sender else sticker_packs.parse_sticker_set_link(raw_text)
        if sticker_name:
            is_privileged = is_privileged_sender(bot, accid, msg.from_id)   # cached for a minute: no RPC per message
            if not is_privileged and not sticker_packs.allow_user_request(msg.from_id):
                logger.debug("Sticker pack request limit exceeded for DC contact %s", msg.from_id)
                _react(bot, accid, msg.id, "⛔")
            elif _bot_module.main_loop and _bot_module.main_loop.is_running():
                logger.info(f"Detected sticker pack link {sticker_name} in DC chat {dc_chat_id}")
                _react(bot, accid, msg.id, "⏳")
                asyncio.run_coroutine_threadsafe(
                    _bot_module._async_handle_sticker_pack(bot, accid, dc_chat_id, sticker_name, msg.id, privileged=is_privileged),
                    _bot_module.main_loop)
            else:
                _react(bot, accid, msg.id, "❌")
        elif not is_bot_sender:
            tg_post_m = _find_direct_post_link(raw_text)
            if tg_post_m:
                post_username = tg_post_m.group(1)
                post_id_str = tg_post_m.group(2)
                if post_username.lower() != "c" and post_id_str.isdigit():
                    if not _allow_preview_request(msg.from_id):
                        logger.debug("Direct TG post preview limit exceeded for DC contact %s", msg.from_id)
                        _react(bot, accid, msg.id, "⛔")
                        return
                    target_post_id = int(post_id_str)
                    logger.info(f"Detected direct Telegram post link for @{post_username}/{target_post_id} in DC chat {dc_chat_id}")
                    is_owner_sender = _bot_module._is_dc_admin(bot, accid, msg.from_id)
                    # owner and sub-admins are not held to the global preview budgets
                    is_privileged_preview = bool(is_owner_sender or _bot_module._dc_subadmin_fp(bot, accid, msg.from_id))
                    # React immediately, synchronously: the async task below may sit queued
                    # behind other work on the shared userbot event loop for a while before
                    # it gets to run its own "⏳" reaction.
                    _react(bot, accid, msg.id, "⏳")
                    if _bot_module.main_loop and _bot_module.main_loop.is_running():
                        asyncio.run_coroutine_threadsafe(
                            _bot_module._async_handle_direct_tg_post(bot, accid, dc_chat_id, post_username, target_post_id, msg.id, owner_requested=is_owner_sender, privileged=is_privileged_preview),
                            _bot_module.main_loop
                        )
                    else:
                        try:
                            loop = asyncio.get_event_loop()
                            if loop.is_running():
                                asyncio.create_task(_bot_module._async_handle_direct_tg_post(bot, accid, dc_chat_id, post_username, target_post_id, msg.id, owner_requested=is_owner_sender, privileged=is_privileged_preview))
                            else:
                                loop.run_until_complete(_bot_module._async_handle_direct_tg_post(bot, accid, dc_chat_id, post_username, target_post_id, msg.id, owner_requested=is_owner_sender, privileged=is_privileged_preview))
                        except RuntimeError:
                            asyncio.run(_bot_module._async_handle_direct_tg_post(bot, accid, dc_chat_id, post_username, target_post_id, msg.id, owner_requested=is_owner_sender, privileged=is_privileged_preview))

    # Only relay group messages
    try:
        chat_info = bot.rpc.get_basic_chat_info(accid, dc_chat_id)
        if _parse_chat_info_is_private(chat_info):
            return
    except Exception:
        return

    # Check if this is chat is bridged
    tg_chats = database.get_tg_chats(dc_chat_id)
    if not tg_chats or not _bot_module.tg_app:
        return

    # Senders the owner chose not to relay (/filterbot), recognised by key fingerprint
    filtered_fp = filtered_sender_fp(bot, accid, from_id)
    if filtered_fp:
        logger.info(f"DC→TG: not relaying msg {msg.id} in DC chat {dc_chat_id}: sender key …{filtered_fp[-8:]} is in the bot filter list")
        database.pop_pending_download(msg.id)
        return

    # Rate limit check
    if _is_rate_limited(dc_chat_id, from_id):
        _notify_not_relayed(bot, accid, dc_chat_id, from_id, msg.id)
        return

    # The attachment of a message we were waiting for has arrived (the core reports a completed
    # post-message to bots as a new message): relay it now; the timeout then finds nothing to do
    database.pop_pending_download(msg.id)

    relay_dc_message_to_tg(bot, accid, msg, tg_chats)


def _notify_not_relayed(bot, accid, dc_chat_id: int, from_id: int, msg_id: int):
    """A message over the rate limit gets a ⛔ reaction (not every message of a flood)."""
    if rate_notice_due(dc_chat_id, from_id):
        logger.warning(f"DC→TG: rate limit reached in DC chat {dc_chat_id}; msg {msg_id} is not relayed")
        _react(bot, accid, msg_id, "⛔")


def _run_held_sync(kind: str, chat_id: int, cost: int, msg_id: int, handler, bot, accid, event):
    wait = sync_room_in(chat_id, cost)
    if wait:   # others took the chat's allowance first: wait on, without asking the core anything
        _timeouts.schedule(wait, _run_held_sync, kind, chat_id, cost, msg_id, handler, bot, accid, event)
        return
    release_sync(kind, msg_id)
    handler(bot, accid, event)


def _sync_later(delay: float, kind: str, chat_id: int, cost: int, msg_id: int, handler, bot, accid, event):
    """Run an edit or reaction handler again when its turn comes; it then reads the latest state."""
    if hold_sync(kind, msg_id):
        _timeouts.schedule(delay, _run_held_sync, kind, chat_id, cost, msg_id, handler, bot, accid, event)
    else:
        logger.warning(f"DC→TG: too many messages wait to be synced; {kind} of msg {msg_id} in DC chat {chat_id} is not sent")


def relay_dc_message_to_tg(bot, accid, msg, tg_chats, note: str = None):
    """Sends one DC message (text, sender, reply, file) to every mapped Telegram chat.
    note: appended to the text, e.g. when the attachment could not be downloaded."""
    import bot as _bot_module
    dc_chat_id = msg.chat_id

    try:
        sender_contact = bot.rpc.get_contact(accid, msg.from_id)
        sender_name = dc_sender_label(msg.override_sender_name or sender_contact.display_name or sender_contact.address,
                                      overridden=bool(msg.override_sender_name))
    except Exception:
        sender_name = "Unknown"

    text = msg.text or ""
    text = DC_FALLBACK_PATTERN.sub('', text).strip()
    if note:
        text = f"{text}\n{note}" if text else note

    # Do not relay command messages (starting with '/') to Telegram
    if text.startswith('/'):
        logger.info(f"DC→TG: Suppressed command message starting with slash: '{text[:30]}...'")
        return

    file_path = getattr(msg, 'file', None) or None
    # the message snapshot names the type `view_type`; `viewtype` is only the MsgData input field
    viewtype = getattr(msg, 'view_type', None) or ''
    if note and not file_path:
        viewtype = ''      # the download has failed already (the note says so): nothing to wait for
    is_media = viewtype in DC_MEDIA_VIEWTYPES

    # Skip messages with neither text nor file
    if not text and not file_path and not is_media:
        return

    # HTML-escape both name and text to prevent injection
    safe_name = html.escape(sender_name)
    safe_text = html.escape(text) if text else ""

    # Check if this is a reply to another message
    reply_quote = None
    if hasattr(msg, 'quote') and msg.quote:
        quote_text = msg.quote.get('text', '') if isinstance(msg.quote, dict) else ''
        quote_text = DC_FALLBACK_PATTERN.sub('', quote_text).strip()
        if quote_text:
            short_quote = _truncate(quote_text, 50)
            reply_quote = f"<i>↩ {html.escape(short_quote)}</i>\n"

    # Determine if this is a media message
    # a sticker goes out as one (relay.py); its photo or document fallback is chosen by the suffix
    is_image = viewtype == 'Image' or (
        file_path and file_path.lower().endswith(('.jpg', '.jpeg', '.png', '.gif', '.webp'))
    )
    is_video = viewtype == 'Video' or (
        viewtype not in ('Voice', 'Audio') and file_path and file_path.lower().endswith(('.mp4', '.mov', '.avi', '.mkv'))
    )
    is_voice = viewtype in ('Voice', 'Audio')

    # Send to all mapped Telegram chats
    for tg_chat_id in tg_chats:
        try:
            tg_reply_id = None
            if hasattr(msg, 'quote') and msg.quote:
                quote_msg_id = msg.quote.get('message_id') if isinstance(msg.quote, dict) else None
                if quote_msg_id:
                    tg_reply_id = database.get_tg_msg_id(quote_msg_id, dc_chat_id, tg_chat_id)

            # Build caption/text for this specific chat
            chat_reply_quote = reply_quote if not tg_reply_id else None
            
            if safe_text:
                if chat_reply_quote:
                    formatted_msg = f"{chat_reply_quote}<b>{safe_name}</b>: {safe_text}"
                else:
                    formatted_msg = f"<b>{safe_name}</b>: {safe_text}"
            else:
                formatted_msg = f"<b>{safe_name}</b>"
            formatted_msg = _truncate(formatted_msg, _bot_module.TG_MAX_MSG_LEN)

            if _bot_module.main_loop:
                asyncio.run_coroutine_threadsafe(
                    async_relay_to_tg(tg_chat_id, dc_chat_id, msg.id, file_path, formatted_msg, tg_reply_id, is_image, is_video, is_voice, viewtype, getattr(msg, 'file_name', None) or None),
                    _bot_module.main_loop
                )
        except Exception as e:
            bot.logger.error(f"Error scheduling relay of DC msg {msg.id} to TG chat {tg_chat_id}: {e}")


# Bridged messages waiting for their large attachment: relayed when it is downloaded, or after this
# many seconds without it (text and a note), so a message is never lost silently.
PENDING_DOWNLOAD_TIMEOUT = 120
ATTACHMENT_FAILED_NOTE = "📎 [attachment could not be downloaded]"
_seen_pre_messages = collections.OrderedDict()  # pre-message ids already handled (MsgsChanged repeats)
_not_pre_messages = collections.OrderedDict()   # ids checked and found to be ordinary messages (negative cache)
_own_messages = collections.OrderedDict()       # ids of our own outgoing messages: their state changes are ignored
_NOT_PRE_CACHE_MAX = 2000


def _remember_own(msg_id: int) -> None:
    _own_messages[msg_id] = True
    while len(_own_messages) > _NOT_PRE_CACHE_MAX:
        _own_messages.popitem(last=False)


def _remember_not_pre(msg_id: int) -> None:
    _not_pre_messages[msg_id] = True
    while len(_not_pre_messages) > _NOT_PRE_CACHE_MAX:
        _not_pre_messages.popitem(last=False)


def handle_pre_message(bot, accid, msg_id: int, msg=None) -> bool:
    """A pre-message: the text and file metadata of a message with a large attachment, whose
    post-message (the file) is over download_limit. The core does not report it to bots as a new
    message (no IncomingMsg until the file is there), only with MsgsChanged - so it is caught here.
    Bridged group: request the file; the core then reports the full message as new and
    handle_dc_message relays it. Other chats: handle the text now (Telegram link previews).
    Returns True if msg_id was such a message."""
    if msg_id in _seen_pre_messages:
        return False
    if msg is None:
        try:
            msg = bot.rpc.get_message(accid, msg_id)
        except Exception:
            return False
    if getattr(msg, "download_state", None) != "Available" or (msg.from_id or 0) <= 9:
        return False
    _seen_pre_messages[msg_id] = True
    while len(_seen_pre_messages) > 2000:
        _seen_pre_messages.popitem(last=False)
    if (msg.text or "").strip().startswith('/'):
        return True  # commands are neither relayed nor need their attachment
    if database.get_tg_chats(msg.chat_id):
        if filtered_sender_fp(bot, accid, msg.from_id):
            return  # a filtered sender (/filterbot): do not even fetch the attachment
        if _rate_limit_exceeded(msg.chat_id, msg.from_id):
            _notify_not_relayed(bot, accid, msg.chat_id, msg.from_id, msg_id)
            return True  # handle_dc_message would drop it for the chat's rate limit: do not fetch the attachment
        request_attachment_download(bot, accid, msg_id, msg.chat_id)
    else:
        handle_dc_message(bot, accid, _PreMessageEvent(msg))
    return True


class _PreMessageEvent:
    """What handle_dc_message reads from a NewMessage event, for a pre-message."""
    def __init__(self, msg):
        self.msg, self.command, self.payload = msg, "", ""


def request_attachment_download(bot, accid, msg_id: int, dc_chat_id: int):
    """Asks the core for the post-message of a bridged message and remembers it (in the database,
    so a restart does not lose it). The core reports progress with MsgsChanged for msg_id."""
    database.add_pending_download(msg_id, dc_chat_id)
    try:
        bot.rpc.download_full_message(accid, msg_id)
        logger.info(f"DC→TG: downloading the attachment of msg {msg_id} in bridged chat {dc_chat_id} before relaying")
    except Exception as e:
        logger.warning(f"DC→TG: could not request the attachment of msg {msg_id}: {e}")
        resolve_pending_download(bot, accid, msg_id, timed_out=True)
        return
    _schedule_pending_timeout(bot, accid, msg_id, PENDING_DOWNLOAD_TIMEOUT)


class _TimeoutScheduler:
    """One daemon thread runs all pending-download timeouts, in due order. (A threading.Timer per
    waiting message meant one thread per message for up to two minutes.)"""

    def __init__(self):
        self._heap = []
        self._cond = threading.Condition()
        self._seq = 0
        self._thread = None

    def schedule(self, delay: float, func, *args, **kwargs):
        with self._cond:
            self._seq += 1
            heapq.heappush(self._heap, (time.monotonic() + delay, self._seq, func, args, kwargs))
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, daemon=True, name="pending-download-timeouts")
                self._thread.start()
            self._cond.notify()

    def pending(self) -> int:
        with self._cond:
            return len(self._heap)

    def _run(self):
        while True:
            with self._cond:
                while not self._heap:
                    if not self._cond.wait(timeout=300):
                        if not self._heap:
                            self._thread = None
                            return   # idle: the thread ends, the next schedule() starts a new one
                due, _seq, func, args, kwargs = self._heap[0]
                wait = due - time.monotonic()
                if wait > 0:
                    self._cond.wait(timeout=wait)
                    continue
                heapq.heappop(self._heap)
            try:
                func(*args, **kwargs)
            except Exception as e:
                logger.warning(f"Pending-download timeout handler failed: {e}")


_timeouts = _TimeoutScheduler()


def _schedule_pending_timeout(bot, accid, msg_id: int, delay: float):
    _timeouts.schedule(delay, resolve_pending_download, bot, accid, msg_id, timed_out=True)


def resolve_pending_download(bot, accid, msg_id: int, timed_out: bool = False) -> bool:
    """Relays a waiting message once its attachment is there (state Done), it failed, or it timed
    out (text with ATTACHMENT_FAILED_NOTE). Returns True if this call relayed it."""
    import bot as _bot_module
    if not _bot_module.main_loop:
        # The Telegram side is not up yet (right after a start): keep it waiting
        _schedule_pending_timeout(bot, accid, msg_id, 10)
        return False
    try:
        msg = bot.rpc.get_message(accid, msg_id)
    except Exception as e:
        logger.warning(f"DC→TG: waiting msg {msg_id} is gone ({e}); dropping it")
        database.pop_pending_download(msg_id)
        return False
    state = getattr(msg, "download_state", None)
    downloaded = state == "Done" and getattr(msg, "file", None)
    if not (downloaded or timed_out or state in ("Failure", "Undecipherable")):
        return False  # still InProgress / Available: a later MsgsChanged or the timeout decides
    if not database.pop_pending_download(msg_id):
        return False  # relayed already (MsgsChanged and timeout raced)
    tg_chats = database.get_tg_chats(msg.chat_id)
    if not tg_chats:
        return False  # unbridged meanwhile
    relay_dc_message_to_tg(bot, accid, msg, tg_chats, note=None if downloaded else ATTACHMENT_FAILED_NOTE)
    return True


def resume_pending_downloads(bot, accid):
    """At start: messages that were waiting when the bridge stopped get their timeout again
    (or are relayed now, if their attachment arrived or the timeout passed meanwhile)."""
    now = time.time()
    for msg_id, _chat_id, created_at in database.get_pending_downloads():
        left = created_at + PENDING_DOWNLOAD_TIMEOUT - now
        if left <= 0:
            resolve_pending_download(bot, accid, msg_id, timed_out=True)
        elif not resolve_pending_download(bot, accid, msg_id):
            _schedule_pending_timeout(bot, accid, msg_id, left)



def handle_dc_message_changed(bot, accid, event):
    """Detect when a Delta Chat message is edited and edit it on Telegram."""
    import bot as _bot_module
    if not _bot_module.tg_app or not _bot_module.main_loop:
        return

    msg_id = getattr(event, 'msg_id', None)
    chat_id = getattr(event, 'chat_id', None)
    if not msg_id or not chat_id:
        return

    # An edit of this message already waits for its turn and will read the latest text
    if sync_held("edit", msg_id):
        return

    # The attachment of a bridged message we are waiting for (its download state changed)
    if database.is_pending_download(msg_id):
        resolve_pending_download(bot, accid, msg_id)
        return

    # One message load per event at most, none for ids already known to be ordinary messages.
    # The bridge's own outgoing messages report every state change (queued, sent, delivered,
    # read) with MsgsChanged; once one is recognised as ours, its later events cost nothing.
    if msg_id in _own_messages:
        return
    msg = None
    if msg_id not in _not_pre_messages:
        try:
            msg = bot.rpc.get_message(accid, msg_id)
        except Exception:
            msg = None
        if msg is not None:
            if handle_pre_message(bot, accid, msg_id, msg=msg):
                return
            _remember_not_pre(msg_id)
    if msg is not None and (getattr(msg, "from_id", 0) or 0) <= 9:
        _remember_own(msg_id)
        return  # our own message (or a special sender): never relayed back as an edit

    # Look up all TG mappings for this message
    mappings = database.get_tg_mappings_with_hash_by_dc_msg_id(msg_id)
    if not mappings:
        return

    if msg is None:
        try:
            msg = bot.rpc.get_message(accid, msg_id)
        except Exception as e:
            logger.error(f"Failed to load DC message {msg_id} during edit check: {e}")
            return

    # Only process if it has actually been edited
    is_edited = msg.get('is_edited') if isinstance(msg, dict) else getattr(msg, 'is_edited', False)
    if not is_edited:
        return

    # Check if the content changed
    new_hash = _get_content_hash(msg)

    # The Telegram messages that need this edit
    targets = []
    for mapping in mappings:
        tg_msg_id, tg_chat_id, dc_chat_id, created_at, old_hash = mapping

        # 1. Do not sync edits backwards to Telegram for bridged channels / bots (channels are read-only feeds)
        if database.get_channel_by_dc_chat_id(dc_chat_id) or database.get_channel_by_tg_id(tg_chat_id):
            continue

        # 2. For group bridges: verify that the bridge is still active
        active_tg_chats = database.get_tg_chats(dc_chat_id)
        if tg_chat_id not in active_tg_chats:
            continue

        # If content hash is the same, no edit needed
        if old_hash and old_hash == new_hash:
            continue

        targets.append(mapping)

    if not targets:
        return

    # Too early: hold it back (before the new hash is saved, so that it is still sent)
    delay = sync_delay("edit", targets[0][2], msg_id, cost=len(targets))
    if delay:
        _sync_later(delay, "edit", targets[0][2], len(targets), msg_id, handle_dc_message_changed, bot, accid, event)
        return

    # We will build and dispatch edits for each mapped Telegram chat
    for tg_msg_id, tg_chat_id, dc_chat_id, created_at, old_hash in targets:
        # Re-build format of message
        try:
            sender_contact = bot.rpc.get_contact(accid, msg.from_id)
            sender_name = dc_sender_label(msg.override_sender_name or sender_contact.display_name or sender_contact.address,
                                          overridden=bool(msg.override_sender_name))
        except Exception:
            sender_name = "Unknown"

        text = msg.text or ""
        text = DC_FALLBACK_PATTERN.sub('', text).strip()

        # Do not relay command messages
        if text.startswith('/'):
            continue

        safe_name = html.escape(sender_name)
        safe_text = html.escape(text) if text else ""

        # Check if reply quote is needed
        reply_quote = None
        if hasattr(msg, 'quote') and msg.quote:
            quote_text = msg.quote.get('text', '') if isinstance(msg.quote, dict) else getattr(msg.quote, 'text', '')
            quote_text = DC_FALLBACK_PATTERN.sub('', quote_text).strip()
            if quote_text:
                short_quote = _truncate(quote_text, 50)
                reply_quote = f"<i>↩ {html.escape(short_quote)}</i>\n"

        tg_reply_id = None
        if hasattr(msg, 'quote') and msg.quote:
            quote_msg_id = msg.quote.get('message_id') if isinstance(msg.quote, dict) else getattr(msg.quote, 'message_id', None)
            if quote_msg_id:
                tg_reply_id = database.get_tg_msg_id(quote_msg_id, dc_chat_id, tg_chat_id)
        chat_reply_quote = reply_quote if not tg_reply_id else None

        if safe_text:
            if chat_reply_quote:
                formatted_msg = f"{chat_reply_quote}<b>{safe_name}</b>: {safe_text}"
            else:
                formatted_msg = f"<b>{safe_name}</b>: {safe_text}"
        else:
            formatted_msg = f"<b>{safe_name}</b>"
        formatted_msg = _truncate(formatted_msg, _bot_module.TG_MAX_MSG_LEN)

        file_path = getattr(msg, 'file', None) or None
        is_media = (getattr(msg, 'view_type', None) or '') in DC_MEDIA_VIEWTYPES or file_path is not None

        # Update database with new hash first to prevent duplicate edit events
        database.save_message_map(msg_id, dc_chat_id, tg_msg_id, tg_chat_id, content_hash=new_hash)

        # Dispatch async edit call
        asyncio.run_coroutine_threadsafe(
            _bot_module.async_edit_in_tg(tg_chat_id, tg_msg_id, formatted_msg, is_media),
            _bot_module.main_loop
        )


def handle_dc_msg_deleted(bot, accid, event):
    """Sync DC message deletion to Telegram."""
    import bot as _bot_module
    if not _bot_module.tg_app or not _bot_module.main_loop:
        return

    try:
        msg_id = getattr(event, 'msg_id', None)
        if not msg_id:
            return

        # If the bot itself initiated this deletion (e.g. replacing an old edit copy)
        # skip it entirely — no need to sync back to TG, no rate-limit charge.
        if _consume_bot_initiated_delete(msg_id):
            database.delete_message_map_entry_by_dc(msg_id, None)
            return

        # Look up all TG messages mapped to this DC message
        tg_mappings = database.get_tg_mappings_by_dc_msg_id(msg_id)
        if not tg_mappings:
            return

        # Determine deletion retention threshold to ignore auto-cleanup deletions
        delete_after = os.environ.get("DELETE_DEVICE_AFTER", "604800")
        try:
            delete_after_seconds = int(delete_after)
        except ValueError:
            delete_after_seconds = 604800

        current = []
        for mapping in tg_mappings:
            tg_msg_id, tg_chat_id = mapping[0], mapping[1]
            created_at = mapping[3] if len(mapping) > 3 else None

            # If the mapping has a timestamp, check if its age is close to or exceeds
            # the retention period. If so, skip deletion as it was likely triggered by DC core.
            if delete_after_seconds > 0 and created_at is not None:
                age = time.time() - created_at
                # Use a small 60-second buffer to handle processing delay
                if age >= (delete_after_seconds - 60):
                    logger.info(
                        f"DC→TG: Skipping deletion sync for TG msg {tg_msg_id} in {tg_chat_id}. "
                        f"Message age ({int(age)}s) is close to/exceeds retention threshold ({delete_after_seconds}s)."
                    )
                    continue
            current.append(mapping)
        if not current:
            return

        # Clean up the mapping immediately to prevent echo loops
        database.delete_message_map_entry_by_dc(msg_id, None)

        for mapping in current:
            tg_msg_id, tg_chat_id, dc_chat_id = mapping[0], mapping[1], mapping[2]

            # Only what was written in Delta Chat is deleted in Telegram. The bot's copy of a
            # Telegram message disappears from Delta Chat on its own (a timer, the clean-up).
            if not (len(mapping) > 4 and mapping[4]):
                continue

            # 1. Verify if the bridge is still active
            # For channels:
            if database.get_channel_by_dc_chat_id(dc_chat_id):
                 # Do not sync deletions from DC to TG for channels (users are just subscribers)
                 continue
            
            # For group bridges:
            active_tg_chats = database.get_tg_chats(dc_chat_id)
            if tg_chat_id not in active_tg_chats:
                logger.info(f"Skipping DC→TG deletion sync: bridge for DC chat {dc_chat_id} to TG {tg_chat_id} no longer exists.")
                continue

            # Try to get chat title, author and text for better debugging
            chat_title = f"Chat {dc_chat_id}"
            extra_info = ""
            try:
                chat_info = bot.rpc.get_basic_chat_info(accid, dc_chat_id)
                if chat_info and chat_info.get('name'):
                    chat_title = chat_info['name']
            except Exception:
                pass
                
            try:
                # Try to fetch message info (might be gone already)
                msg_obj = bot.rpc.get_message(accid, msg_id)
                if msg_obj:
                    author = getattr(msg_obj, 'from_id', 'Unknown')
                    text = getattr(msg_obj, 'text', '')
                    if text:
                        extra_info = f" | Author: {author} | Text: '{_truncate(text, 50)}'"
                    else:
                        extra_info = f" | Author: {author} (Media/Other)"
            except Exception:
                pass

            if _is_deletion_rate_limited():
                logger.warning(
                    f"DC→TG deletion sync rate limit hit ({DELETE_SYNC_MAX}/{DELETE_SYNC_WINDOW}s). "
                    f"Skipping deletion of TG msg {tg_msg_id} in {tg_chat_id} (DC: '{chat_title}', msg {msg_id}{extra_info})."
                )
                # Notify admin
                admin_tg_id = database.get_config("admin_tg_id")
                if admin_tg_id and _bot_module.tg_app and _bot_module.main_loop and owner_notice_allowed("bulk_delete", tg_chat_id, per_key_seconds=900):
                    asyncio.run_coroutine_threadsafe(
                        _bot_module.tg_app.bot.send_message(
                            chat_id=int(admin_tg_id),
                            text=(
                                f"⚠️ <b>Bulk deletion blocked</b>\n"
                                f"More than {DELETE_SYNC_MAX} messages deleted in {DELETE_SYNC_WINDOW}s.\n"
                                f"<b>Chat:</b> {html.escape(chat_title)}\n"
                                f"<b>Message Info:</b> {html.escape(extra_info.strip(' | ') or 'Not available')}\n"
                                f"DC msg {msg_id} → TG msg {tg_msg_id} in chat {tg_chat_id} was <b>NOT</b> deleted on Telegram."
                            ),
                            parse_mode='HTML'
                        ),
                        _bot_module.main_loop
                    )
                return

            asyncio.run_coroutine_threadsafe(
                _delete_tg_message(tg_chat_id, tg_msg_id, f" (DC: '{chat_title}'{extra_info})"),
                _bot_module.main_loop
            )

    except Exception as e:
        logger.error(f"Error in DC msg deletion handler: {e}")


def handle_dc_reaction(bot, accid, event):
    """Relay Delta Chat reactions to Telegram."""
    import bot as _bot_module
    if not _bot_module.tg_app or not _bot_module.main_loop:
        return
        
    try:
        # Ignore events triggered by the bot itself to prevent echo loops
        contact_id = getattr(event, 'contact_id', None)
        # Only return if both exist and match
        if _bot_module.bot_contact_id and contact_id and str(contact_id) == str(_bot_module.bot_contact_id):
            return

        msg_id = getattr(event, 'msg_id', None)
        if not msg_id or sync_held("reaction", msg_id):
            return   # a sync already waits for its turn and will read the latest reactions

        dc_chat_id = bot.rpc.get_message(accid, msg_id).chat_id
        
        bot.logger.info(f"DC Reaction event for msg {msg_id} in DC chat {dc_chat_id} from contact {contact_id}")
            
        try:
            dc_reactions = bot.rpc.get_message_reactions(accid, msg_id)
        except Exception:
            dc_reactions = None
            
        tg_mappings = database.get_tg_mappings_by_dc_msg_id(msg_id)
        if not tg_mappings:
            return
            
        # get_message_reactions returns:
        # {'reactions': [{'count': N, 'emoji': '👍', 'is_from_self': True}], 'reactions_by_contact': {'1': ['👍']}}
        primary_emoji = None
        if dc_reactions and hasattr(dc_reactions, 'reactions') and dc_reactions.reactions:
            primary_emoji = dc_reactions.reactions[0].emoji
        else:
            bot.logger.info(f"No reactions found for DC msg {msg_id}")
                
        # Verify if bridge is still active (one lookup per pair of chats, however many messages)
        pairs = {}
        targets = []
        for mapping in tg_mappings:
            tg_msg_id, tg_chat_id, dc_chat_id = mapping[0], mapping[1], mapping[2]
            pair = (int(dc_chat_id), int(tg_chat_id))
            if pair not in pairs:
                is_channel = database.get_channel_by_dc_chat_id(pair[0]) or database.get_channel_by_tg_id(pair[1])
                is_group = pair[1] in database.get_tg_chats(pair[0])
                pairs[pair] = (is_channel, is_group)
            is_channel, is_group = pairs[pair]
            
            if not is_channel and not is_group:
                logger.info(f"Skipping DC→TG reaction sync: bridge for DC chat {dc_chat_id} to TG {_get_tg_chat_desc(tg_chat_id)} no longer exists.")
                continue
            targets.append((tg_msg_id, tg_chat_id, dc_chat_id, is_channel))

        # Only what goes to Telegram waits for its turn; channel reactions are just counted
        group_targets = sum(1 for t in targets if not t[3])
        if group_targets:
            delay = sync_delay("reaction", dc_chat_id, msg_id, cost=group_targets)
            if delay:
                _sync_later(delay, "reaction", dc_chat_id, group_targets, msg_id, handle_dc_reaction, bot, accid, event)
                return

        for tg_msg_id, tg_chat_id, dc_chat_id, is_channel in targets:
            try:
                if is_channel:
                    # Channels and bridged bots are one-way broadcast feeds.
                    # Reactions placed by DC subscribers are tracked locally in DB stats and not relayed to TG.
                    if primary_emoji:
                        database.increment_channel_reaction_count(int(tg_chat_id))
                    logger.info(f"Recorded DC reaction '{primary_emoji}' for channel post {tg_msg_id} in {_get_tg_chat_desc(tg_chat_id)}")
                else:
                    # For bidirectional group chats, relay reaction to TG
                    reaction = [ReactionTypeEmoji(primary_emoji)] if primary_emoji else []
                    asyncio.run_coroutine_threadsafe(
                        _bot_module.tg_app.bot.set_message_reaction(chat_id=tg_chat_id, message_id=tg_msg_id, reaction=reaction),
                        _bot_module.main_loop
                    )
                    if primary_emoji:
                        database.increment_bridge_reaction_count(int(dc_chat_id), int(tg_chat_id))
            except Exception as e:
                bot.logger.error(f"Failed to relay DC reaction to TG chat {_get_tg_chat_desc(tg_chat_id)}: {e}")
    except Exception as e:
        bot.logger.error(f"Error handling DC reaction: {e}")


def setup_custom_command_parser(bot, allowed_prefixes):
    original_parse_command = bot._parse_command

    def custom_parse_command(accid: int, event) -> None:
        text = event.msg.text
        if not text:
            original_parse_command(accid, event)
            return

        parts = text.split(maxsplit=1)
        cmd = parts[0]
        
        if "@" in cmd:
            cmd_name, suffix = cmd.split("@", 1)
            suffix_lower = suffix.lower()
            
            if suffix_lower:
                try:
                    self_address = bot.rpc.get_contact(accid, 1).address.lower()
                except Exception:
                    self_address = ""
                
                matched = False
                for p in allowed_prefixes:
                    if suffix_lower.startswith(p.lower()) or p.lower().startswith(suffix_lower):
                        matched = True
                        break
                if not matched and self_address and suffix_lower == self_address:
                    matched = True
                
                if matched:
                    new_text = cmd_name
                    if len(parts) > 1:
                        new_text += " " + parts[1]
                    
                    original_text = event.msg.text
                    event.msg["text"] = new_text
                    try:
                        original_parse_command(accid, event)
                    finally:
                        event.msg["text"] = original_text
                else:
                    event.command = ""
                    event.payload = ""
            else:
                original_parse_command(accid, event)
        else:
            original_parse_command(accid, event)
            
            # /help is not suppressed: plain /help in a group is answered privately (see help_command)
            if event.command == "/stats":
                try:
                    chat = bot.rpc.get_chat(accid, event.msg.chat_id)
                    is_group = getattr(chat, "chat_type", "Single") != "Single"
                except Exception:
                    is_group = False
                
                if is_group:
                    try:
                        contacts = bot.rpc.get_chat_contacts(accid, event.msg.chat_id)
                        bot_count = 0
                        for contact_id in contacts:
                            if contact_id == 1:
                                bot_count += 1
                                continue
                            c = bot.rpc.get_contact(accid, contact_id)
                            if getattr(c, "is_bot", False):
                                bot_count += 1
                                if bot_count > 1:
                                    break
                        if bot_count > 1:
                            event.command = ""
                            event.payload = ""
                    except Exception:
                        pass

    bot._parse_command = custom_parse_command

