"""Delta Chat side helpers shared across command/event handlers: chat
description formatting, bulk channel metadata refresh, contact
fingerprint/admin checks, and userbot channel-membership cleanup.

References to the pervasive bot.py singletons (tg_app, userbot_client)
go through a function-local `import bot as _bot_module` for the same
reasons documented in relay.py's module docstring.
"""
import asyncio
import collections
import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from typing import Optional

import database
import dc_fingerprint
from deltachat2 import MsgData

from caching import files_are_identical, _sync_channel_username
from security import _wait_for_global_dc_rate_limit, PRIORITY_GROUP, allow_command_reply

logger = logging.getLogger("tg_dc_bridge")


@dataclass
class FileMsgData(MsgData):
    """MsgData that can name its attachment.

    deltachat2 0.10 sends what dataclasses.asdict() returns, so an attribute
    MsgData doesn't declare never reaches the core, which does accept filename.
    """

    filename: Optional[str] = None


def _get_tg_chat_desc(tg_chat_id: int) -> str:
    """Return a human-readable description for a Telegram chat/channel ID."""
    try:
        ch = database.get_channel_by_tg_id(tg_chat_id)
        if ch:
            uname = ch.get('tg_channel_username')
            ch_num = ch.get('id')
            if uname:
                return f"@{uname} (Channel #{ch_num})"
            return f"Channel #{ch_num} (ID: {tg_chat_id})"
    except Exception:
        pass
    return str(tg_chat_id)


def _new_avatar_temp_path(created: list) -> str:
    """An empty .jpg in the bot's temp dir (TMPDIR, data/tmp) for a channel avatar download; the
    working directory is read-only since 2.40.0. The path is added to `created` for cleanup."""
    fd, path = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    created.append(path)
    return path


async def async_update_channels_dc(bot, accid, reply_chat_id, target_channel_id=None):
    import bot as _bot_module
    try:
        # Send a starting status message
        target_str = f" channel #{target_channel_id}" if target_channel_id is not None else "s"
        await _wait_for_global_dc_rate_limit()
        status_msg_id = await asyncio.to_thread(_dc_send_msg_with_stats, bot, accid, reply_chat_id, MsgData(text=f"🔄 Updating{target_str} from Telegram..."))
        if not status_msg_id:
            logger.error("Could not send update status message to DC.")
            return

        channels = database.get_all_channels()
        if not channels:
            await asyncio.to_thread(bot.rpc.send_edit_request, accid, status_msg_id, "❌ No bridged channels found.")
            return

        if target_channel_id is not None:
            channels = [ch for ch in channels if ch['id'] == target_channel_id]
            if not channels:
                await asyncio.to_thread(bot.rpc.send_edit_request, accid, status_msg_id, f"❌ Channel #{target_channel_id} not found in database.")
                return

        updated_count = 0
        error_count = 0

        for ch in channels:
            dc_chat_id = ch['dc_chat_id']
            tg_channel_id = ch['tg_channel_id']
            tg_username = ch.get('tg_channel_username')
            
            # By the numeric ID when it is known: the @username only names a row that has none yet
            if tg_channel_id:
                target_tg = tg_channel_id
            elif tg_username:
                target_tg = f"@{tg_username}" if not tg_username.startswith("@") else tg_username
            else:
                target_tg = None

            if not target_tg:
                continue

            try:
                new_title = None
                avatar_path = None
                avatar_tmps = []   # temp files made for this channel, removed at the end, also on an error

                # Try fetching via Telegram Bot API first
                try:
                    chat = await _bot_module.tg_app.bot.get_chat(target_tg)
                    new_title = chat.title
                    username_now = getattr(chat, "username", False)   # False: not told, keep the stored one
                    if tg_channel_id and username_now is not False:
                        try:
                            _sync_channel_username(tg_channel_id, username_now)
                        except Exception as e:
                            logger.warning(f"Could not update the stored @username of {tg_channel_id}: {e}")
                    if chat.photo:
                        avatar_path = _new_avatar_temp_path(avatar_tmps)
                        avatar_file = await chat.photo.get_big_file()
                        await avatar_file.download_to_drive(custom_path=avatar_path)
                    
                    # Fetch and update subscriber count
                    try:
                        member_count = await _bot_module.tg_app.bot.get_chat_member_count(target_tg)
                        database.update_channel_info(ch['id'], participants_count=member_count)
                        logger.info(f"Updated subscriber count for channel {target_tg} to {member_count}")
                    except Exception as mc_err:
                        logger.debug(f"Failed to get member count for {target_tg}: {mc_err}")
                except Exception as tg_err:
                    logger.debug(f"Bot API failed for {target_tg}, trying userbot: {tg_err}")
                    if _bot_module.userbot_client and _bot_module.userbot_client.is_connected():
                        entity = await asyncio.wait_for(_bot_module.userbot_client.get_entity(tg_channel_id), timeout=15.0)
                        new_title = entity.title
                        avatar_path = await asyncio.wait_for(_bot_module.userbot_client.download_profile_photo(tg_channel_id, file=_new_avatar_temp_path(avatar_tmps)), timeout=30.0)
                        
                        # Fetch and update subscriber count via Userbot
                        try:
                            from telethon.tl.functions.channels import GetFullChannelRequest
                            from telethon.tl.functions.messages import GetFullChatRequest
                            from telethon.tl.types import Channel, Chat
                            
                            full = None
                            if isinstance(entity, Channel):
                                full = await asyncio.wait_for(_bot_module.userbot_client(GetFullChannelRequest(entity)), timeout=15.0)
                            elif isinstance(entity, Chat):
                                full = await asyncio.wait_for(_bot_module.userbot_client(GetFullChatRequest(entity.id)), timeout=15.0)
                            
                            if full and hasattr(full, 'full_chat'):
                                member_count = getattr(full.full_chat, 'participants_count', 0)
                                database.update_channel_info(ch['id'], participants_count=member_count)
                                logger.info(f"Userbot updated subscriber count for channel {tg_channel_id} to {member_count}")
                        except Exception as ub_mc_err:
                            logger.debug(f"Userbot failed to get member count for {tg_channel_id}: {ub_mc_err}")
                    else:
                        raise tg_err

                # Get current Delta Chat chat info to check name and avatar path
                current_chat = None
                try:
                    current_chat = await asyncio.to_thread(bot.rpc.get_full_chat_by_id, accid, dc_chat_id)
                except Exception as e:
                    logger.debug(f"Failed to get chat info for DC chat {dc_chat_id}: {e}")

                # Apply updates to Delta Chat only if they changed
                if new_title:
                    old_title = current_chat.get("name") if current_chat else None
                    if new_title != old_title:
                        await asyncio.to_thread(bot.rpc.set_chat_name, accid, dc_chat_id, new_title)
                        logger.info(f"Updated DC chat {dc_chat_id} name: {old_title} -> {new_title}")

                if avatar_path and os.path.exists(avatar_path):
                    old_avatar_path = current_chat.get("profile_image") if current_chat else None
                    if not files_are_identical(avatar_path, old_avatar_path):
                        await asyncio.to_thread(bot.rpc.set_chat_profile_image, accid, dc_chat_id, avatar_path)
                        logger.info(f"Updated DC chat {dc_chat_id} profile image")
                    else:
                        logger.debug(f"DC chat {dc_chat_id} profile image is already up-to-date")
                
                updated_count += 1
            except Exception as ch_err:
                logger.error(f"Failed to update channel {target_tg}: {ch_err}")
                error_count += 1
            finally:
                for tmp in avatar_tmps:
                    try: os.unlink(tmp)
                    except OSError: pass

        summary = f"✅ Channel update complete!\nUpdated: {updated_count}\nErrors: {error_count}"
        await asyncio.to_thread(bot.rpc.send_edit_request, accid, status_msg_id, summary)

    except Exception as e:
        logger.error(f"Failed to run channels update: {e}")


def admin_key_contact_id(bot, accid):
    """The admin's contact WITH their key, for messages to the admin.

    The core keeps an address-only contact and one contact per key for each address, and
    lookup_contact_id_by_addr / create_contact give the address-only one: current cores cannot
    send to it ("e2e encryption unavailable"), so admin notices were lost. The key contact with
    the fingerprint saved by /initadmin is required when configured. Without a fingerprint,
    use the most recently seen key contact, then the old lookup (older cores)."""
    email = (database.get_config("admin_dc_email") or "").strip().lower()
    if not email:
        return None
    admin_fp = (database.get_config("admin_dc_fingerprint") or database.get_admin_fingerprint() or "").strip().replace(" ", "").replace(":", "").upper()
    try:
        candidates = bot.rpc.get_contact_ids(accid, 0, email) or []
    except Exception as e:
        logger.debug(f"Could not list admin contacts: {e}")
        candidates = []
    key_contacts = []
    for cid in candidates:
        try:
            c = bot.rpc.get_contact(accid, cid)
            get_val = c.get if isinstance(c, dict) else (lambda k, d=None, _c=c: getattr(_c, k, d))
            if (get_val("address") or "").strip().lower() != email or not get_val("is_key_contact", True):
                continue
            if admin_fp and admin_fp in (_get_contact_fingerprint(bot, accid, cid, c) or "").split(","):
                return cid
            key_contacts.append((get_val("last_seen", 0) or 0, cid))
        except Exception:
            continue
    if admin_fp:
        logger.warning("Admin key contact not found for the configured fingerprint; skipping notification")
        return None
    if key_contacts:
        return max(key_contacts)[1]
    try:
        return bot.rpc.lookup_contact_id_by_addr(accid, email) or None
    except Exception:
        return None


def _get_contact_fingerprint(bot, accid, contact_id, contact=None):
    """The contact's key fingerprint, or None; see dc_fingerprint. `contact` is unused, kept for callers."""
    return dc_fingerprint.get_contact_fingerprint(bot.rpc, accid, contact_id)


def _parse_chat_info_is_private(chat_info) -> bool:
    if isinstance(chat_info, dict):
        chat_type = chat_info.get("chatType") or chat_info.get("chat_type")
        if isinstance(chat_type, str) and chat_type.lower() == "single":
            return True
        type_val = chat_info.get("type")
        if type_val in (1, "1"):
            return True
    else:
        chat_type = getattr(chat_info, "chat_type", None) or getattr(chat_info, "chatType", None)
        if isinstance(chat_type, str) and chat_type.lower() == "single":
            return True
        type_val = getattr(chat_info, "type", None)
        if type_val in (1, "1"):
            return True
    return False


def _is_private_chat(bot, accid, chat_id) -> bool:
    # 1. Try get_basic_chat_info
    try:
        chat_info = bot.rpc.get_basic_chat_info(accid, chat_id)
        if chat_info:
            return _parse_chat_info_is_private(chat_info)
    except Exception as e:
        logger.debug(f"get_basic_chat_info failed: {e}")

    # 2. Fallback to get_full_chat_by_id
    try:
        chat_info = bot.rpc.get_full_chat_by_id(accid, chat_id)
        if chat_info:
            return _parse_chat_info_is_private(chat_info)
    except Exception as e:
        logger.debug(f"get_full_chat_by_id failed: {e}")

    # 3. Ultimate fallback: get_chat_contacts length check
    try:
        contacts = bot.rpc.get_chat_contacts(accid, chat_id)
        if isinstance(contacts, list) and len(contacts) == 1:
            return True
    except Exception as e:
        logger.error(f"get_chat_contacts failed: {e}")

    return False


def _dc_subadmin_fp(bot, accid, from_id):
    """The sender's sub-admin key fingerprint if they are a Delta Chat sub-admin, else None.

    Sub-admins are matched by key fingerprint only (no email fallback). A match also refreshes the
    address and name stored for the key, so /subadmins shows the latest address they write from."""
    try:
        fps = _get_contact_fingerprint(bot, accid, from_id)
        fp = database.is_dc_subadmin_fp(fps) if fps else None
        if fp:
            try:
                c = bot.rpc.get_contact(accid, from_id)
                get_val = c.get if isinstance(c, dict) else (lambda k, d=None, _c=c: getattr(_c, k, d))
                database.update_dc_subadmin_info(fp, get_val("address") or "", get_val("display_name") or "")
            except Exception as e:
                logger.debug(f"Could not refresh sub-admin info: {e}")
        return fp
    except Exception as e:
        logger.error(f"Error during sub-admin verification: {e}")
        return None


def _bot_has_owner() -> bool:
    """True once the bot has an owner: a Delta Chat key or address, or a Telegram owner id."""
    return bool(database.get_admin_fingerprint() or database.get_admin_email()
                or database.get_config("admin_tg_id"))


def _is_dc_admin(bot, accid, from_id):
    """Checks if a Delta Chat user is the bot administrator."""
    try:
        # 1. Always load contact object first to avoid race conditions
        contact = None
        try:
            contact = bot.rpc.get_contact(accid, from_id)
        except Exception:
            pass
            
        # 2. Fingerprint check (Secure)
        stored_fingerprint = database.get_config("admin_dc_fingerprint") or database.get_admin_fingerprint()
        if stored_fingerprint:
            # Try to get fingerprint through improved extraction
            current_fingerprint = _get_contact_fingerprint(bot, accid, from_id, contact=contact)
                            
            logger.debug(f"Admin check (fp): stored={stored_fingerprint}, current={current_fingerprint}")
            if current_fingerprint:
                # current_fingerprint might be a comma-separated list if multiple keys were found
                if stored_fingerprint.upper() in current_fingerprint.upper().split(','):
                    return True
                
            # If fingerprint is set but didn't match, we REJECT even if email matches (security)
            logger.warning(f"Admin fingerprint missing or mismatched for {from_id}")
            return False

        # 3. No fingerprint configured: nobody is the admin. An address alone is not an identity
        # (before 2.40.0 an owner set by address only was matched by it). The owner of such a
        # deploy binds the key once with /initadmin from that address (see initadmin_command).
        if database.get_config("admin_dc_email"):
            logger.debug("Admin check: the owner is set by address only; a key must be bound with /initadmin")

    except Exception as e:
        logger.error(f"Error during admin verification: {e}")
        
    return False


def _dc_send_msg_with_stats(bot, accid, chat_id, msg_data):
    """Wrapper for bot.rpc.send_msg that tracks stats."""
    try:
        msg_id = bot.rpc.send_msg(accid, chat_id, msg_data)

        logger.info(f"Queued msg_id {msg_id} for sending to chat {chat_id} on account {accid}")
        return msg_id
    except Exception as e:
        logger.error(f"Failed to send DC message to chat {chat_id} on account {accid}: {e}")
        raise e


# --- Command replies -------------------------------------------------------------------------
#
# Handlers run on the single Delta Chat event thread, which must never wait for a send slot (all
# DC -> Telegram relaying stops while it does). A reply is therefore handed to the main event loop
# and the handler returns at once. Non-privileged replies are bounded three ways: a per-sender
# command limit (security.allow_command), a global command-reply budget (security.allow_command_reply)
# and a cap on replies waiting for a slot. The owner and sub-admins skip the global budget and are
# never dropped for it.
DC_REPLY_SLOT_TIMEOUT = 60.0        # a scheduled reply gives up waiting for a send slot after this long
DC_REPLY_MAX_PENDING = 100          # replies waiting for a slot (non-privileged ones are dropped beyond this)
DC_REPLY_PRIVILEGED_MAX_PENDING = 500

_reply_pending = 0
_reply_pending_lock = threading.Lock()
_reply_context = threading.local()   # the command being handled on this thread: (bot, accid, sender id)


class reply_context:
    """Marks the command the current thread is answering, so that replies can tell whether the
    sender is the owner or a sub-admin (looked up only if the global budget is used up)."""

    def __init__(self, bot, accid, from_id):
        self.value = (bot, accid, from_id, None)

    def __enter__(self):
        self.prev = getattr(_reply_context, "value", None)
        _reply_context.value = self.value
        return self

    def __exit__(self, *a):
        _reply_context.value = self.prev


PRIVILEGE_CACHE_TTL = 60.0
_PRIVILEGE_CACHE_MAX = 2000
_privilege_cache: dict = {}          # (accid, contact id) -> (is owner or sub-admin, expires monotonic)
_privilege_lock = threading.Lock()


def cached_privilege(accid, from_id):
    """True/False if the sender's privilege was looked up in the last minute, else None. No RPC."""
    with _privilege_lock:
        hit = _privilege_cache.get((accid, from_id))
    if hit and hit[1] > time.monotonic():
        return hit[0]
    return None


def is_privileged_sender(bot, accid, from_id) -> bool:
    """Owner or Delta Chat sub-admin (matched by key). Costs a few RPCs on a miss; the answer is
    kept for PRIVILEGE_CACHE_TTL seconds so commands and replies of one contact pay for it once."""
    import bot as _bot_module
    known = cached_privilege(accid, from_id)
    if known is not None:
        return known
    try:
        known = bool(_bot_module._is_dc_admin(bot, accid, from_id) or _bot_module._dc_subadmin_fp(bot, accid, from_id))
    except Exception:
        return False
    with _privilege_lock:
        if len(_privilege_cache) >= _PRIVILEGE_CACHE_MAX:
            _privilege_cache.clear()
        _privilege_cache[(accid, from_id)] = (known, time.monotonic() + PRIVILEGE_CACHE_TTL)
    return known


def _current_sender_privileged() -> bool:
    ctx = getattr(_reply_context, "value", None)
    if not ctx:
        return False
    bot, accid, from_id, known = ctx
    if known is None:
        known = is_privileged_sender(bot, accid, from_id)
        _reply_context.value = (bot, accid, from_id, known)
    return known


def _remove_files(cleanup) -> None:
    """Delete the temporary file(s) a reply was carrying."""
    for path in ([cleanup] if isinstance(cleanup, str) else (cleanup or ())):
        try:
            os.unlink(path)
        except OSError:
            pass


async def _dc_send_async(bot, accid, chat_id, msg_data):
    """A reply from async code: wait for a send slot on the loop, send in a thread, return the id."""
    import bot as _bot_module
    await _wait_for_global_dc_rate_limit(PRIORITY_GROUP)
    return await asyncio.to_thread(_bot_module._dc_send_msg_with_stats, bot, accid, chat_id, msg_data)


async def _scheduled_reply(bot, accid, chat_id, msg_data, privileged, cleanup=None):
    """One queued reply: wait for a send slot, send, then delete the file it carried (also when
    the reply is dropped, times out or fails)."""
    global _reply_pending
    import bot as _bot_module
    try:
        try:
            await asyncio.wait_for(_wait_for_global_dc_rate_limit(PRIORITY_GROUP),
                                   timeout=None if privileged else DC_REPLY_SLOT_TIMEOUT)
        except asyncio.TimeoutError:
            logger.warning(f"Command reply to chat {chat_id} dropped: no send slot within {DC_REPLY_SLOT_TIMEOUT:.0f}s")
            return
        await asyncio.to_thread(_bot_module._dc_send_msg_with_stats, bot, accid, chat_id, msg_data)
    except Exception as e:
        logger.warning(f"Command reply to chat {chat_id} failed: {e}")
    finally:
        _remove_files(cleanup)
        with _reply_pending_lock:
            _reply_pending -= 1


# Replies to one chat go out in the order they were made: one worker per chat takes them from a
# queue (touched only on the loop thread). Different chats still proceed independently.
_chat_reply_queues: dict = {}
_chat_reply_tasks: set = set()


async def _chat_reply_worker(chat_id, q):
    global _reply_pending
    try:
        while q:
            await _scheduled_reply(*q.popleft())
    finally:
        # (cancelled at shutdown: the replies still queued are dropped, their files removed)
        while q:
            item = q.popleft()
            _remove_files(item[5])
            with _reply_pending_lock:
                _reply_pending -= 1
        _chat_reply_queues.pop(chat_id, None)


async def _enqueue_reply(bot, accid, chat_id, msg_data, privileged, cleanup):
    item = (bot, accid, chat_id, msg_data, privileged, cleanup)
    q = _chat_reply_queues.get(chat_id)
    if q is not None:
        q.append(item)
        return
    q = _chat_reply_queues[chat_id] = collections.deque([item])
    task = asyncio.get_running_loop().create_task(_chat_reply_worker(chat_id, q))
    _chat_reply_tasks.add(task)
    task.add_done_callback(_chat_reply_tasks.discard)


def _dc_reply_with_stats(bot, accid, chat_id, msg_data, cleanup=None):
    """Answer a command from a Delta Chat handler thread without blocking it.

    With the main loop running the reply is queued there (fire and forget, returns None) and goes
    through the global send limiter like every other send, in order per chat. Without a running
    loop (tests, start-up) or on the loop thread itself it is sent at once and the id returned.

    `cleanup` is a temporary file (or a list of them) that the message carries: the reply may be
    sent long after this function returns, so the file is deleted here only when nothing was
    queued, otherwise after the send (or the drop) inside the queued reply. The caller must not
    delete it."""
    global _reply_pending
    import bot as _bot_module
    queued = False
    try:
        loop = getattr(_bot_module, "main_loop", None)
        try:
            on_loop_thread = asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop_thread = False
        is_running = getattr(loop, "is_running", None)
        if not (callable(is_running) and is_running()) or on_loop_thread:
            return _bot_module._dc_send_msg_with_stats(bot, accid, chat_id, msg_data)

        privileged = _current_sender_privileged()   # cached for a minute; the owner and sub-admins are never dropped
        if not privileged and not allow_command_reply():
            logger.info(f"Command reply to chat {chat_id} dropped: global command-reply budget used up")
            return None
        with _reply_pending_lock:
            limit = DC_REPLY_PRIVILEGED_MAX_PENDING if privileged else DC_REPLY_MAX_PENDING
            if _reply_pending >= limit:
                logger.info(f"Command reply to chat {chat_id} dropped: {_reply_pending} replies already waiting")
                return None
            _reply_pending += 1
        try:
            asyncio.run_coroutine_threadsafe(_enqueue_reply(bot, accid, chat_id, msg_data, privileged, cleanup), loop)
            queued = True
        except RuntimeError:
            with _reply_pending_lock:
                _reply_pending -= 1
            return _bot_module._dc_send_msg_with_stats(bot, accid, chat_id, msg_data)
        return None
    finally:
        if not queued:
            _remove_files(cleanup)


async def _userbot_leave_chat(tg_chat_id: int):
    """Make the Userbot leave a chat or channel if no other bridges exist."""
    import bot as _bot_module
    if not (_bot_module.userbot_client and _bot_module.userbot_client.is_connected()):
        return

    # Wait a bit to ensure DB is updated
    await asyncio.sleep(1)

    if database.count_bridges_for_tg(tg_chat_id) > 0:
        logger.debug(f"Userbot: Keeping membership in {tg_chat_id} (other bridges exist).")
        return

    try:
        from telethon.tl.types import Channel, Chat
        from telethon.tl.functions.channels import LeaveChannelRequest
        entity = await asyncio.wait_for(_bot_module.userbot_client.get_entity(tg_chat_id), timeout=15.0)
        if isinstance(entity, Channel):
             await asyncio.wait_for(_bot_module.userbot_client(LeaveChannelRequest(entity)), timeout=15.0)
             logger.info(f"Userbot: Left Telegram channel/supergroup {tg_chat_id}")
        elif isinstance(entity, Chat):
             # For legacy small groups
             me = await asyncio.wait_for(_bot_module.userbot_client.get_me(), timeout=15.0)
             from telethon.tl.functions.messages import DeleteChatUserRequest
             await asyncio.wait_for(_bot_module.userbot_client(DeleteChatUserRequest(chat_id=entity.id, user_id=me.id)), timeout=15.0)
             logger.info(f"Userbot: Left Telegram group {tg_chat_id}")
    except Exception as e:
        logger.debug(f"Userbot: Could not leave chat {tg_chat_id} (maybe already left): {e}")

