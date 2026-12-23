"""Telethon userbot subsystem: channel entity resolution, per-channel
reconciliation/catchup, membership sync, and the event handlers that
relay Telethon messages/edits/deletions into Delta Chat.

References to the pervasive bot.py singletons (userbot_client,
dc_bot_instance, dc_accid, tg_app) and to update_tg_channel_stats
(stays in bot.py) / _relay_userbot_message (relay.py, patched directly
on bot.py by the test suite) go through a function-local
`import bot as _bot_module`, same pattern as the rest of this refactor.

start_userbot() is the one function that *writes* userbot_client
(it's what creates the Telethon client), so every read AND write of it
there goes through `_bot_module.userbot_client` attribute access
rather than a bare name — attribute assignment on the imported module
avoids the local/global ambiguity a bare `global userbot_client;
userbot_client = ...` would otherwise still have needed, and correctly
shares the value with bot.py instead of creating a separate local.
"""
import asyncio
import html
import logging
import random
import threading
import time
from typing import Optional

import database
import sticker_anim
from deltachat2 import MsgData

try:
    from telethon import TelegramClient, events as tg_events
    from telethon.tl.functions.channels import JoinChannelRequest, LeaveChannelRequest
    from telethon.tl.functions.messages import ImportChatInviteRequest, CheckChatInviteRequest
    from telethon.errors import ChannelPrivateError
except ImportError:
    TelegramClient = None
    tg_events = None
    JoinChannelRequest = None
    LeaveChannelRequest = None
    ImportChatInviteRequest = None
    CheckChatInviteRequest = None
    ChannelPrivateError = None

from caching import (
    _get_cached_last_msg_id,
    _update_cached_last_msg_id,
    _get_cached_dc_channel_chat_id,
    _invalidate_dc_channel_cache,
    _get_content_hash,
)
from formatting import parse_tg_target
from security import _is_deletion_rate_limited, DELETE_SYNC_MAX, DELETE_SYNC_WINDOW, _mark_processed, _is_edit_debounced
from logging_setup import _handle_channel_access_revoked, _send_admin_dc_message_bg

logger = logging.getLogger("tg_dc_bridge")


_userbot_tasks: set[asyncio.Task] = set()


_channel_queues: dict[int, asyncio.Queue] = {}


_channel_workers: dict[int, asyncio.Task] = {}
_channel_crowded: dict[int, asyncio.Event] = {}   # set while more events of a chat wait in its queue


# Per-channel bookkeeping of events sitting in _channel_queues, keyed by the
# normalized "-100…" id (live events and the DB can spell the same channel
# differently). Reconciliation uses it to skip posts that are already queued
# but not yet relayed: during a rate-limit backlog the watermark lags behind,
# and without this every /catchup or reconcile pass queued the same posts again.
_channel_pending: dict[int, int] = {}


_channel_queued_max: dict[int, int] = {}


# A single stuck relay (e.g. a DC RPC call that never returns) must not block
# its channel's queue forever.
EVENT_PROCESS_TIMEOUT = 900  # seconds


# Live-update stall detection: Telethon's update loop can die or hang while the
# connection itself stays healthy (GetState still answers), so the userbot
# watchdog never notices and posts only arrive via reconciliation/catchup.
STALE_MISS_AGE = 300            # a post this old that never arrived live is "stale"
STALL_MIN_CHANNELS = 3          # stale posts in this many channels in one pass...
STALL_NO_LIVE_SECONDS = 900     # ...and no live event for this long => stalled
STALL_RESTART_COOLDOWN = 1800   # don't restart the userbot more often than this


_last_live_event_ts: float = time.time()


_last_stall_restart_ts: float = 0.0


# The periodic reconciliation loop is supervised: it updates this heartbeat on
# every channel, and ensure_reconcile_loop() restarts it when the task died or
# the heartbeat went stale (a bare create_task() could vanish silently).
RECONCILE_CHANNEL_TIMEOUT = 120   # seconds per channel
RECONCILE_STALE_AFTER = 1200      # restart the loop if no heartbeat for this long


_reconcile_task: Optional[asyncio.Task] = None


_reconcile_heartbeat: float = time.time()


def _chan_key(tg_channel_id) -> int:
    try:
        return database._normalize_tg_id_variants(tg_channel_id)[0]
    except Exception:
        return tg_channel_id


def get_pending_event_count() -> int:
    """Total number of userbot events queued or being relayed right now."""
    return sum(_channel_pending.values())


def _queued_floor(tg_channel_id) -> int:
    """Highest post id already queued for this channel, while anything is still pending.

    Once the queue has drained the floor no longer applies, so a post whose relay
    failed is fetched again by the next reconciliation instead of being lost.
    """
    key = _chan_key(tg_channel_id)
    if _channel_pending.get(key, 0) > 0:
        return _channel_queued_max.get(key, 0)
    return 0


_is_starting_userbot = False


_is_syncing_userbot = False


# --- Dialog index: one GetDialogs pass instead of two calls per channel -------------------------
#
# Reconciliation used to resolve every channel (GetChannels) and then fetch its newest message
# (GetHistory): 2 MTProto calls per channel per pass, 400 per pass at 200 channels. The dialog list
# carries both the entity and the id of the newest message, 100 dialogs per request, so one pass
# costs ceil(dialogs / 100) calls plus one history fetch for each channel that really has new posts.

DIALOG_INDEX_MAX_DIALOGS = 2000   # upper bound of dialogs read per pass (20 requests)
DIALOG_INDEX_TIMEOUT = 90.0


class DialogIndex:
    """Joined channels of the userbot account: marked id / username -> (entity, newest message id)."""

    def __init__(self):
        self.by_id: dict = {}
        self.by_username: dict = {}

    def lookup(self, chan: dict):
        tg_id = chan.get('tg_channel_id')
        hit = None
        if tg_id:
            hit = self.by_id.get(tg_id)
            if hit is None:
                try:
                    for variant in database._normalize_tg_id_variants(tg_id):
                        if variant > 0 and variant != tg_id:
                            continue   # a positive ID is a user or a bot, not this channel
                        hit = self.by_id.get(variant)
                        if hit is not None:
                            break
                except Exception:
                    pass
        if hit is None and not tg_id and chan.get('tg_channel_username'):
            key = self.by_username.get(chan['tg_channel_username'].lstrip('@').lower())
            hit = self.by_id.get(key) if key is not None else None
        return hit


async def _load_dialog_index() -> Optional[DialogIndex]:
    """Read the userbot's dialogs once. None if that fails (callers then fall back per channel)."""
    import bot as _bot_module
    client = _bot_module.userbot_client
    if not (client and client.is_connected()):
        return None
    try:
        dialogs = await asyncio.wait_for(client.get_dialogs(limit=DIALOG_INDEX_MAX_DIALOGS), timeout=DIALOG_INDEX_TIMEOUT)
    except Exception as e:
        logger.warning(f"Reconciliation: could not read the dialog list: {_short_error(e)}")
        return None
    pages = max(1, -(-len(dialogs or []) // 100))
    logger.info(f"Reconciliation: read {len(dialogs or [])} dialogs of the userbot account in about {pages} GetDialogs request(s)")
    index = DialogIndex()
    for d in dialogs or []:
        entity = getattr(d, 'entity', None)
        if entity is None or type(entity).__name__ not in ('Channel', 'Chat', 'User'):
            continue
        top = 0
        try:
            top = int(getattr(getattr(d, 'dialog', None), 'top_message', 0) or getattr(getattr(d, 'message', None), 'id', 0) or 0)
        except Exception:
            top = 0
        marked = getattr(d, 'id', None)
        if marked is None:
            continue
        index.by_id[marked] = (entity, top)
        uname = getattr(entity, 'username', None)
        if uname:
            index.by_username[uname.lower()] = marked
    return index


# Per-channel backoff after a failed resolve/fetch: 3 min, 6 min, ... up to 1 h, so a dead channel
# no longer costs the same lookups (GetChannels + ResolveUsername + CheckChatInvite) on every pass.
RECONCILE_BACKOFF_BASE = 180
RECONCILE_BACKOFF_MAX = 3600
_reconcile_backoff: dict = {}   # channel key -> (consecutive failures, retry not before time.time())


def _backoff_active(key, now=None) -> bool:
    entry = _reconcile_backoff.get(key)
    return bool(entry) and (now or time.time()) < entry[1]


def _backoff_note(key, failed: bool, now=None) -> None:
    if not failed:
        _reconcile_backoff.pop(key, None)
        return
    fails = (_reconcile_backoff.get(key) or (0, 0))[0] + 1
    delay = min(RECONCILE_BACKOFF_BASE * (2 ** (fails - 1)), RECONCILE_BACKOFF_MAX)
    _reconcile_backoff[key] = (fails, (now or time.time()) + delay)


# Subscriber counts (GetFullChannel) are refreshed in a rolling way: every channel once an hour,
# a few per reconciliation pass, instead of all of them back to back.
STATS_REFRESH_INTERVAL = 3600
STATS_REFRESH_PASSES_PER_INTERVAL = 20   # a 3-minute pass: 20 passes per hour
_stats_refreshed_at: dict = {}           # channel db id -> time.time() of the last refresh


async def _refresh_due_channel_stats(channels: list, index: Optional[DialogIndex], now=None) -> int:
    """Refresh the stats of the channels that are due, at most ceil(N / 20) per call. Returns how many."""
    import bot as _bot_module
    if index is None:
        return 0
    now = now or time.time()
    due = [c for c in channels if c.get('id') and now - _stats_refreshed_at.get(c['id'], 0) >= STATS_REFRESH_INTERVAL and index.lookup(c)]
    due.sort(key=lambda c: _stats_refreshed_at.get(c['id'], 0))
    limit = max(3, -(-len(channels) // STATS_REFRESH_PASSES_PER_INTERVAL))
    done = 0
    for chan in due[:limit]:
        _stats_refreshed_at[chan['id']] = now
        entity, _top = index.lookup(chan)
        try:
            await _bot_module.update_tg_channel_stats(chan['id'], entity)
        except Exception as e:
            logger.debug(f"Stats refresh failed for channel {chan.get('id')}: {_short_error(e)}")
        done += 1
        await asyncio.sleep(2.0)
    return done


def _is_same_peer(entity, tg_id: int) -> bool:
    """Whether a resolved entity is the chat stored as tg_id (a channel row may hold the ID without -100)."""
    try:
        from telethon.utils import get_peer_id
        marked = get_peer_id(entity)
    except Exception:
        return False
    return marked == tg_id or (marked < 0 and tg_id in database._normalize_tg_id_variants(marked))


async def _resolve_userbot_entity(tg_id: int | None = None, username: str | None = None, invite_link: str | None = None):
    """Robustly resolve a Telethon entity with fallbacks: numeric ID -> @username -> invite link."""
    import bot as _bot_module
    if not (_bot_module.userbot_client and _bot_module.userbot_client.is_connected()):
        return None
    
    entity = None
    # 1. Try numeric ID first (uses session cache)
    if tg_id:
        try:
            entity = await asyncio.wait_for(_bot_module.userbot_client.get_entity(tg_id), timeout=15.0)
        except Exception:
            pass
    
    # 2. Fallback to @username
    if not entity and username:
        try:
            target = f"@{username.lstrip('@')}"
            entity = await asyncio.wait_for(_bot_module.userbot_client.get_entity(target), timeout=15.0)
            await asyncio.sleep(1.0)
        except Exception:
            pass
        if entity and tg_id and not _is_same_peer(entity, tg_id):
            logger.warning(f"{target} is now a different chat than the bridged one (ID {tg_id}); not using it")
            entity = None

    # 3. Fallback to invite link
    if not entity and invite_link and ("t.me/" in invite_link or "telegram.me/" in invite_link):
        try:
            entity = await asyncio.wait_for(_bot_module.userbot_client.get_entity(invite_link), timeout=15.0)
            await asyncio.sleep(1.0)
        except Exception:
            pass
        if entity and tg_id and not _is_same_peer(entity, tg_id):
            entity = None

    return entity


class ReconcileResult:
    """Outcome of reconciling one channel."""
    __slots__ = ("queued", "missed", "capped", "error", "stale")

    def __init__(self, queued=0, missed=0, capped=False, error=None, stale=0):
        self.queued = queued    # posts put into the channel queue
        self.missed = missed    # id gap between watermark and the newest post (deleted ids count too)
        self.capped = capped    # gap was larger than one fetch; the rest comes next pass
        self.error = error      # short reason when the history fetch failed
        self.stale = stale      # queued posts older than STALE_MISS_AGE (never seen live)


RECONCILE_FETCH_LIMIT = 100

_ACCESS_REVOKED_MARKERS = ("UserBannedInChannelError", "ChannelPrivateError", "ChatAdminRequiredError", "USER_BANNED_IN_CHANNEL", "CHANNEL_PRIVATE", "Account is now banned")


def _short_error(e: Exception) -> str:
    text = str(e).strip()
    return f"{type(e).__name__}: {text[:80]}" if text else type(e).__name__


async def reconcile_channel(chan: dict, force: bool = False) -> tuple[int, int]:
    """
    Check a single bridged channel for missed posts, auto-join if needed, and queue catchup.
    Returns (messages_queued, total_missed).
    """
    res = await reconcile_channel_detailed(chan, force=force)
    return res.queued, res.missed


async def reconcile_channel_detailed(chan: dict, force: bool = False, hint=None) -> ReconcileResult:
    """reconcile_channel() with the full outcome (cap, fetch error, stale count).

    hint is (entity, newest message id) from the dialog index: the channel is then known to be
    joined and neither the entity lookup nor the "newest post" fetch is needed."""
    import bot as _bot_module
    if not (_bot_module.userbot_client and _bot_module.userbot_client.is_connected()):
        return ReconcileResult()

    tg_id = chan.get('tg_channel_id')
    username = chan.get('tg_channel_username')
    invite_link = chan.get('invite_link')
    dc_chat_id = chan.get('dc_chat_id')
    chan_db_id = chan.get('id')

    if not dc_chat_id:
        return ReconcileResult()

    hinted_latest = None
    if hint is not None:
        entity, hinted_latest = hint
    else:
        entity = await _resolve_userbot_entity(tg_id, username, invite_link)
    if not entity:
        desc = f"@{username}" if username else str(tg_id)
        logger.warning(f"Reconciliation: Could not resolve entity for channel {desc} (ID: {tg_id})")
        return ReconcileResult(error="could not resolve channel")

    # Auto-join if userbot is not a member (so that MTProto live updates start arriving)
    is_user_or_bot = getattr(entity, 'bot', False) or (type(entity).__name__ in ('User', 'InputPeerUser', 'PeerUser'))
    if hint is None and not is_user_or_bot and getattr(entity, 'left', True):
        try:
            if JoinChannelRequest:
                logger.info(f"Reconciliation: Userbot auto-joining channel {username or tg_id}...")
                await asyncio.wait_for(_bot_module.userbot_client(JoinChannelRequest(entity)), timeout=15.0)
                # Stats are refreshed here only after a join; the hourly
                # sync_userbot_channels() keeps them current otherwise. Doing a
                # GetFullChannel for every channel on every 3-minute pass caused
                # flood waits.
                if chan_db_id:
                    await _bot_module.update_tg_channel_stats(chan_db_id, entity)
        except Exception as join_e:
            err_str = str(join_e)
            if any(k in err_str for k in _ACCESS_REVOKED_MARKERS):
                asyncio.create_task(_handle_channel_access_revoked(tg_id or username, reason=err_str))
            logger.warning(f"Reconciliation: Userbot failed to join channel {username or tg_id}: {join_e}")

    # Update numeric ID in DB if it was missing or resolved differently
    if not tg_id:
        try:
            from telethon.utils import get_peer_id
            resolved_tg_id = get_peer_id(entity)
            if resolved_tg_id and username:
                database.update_channel_tg_id(username, resolved_tg_id)
                tg_id = resolved_tg_id
        except Exception:
            pass

    if not tg_id:
        return ReconcileResult()

    last_id = _get_cached_last_msg_id(tg_id)

    if hinted_latest is not None:
        latest_id = hinted_latest   # the dialog list already told us the newest message id
        if latest_id <= 0:
            return ReconcileResult()
    else:
        # Fetch latest post
        try:
            history = await asyncio.wait_for(_bot_module.userbot_client.get_messages(entity, limit=1), timeout=15.0)
        except Exception as e:
            err_str = str(e)
            if any(k in err_str for k in _ACCESS_REVOKED_MARKERS):
                asyncio.create_task(_handle_channel_access_revoked(tg_id or username, reason=err_str))
            logger.warning(f"Reconciliation: Failed to get latest message for channel {username or tg_id}: {_short_error(e)}")
            return ReconcileResult(error=_short_error(e))

        if not history:
            return ReconcileResult()

        latest_msg = history[0]
        latest_id = latest_msg.id

    if last_id <= 0:
        # Initialize last_id to the latest post if not initialized yet
        logger.info(f"Reconciliation: Initializing channel {tg_id} (@{username}) last_msg_id to {latest_id}")
        _update_cached_last_msg_id(tg_id, latest_id)
        return ReconcileResult()

    # Posts already waiting in the channel queue are not "missed".
    floor_id = max(last_id, _queued_floor(tg_id))
    recover = _recovery_floor(tg_id)
    drop_gen = _drop_generation.get(_chan_key(tg_id), 0)
    if recover is not None:
        floor_id = min(floor_id, recover)   # posts dropped from a full queue: start below the gap
    if latest_id <= floor_id:
        return ReconcileResult()

    missed_count = latest_id - floor_id
    fetch_limit = min(missed_count, RECONCILE_FETCH_LIMIT)
    logger.info(f"Reconciliation: Channel {tg_id} (@{username}) missed {missed_count} messages (last={last_id}, queued_up_to={floor_id}, latest={latest_id}). Fetching {fetch_limit} oldest-first.")

    # Fetch in ascending chronological order with reverse=True
    try:
        missed_msgs = await asyncio.wait_for(
            _bot_module.userbot_client.get_messages(entity, min_id=floor_id, limit=fetch_limit, reverse=True),
            timeout=45.0
        )
    except Exception as e:
        logger.warning(f"Reconciliation: Failed to fetch missed messages for {username or tg_id}: {_short_error(e)}")
        return ReconcileResult(missed=missed_count, error=_short_error(e))

    queued = 0
    stale = 0
    now = time.time()
    if missed_msgs:
        for msg in sorted(missed_msgs, key=lambda m: m.id):
            if dc_chat_id and database.get_dc_msg_id(msg.id, tg_id, dc_chat_id):
                logger.info(f"Reconciliation: Message {msg.id} in channel {tg_id} already exists in message_map, advancing watermark.")
                _update_cached_last_msg_id(tg_id, msg.id)
                continue
            msg_date = getattr(msg, 'date', None)
            try:
                if msg_date is not None and now - msg_date.timestamp() > STALE_MISS_AGE:
                    stale += 1
            except Exception:
                pass
            class MockEvent:
                def __init__(self, message, cid):
                    self.message = message
                    self.chat_id = cid
            if (await _bot_module._queue_userbot_event(tg_id, 'new', MockEvent(msg, tg_id))) is not False:   # False = dropped, queue full
                queued += 1

    if recover is not None:
        key = _chan_key(tg_id)
        if _drop_generation.get(key, 0) == drop_gen:   # no new post was dropped while we fetched
            if missed_count > fetch_limit and missed_msgs:
                _dropped_from[key] = max(m.id for m in missed_msgs)   # the gap is longer than one fetch: go on next pass
            else:
                _dropped_from.pop(key, None)
    return ReconcileResult(queued=queued, missed=missed_count, capped=missed_count > fetch_limit, stale=stale)


async def run_channel_catchup(target: str | None = None, is_html: bool = False) -> str:
    """Run reconciliation for a single channel or all channels on demand."""
    import bot as _bot_module
    if not (_bot_module.userbot_client and _bot_module.userbot_client.is_connected()):
        return "❌ Userbot is not connected." if not is_html else "❌ <b>Userbot is not connected.</b>"

    channels = database.get_all_channels()
    if not channels:
        return "No channels configured." if not is_html else "<i>No channels configured.</i>"

    if target:
        parsed = parse_tg_target(target)
        if parsed is None:
            return (f"❌ Could not read '{target}' as a channel (use @name, a t.me link, an ID or the channel number)." if not is_html
                    else f"❌ Could not read '<code>{html.escape(target)}</code>' as a channel (use @name, a t.me link, an ID or the channel number).")
        if parsed.kind == "invite":
            return "❌ Invite links cannot name a bridged channel."
        clean_target = str(parsed.value).lower()
        matched = []
        for ch in channels:
            ch_uname = (ch.get('tg_channel_username') or '').lower()
            ch_id = str(ch.get('tg_channel_id') or '')
            ch_db_id = str(ch.get('id') or '')
            if clean_target in (ch_uname, ch_id, ch_id.replace('-100', ''), ch_db_id):
                matched.append(ch)
        if not matched:
            return f"❌ Channel '{target}' not found." if not is_html else f"❌ Channel '<code>{html.escape(target)}</code>' not found."
        target_channels = matched
    else:
        target_channels = channels

    results = []
    total_queued = 0
    caught_up_channels = 0
    failed_channels = 0

    for chan in target_channels:
        tg_id = chan.get('tg_channel_id')
        username = chan.get('tg_channel_username')
        display_name = f"@{username}" if username else f"ID {tg_id}"
        if is_html:
            display_name = html.escape(display_name)

        try:
            res = await asyncio.wait_for(reconcile_channel_detailed(chan, force=True), timeout=RECONCILE_CHANNEL_TIMEOUT)
        except Exception as e:
            res = ReconcileResult(error=_short_error(e))

        if res.queued > 0:
            caught_up_channels += 1
            total_queued += res.queued
            line = f"• {display_name}: {res.queued} queued"
            if res.capped:
                # The id gap also counts deleted posts, so it is only an upper bound.
                line += f" (up to {res.missed - res.queued} more next pass)"
            results.append(line)
        elif res.error:
            failed_channels += 1
            err = html.escape(res.error) if is_html else res.error
            results.append(f"• {display_name}: ⚠️ {err} (retried automatically)")
        # A gap with nothing queued means the posts were deleted, filtered or
        # already relayed; nothing to report.

        await asyncio.sleep(0.5)

    pending = get_pending_event_count()
    summary_header = f"📡 **Catchup Finished** ({len(target_channels)} channels checked)\n" if not is_html else f"📡 <b>Catchup Finished</b> ({len(target_channels)} channels checked)\n"
    if caught_up_channels == 0 and failed_channels == 0:
        summary_body = "✅ All checked channels are already up to date." if not is_html else "✅ <i>All checked channels are already up to date.</i>"
    else:
        summary_body = f"📥 {total_queued} missed posts queued in {caught_up_channels} channel(s)."
        if failed_channels:
            summary_body += f" {failed_channels} channel(s) failed."
        if pending:
            # Sending is capped by the global DC rate limit, so give an ETA.
            from security import GLOBAL_DC_RATE_LIMIT, GLOBAL_DC_RATE_WINDOW
            eta_min = max(1, round(pending * GLOBAL_DC_RATE_WINDOW / GLOBAL_DC_RATE_LIMIT / 60))
            summary_body += f"\n⏳ {pending} posts waiting to be sent, ~{eta_min} min."
        summary_body += "\n\n" + "\n".join(results)

    return summary_header + summary_body


async def reconcile_channels_loop():
    """Periodically check all bridged channels for any missed messages."""
    import bot as _bot_module
    global _reconcile_heartbeat
    _reconcile_heartbeat = time.time()
    await asyncio.sleep(60)  # Wait 60 seconds on startup
    while True:
        try:
            if _bot_module.userbot_client and _bot_module.userbot_client.is_connected():
                channels = database.get_all_channels()
                stale_channels = []
                index = await _load_dialog_index()
                for chan in channels:
                    _reconcile_heartbeat = time.time()
                    if not (_bot_module.userbot_client and _bot_module.userbot_client.is_connected()):
                        logger.info("Userbot disconnected during channel reconciliation. Aborting pass.")
                        break

                    tg_id = chan.get('tg_channel_id')
                    username = chan.get('tg_channel_username')
                    hint = index.lookup(chan) if index is not None else None
                    key = _chan_key(tg_id) if tg_id else (username or chan.get('id'))
                    if hint is None and _backoff_active(key):
                        continue   # failed recently: not retried on every pass
                    try:
                        # Bounded, so one hanging Telegram request can't freeze the whole loop.
                        res = await asyncio.wait_for(reconcile_channel_detailed(chan, hint=hint), timeout=RECONCILE_CHANNEL_TIMEOUT)
                        _backoff_note(key, failed=bool(res.error))
                        if res.stale:
                            stale_channels.append(f"@{username}" if username else str(tg_id))
                    except Exception as e:
                        err_str = str(e)
                        if "NoneType" in err_str or "disconnected" in err_str.lower() or "not connected" in err_str.lower():
                            logger.info(f"Userbot disconnected during channel reconciliation pass for channel {tg_id}: {e}. Aborting pass.")
                            break
                        _backoff_note(key, failed=True)
                        logger.warning(f"Reconciliation failed for channel {tg_id} (@{username}): {_short_error(e)}")
                        res = None

                    # Small delay between channels that cost Telegram requests (a channel
                    # answered from the dialog list costs none)
                    if hint is None or res is None or res.error or res.missed:
                        await asyncio.sleep(2.0)

                await _refresh_due_channel_stats(channels, index)
                await _check_live_updates_stall(stale_channels)

            # Sleep 3 minutes before checking again
            _reconcile_heartbeat = time.time()
            await asyncio.sleep(180)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Reconciliation loop error: {e}")
            await asyncio.sleep(60)


async def _check_live_updates_stall(stale_channels: list[str]):
    """Restart the userbot when reconciliation keeps finding posts that never arrived live.

    Old posts missing in several channels while no live event came in at all
    means Telethon's update loop is dead even though the connection is fine.
    """
    import bot as _bot_module
    global _last_stall_restart_ts
    now = time.time()
    silent_for = now - _last_live_event_ts
    if len(stale_channels) < STALL_MIN_CHANNELS or silent_for < STALL_NO_LIVE_SECONDS:
        return
    if now - _last_stall_restart_ts < STALL_RESTART_COOLDOWN:
        return
    _last_stall_restart_ts = now
    sample = ", ".join(stale_channels[:5])
    logger.warning(
        f"Userbot live updates look stalled: no live event for {int(silent_for)}s, "
        f"old missed posts in {len(stale_channels)} channels ({sample}). Restarting userbot."
    )
    admin_tg_id = database.get_config("admin_tg_id")
    if admin_tg_id and _bot_module.tg_app:
        try:
            await _bot_module.tg_app.bot.send_message(
                chat_id=int(admin_tg_id),
                text=(f"🔄 <b>Userbot live updates stalled</b>\n"
                      f"No live posts for {int(silent_for // 60)} min, but missed posts were found in "
                      f"{len(stale_channels)} channels ({html.escape(sample)}).\n"
                      f"Restarting the userbot; missed posts are re-fetched automatically."),
                parse_mode='HTML'
            )
        except Exception as e:
            logger.warning(f"Failed to notify admin about userbot stall: {e}")
    # Restarting drops queued events; their watermark was never advanced, so the
    # next reconciliation pass fetches them again.
    await _bot_module.start_userbot()


def ensure_reconcile_loop():
    """Start the reconciliation loop, or restart it if it died or stopped making progress."""
    global _reconcile_task, _reconcile_heartbeat
    task = _reconcile_task
    if task is not None and not task.done():
        stalled_for = time.time() - _reconcile_heartbeat
        if stalled_for < RECONCILE_STALE_AFTER:
            return
        logger.warning(f"Reconciliation loop made no progress for {int(stalled_for)}s. Restarting it.")
        task.cancel()
    elif task is not None:
        exc = None if task.cancelled() else task.exception()
        logger.warning(f"Reconciliation loop task ended unexpectedly ({exc!r}). Restarting it.")
    _reconcile_heartbeat = time.time()
    # Keeping the reference also stops the task from being garbage-collected.
    _reconcile_task = asyncio.create_task(reconcile_channels_loop())


async def sync_userbot_channels(force=False):
    """
    Ensures the userbot is a member of all bridged channels.
    Runs when a new account is detected or manually triggered.
    """
    import bot as _bot_module
    global _is_syncing_userbot
    if not (_bot_module.userbot_client and _bot_module.userbot_client.is_connected()):
        return
    
    if _is_syncing_userbot and not force:
        logger.info("Userbot sync is already in progress.")
        return

    _is_syncing_userbot = True
    try:
        me = await asyncio.wait_for(_bot_module.userbot_client.get_me(), timeout=15.0)
        if not me:
            return

        logger.info(f"Starting Userbot sync for account {me.id} (@{getattr(me, 'username', 'N/A')})...")
        channels = database.get_all_channels()
        index = await _load_dialog_index()
        
        joined_count = 0
        failed_reports = []
        
        for chan in channels:
            tg_id = chan.get('tg_channel_id')
            username = chan.get('tg_channel_username')
            invite_link = chan.get('invite_link')
            target = f"@{username}" if username else str(tg_id)

            try:
                hit = index.lookup(chan) if index is not None else None
                if hit is not None:
                    # Already a member (it is in the dialog list): nothing to resolve. The
                    # subscriber count is refreshed on a schedule by the reconciliation loop; a
                    # manual sync refreshes it now, one channel every 2 s.
                    chan_id = chan.get('id')
                    if force and chan_id:
                        _stats_refreshed_at[chan_id] = time.time()
                        await _bot_module.update_tg_channel_stats(chan_id, hit[0])
                        await asyncio.sleep(2.0)
                    continue
                entity = await _resolve_userbot_entity(tg_id, username, invite_link)
                if not entity:
                    raise Exception(f"Could not resolve {target} (and no working invite link).")

                is_user_or_bot = getattr(entity, 'bot', False) or (type(entity).__name__ in ('User', 'InputPeerUser', 'PeerUser'))
                if not is_user_or_bot and getattr(entity, 'left', True):
                    logger.info(f"Userbot: Joining channel {target}...")
                    if JoinChannelRequest:
                        await asyncio.wait_for(_bot_module.userbot_client(JoinChannelRequest(entity)), timeout=15.0)
                        joined_count += 1
                        # Update stats after joining
                        chan_id = chan.get('id')
                        if chan_id:
                            _stats_refreshed_at[chan_id] = time.time()
                            await _bot_module.update_tg_channel_stats(chan_id, entity)
                        # Human-like delay
                        delay = random.uniform(5, 20)
                        await asyncio.sleep(delay)
                else:
                    # A member the dialog list did not show (or no dialog list): update stats, spaced
                    chan_id = chan.get('id')
                    if chan_id:
                        _stats_refreshed_at[chan_id] = time.time()
                        await _bot_module.update_tg_channel_stats(chan_id, entity)
                        await asyncio.sleep(2.0)
            except Exception as e:
                logger.warning(f"Userbot: Could not sync/join channel {target}: {e}")
                chan_id = chan.get('id', '?')
                tg_id = chan.get('tg_channel_id', '?')
                username = chan.get('tg_channel_username')
                # Try to get title from DB if we know it
                title = "Unknown Channel"
                try:
                    # We might have stored the title in our DB previously
                    # But if not, we just use the ID
                    title = f"Channel #{chan_id}"
                except Exception:
                    pass
                
                # Make ID clickable/searchable
                clean_id = str(tg_id).replace("-100", "")
                report = f"• <b>{html.escape(title)}</b> (ID: <code>{tg_id}</code>)"
                if username:
                    report += f" (@{html.escape(username)})"
                else:
                    report += f" — <a href='https://t.me/c/{clean_id}/1'>Search Link</a>"
                failed_reports.append(report)
        
        # Save last successful sync user ID
        database.set_config("userbot_last_user_id", str(me.id))
        logger.info(f"Userbot sync completed. Joined {joined_count} channels.")
        
        # Notify owner if there are failed channels (skip repeating warnings on periodic syncs)
        if failed_reports and (force or joined_count > 0):
            admin_tg_id = database.get_config("admin_tg_id")
            if admin_tg_id and _bot_module.tg_app:
                try:
                    report_text = (
                        f"⚠️ <b>Userbot Sync Summary</b>\n\n"
                        f"Completed. Joined {joined_count} channels.\n"
                        f"The following {len(failed_reports)} channels require <b>manual join</b> on your new technical account:\n\n"
                        + "\n".join(failed_reports) +
                        f"\n\n<i>Note: Click the ID links to find the group if you are already a member, or search for these IDs in your Telegram history.</i>"
                    )
                    # Chunk it if too long
                    if len(report_text) > 4000:
                        report_text = report_text[:3900] + "...\n(List too long)"
                    
                    await _bot_module.tg_app.bot.send_message(chat_id=int(admin_tg_id), text=report_text, parse_mode='HTML')
                except Exception as notify_e:
                    logger.error(f"Failed to send sync report to owner: {notify_e}")
        
    finally:
        _is_syncing_userbot = False


async def _process_userbot_deletion_internal(event):
    """Handle Telethon MessageDeleted events and sync deletions to Delta Chat."""
    import bot as _bot_module

    if not _bot_module.dc_bot_instance or not _bot_module.dc_accid:
        return

    # event.deleted_ids: list of deleted TG message IDs
    # event.chat_id: the chat where messages were deleted (may be None for private chats)
    chat_id = getattr(event, 'chat_id', None)
    deleted_ids = getattr(event, 'deleted_ids', []) or []

    if not deleted_ids or not chat_id:
        return

    for tg_msg_id in deleted_ids:
        # Look up all DC messages that mirror this TG message
        dc_pairs = database.get_dc_msgs_by_tg_msg_id(tg_msg_id, chat_id)
        if not dc_pairs:
            continue

        for dc_msg_id, dc_chat_id in dc_pairs:
            # Clean up the mapping immediately to prevent echo loops
            database.delete_message_map_entry_by_tg(tg_msg_id, chat_id)

            if _is_deletion_rate_limited():
                logger.warning(
                    f"TG→DC deletion sync rate limit hit ({DELETE_SYNC_MAX}/{DELETE_SYNC_WINDOW}s). "
                    f"Skipping deletion of DC msg {dc_msg_id}."
                )
                admin_tg_id = database.get_config("admin_tg_id")
                if admin_tg_id and _bot_module.tg_app:
                    try:
                        await _bot_module.tg_app.bot.send_message(
                            chat_id=int(admin_tg_id),
                            text=f"⚠️ <b>Bulk TG→DC deletion blocked</b>\nMore than {DELETE_SYNC_MAX} messages deleted in {DELETE_SYNC_WINDOW}s.\nTG msg {tg_msg_id} → DC msg {dc_msg_id} was <b>NOT</b> removed from Delta Chat.",
                            parse_mode='HTML'
                        )
                    except Exception:
                        pass
                return

            try:
                await asyncio.to_thread(_bot_module.dc_bot_instance.rpc.delete_messages, _bot_module.dc_accid, [dc_msg_id])
                logger.info(f"TG→DC: Deleted DC msg {dc_msg_id} (mirrored TG msg {tg_msg_id} in {chat_id})")
            except Exception as e:
                logger.warning(f"TG→DC: Could not delete DC msg {dc_msg_id}: {e}")


_bridged_chat_ids = set()
_bridged_group_ids = set()
_bridged_chat_usernames = set()
_bridged_chats_expires = 0.0


def _is_bridged_userbot_chat(chat_id, event):
    """Cache the small bridge registry, rather than every unknown incoming chat."""
    global _bridged_chat_ids, _bridged_group_ids, _bridged_chat_usernames, _bridged_chats_expires
    now = time.monotonic()
    if now >= _bridged_chats_expires:
        channels = database.get_all_channels()
        ids = [row['tg_channel_id'] for row in channels if row.get('tg_channel_id')]
        _bridged_group_ids = {variant for row in database.get_all_bridges() for variant in database._normalize_tg_id_variants(row[1])}
        _bridged_chat_ids = {variant for chat in ids for variant in database._normalize_tg_id_variants(chat)}
        # by name only for rows whose numeric ID is not known yet
        _bridged_chat_usernames = {row['tg_channel_username'].lower() for row in channels
                                   if row.get('tg_channel_username') and not row.get('tg_channel_id')}
        _bridged_chats_expires = now + 5
    variants = database._normalize_tg_id_variants(chat_id)
    if any(variant in _bridged_group_ids for variant in variants):
        return True
    if any(variant in _bridged_chat_ids for variant in variants):
        return bool(_get_cached_dc_channel_chat_id(chat_id))
    message = getattr(event, 'message', None)
    username = getattr(getattr(message, 'chat', None), 'username', None)
    return isinstance(username, str) and username.lower() in _bridged_chat_usernames


# A flooded public group bridged as a channel must not grow memory without bound: past this many
# waiting events for one chat further events are dropped. A dropped *new post* is recovered: the
# lowest dropped id is remembered, and once the queue has drained reconciliation fetches from there
# (a newer live post advancing the watermark does not hide the gap). Dropped edit and delete events
# are not recovered.
USERBOT_QUEUE_MAX = 500
_queue_overflow_logged: dict = {}
_dropped_from: dict = {}   # chat key -> the id just below the lowest dropped new post
_drop_generation: dict = {}   # chat key -> how many new posts were dropped so far (detects drops during a fetch)


def _note_dropped_post(tg_channel_id, event_data) -> None:
    msg_id = getattr(getattr(event_data, 'message', None), 'id', None)
    if isinstance(msg_id, int) and msg_id > 0:
        key = _chan_key(tg_channel_id)
        _dropped_from[key] = min(_dropped_from.get(key, msg_id - 1), msg_id - 1)
        _drop_generation[key] = _drop_generation.get(key, 0) + 1


def _recovery_floor(tg_channel_id):
    """Where reconciliation must restart for this chat (a gap left by dropped posts), or None.
    Only once nothing is waiting any more, so posts still in the queue are not queued twice."""
    key = _chan_key(tg_channel_id)
    if key in _dropped_from and _channel_pending.get(key, 0) == 0:
        return _dropped_from[key]
    return None


async def _queue_userbot_event(tg_channel_id: int, event_type: str, event_data: any):
    """Queue a channel event to process it sequentially."""
    global _channel_queues, _channel_workers
    if not _is_bridged_userbot_chat(tg_channel_id, event_data):
        return None   # not ours: ignored (only a full queue returns False, "dropped")
    if tg_channel_id not in _channel_queues:
        _channel_queues[tg_channel_id] = asyncio.Queue()
    if _channel_queues[tg_channel_id].qsize() >= USERBOT_QUEUE_MAX:
        now = time.time()
        if now - _queue_overflow_logged.get(tg_channel_id, 0) > 60:
            _queue_overflow_logged[tg_channel_id] = now
            logger.warning(f"Userbot queue of chat {tg_channel_id} is full ({USERBOT_QUEUE_MAX} events waiting); dropping new events until it drains. "
                           f"Dropped posts are fetched again by reconciliation; dropped edits and deletions are not.")
        if event_type == 'new':
            _note_dropped_post(tg_channel_id, event_data)
        return False
    
    if tg_channel_id not in _channel_workers or _channel_workers[tg_channel_id].done():
        worker_task = asyncio.create_task(_channel_queue_worker(tg_channel_id))
        _channel_workers[tg_channel_id] = worker_task

    key = _chan_key(tg_channel_id)
    _channel_pending[key] = _channel_pending.get(key, 0) + 1
    if event_type == 'new':
        msg_id = getattr(getattr(event_data, 'message', None), 'id', None)
        if isinstance(msg_id, int) and msg_id > _channel_queued_max.get(key, 0):
            _channel_queued_max[key] = msg_id
    await _channel_queues[tg_channel_id].put((event_type, event_data))
    if tg_channel_id in _channel_crowded:
        _channel_crowded[tg_channel_id].set()
    return True


async def _channel_queue_worker(tg_channel_id: int):
    """Worker task that processes a single channel's events sequentially."""
    global _channel_queues, _userbot_tasks
    queue = _channel_queues.get(tg_channel_id)
    if not queue:
        return
    try:
        while True:
            event_type, event_data = await queue.get()
            crowded = _channel_crowded[tg_channel_id] = asyncio.Event()
            if queue.qsize():
                crowded.set()
            sticker_anim.waiting_room.set((tg_channel_id, crowded))   # copied into the task wait_for makes below
            current_task = asyncio.current_task()
            if current_task:
                _userbot_tasks.add(current_task)
            try:
                if event_type == 'new':
                    coro = _process_userbot_event_internal(event_data, is_edit=False)
                elif event_type == 'edit':
                    coro = _process_userbot_event_internal(event_data, is_edit=True)
                elif event_type == 'delete':
                    coro = _process_userbot_deletion_internal(event_data)
                else:
                    coro = None
                if coro is not None:
                    await asyncio.wait_for(coro, timeout=EVENT_PROCESS_TIMEOUT)
            except asyncio.TimeoutError:
                logger.error(f"Queued {event_type} event for channel {tg_channel_id} took longer than {EVENT_PROCESS_TIMEOUT}s; skipping it.")
            except Exception as e:
                logger.error(f"Error processing queued event for channel {tg_channel_id}: {e}")
            finally:
                if current_task:
                    _userbot_tasks.discard(current_task)
                key = _chan_key(tg_channel_id)
                left = _channel_pending.get(key, 0) - 1
                if left > 0:
                    _channel_pending[key] = left
                else:
                    _channel_pending.pop(key, None)
                queue.task_done()
    except asyncio.CancelledError:
        pass


async def _process_userbot_deletion(event):
    """Handle Telethon MessageDeleted events and sync deletions to Delta Chat (queues events)."""
    import bot as _bot_module
    chat_id = getattr(event, 'chat_id', None)
    if chat_id:
        await _bot_module._queue_userbot_event(chat_id, 'delete', event)


async def _process_userbot_event(event, is_edit=False):
    """Common logic for userbot new and edited posts (queues events per channel)."""
    import bot as _bot_module
    chat_id = getattr(event, 'chat_id', None)
    if chat_id:
        # Telegram login codes are handled without allocating a per-chat worker.
        if chat_id == 777000:
            await _process_userbot_event_internal(event, is_edit=is_edit)
            return
        await _bot_module._queue_userbot_event(chat_id, 'edit' if is_edit else 'new', event)


async def _process_userbot_event_internal(event, is_edit=False):
    """Internal logic for userbot events."""
    import bot as _bot_module
    msg = event.message
    if not msg:
        return

    # Safety check: ensure client is still active
    if not (_bot_module.userbot_client and _bot_module.userbot_client.is_connected()):
        return

    # Forward login/verification codes from Telegram's service account (ID 777000) to admin
    sender_id = getattr(msg, 'sender_id', None) or getattr(msg, 'from_id', None)
    if sender_id == 777000 and msg.text:
        logger.info("Userbot: Received message from Telegram service account (login code)")
        code_text = f"🔐 *Login code for technical account:*\n\n`{msg.text}`"
        admin_tg_id = database.get_config("admin_tg_id")
        if admin_tg_id and _bot_module.tg_app:
            try:
                await _bot_module.tg_app.bot.send_message(
                    chat_id=int(admin_tg_id),
                    text=code_text,
                    parse_mode='Markdown'
                )
            except Exception as e:
                logger.error(f"Failed to forward login code to TG admin: {e}")
        # Also send to DC admin
        admin_dc_email = database.get_config("admin_dc_email")
        if admin_dc_email and not database.get_admin_fingerprint():
            logger.warning("Login code not sent to Delta Chat: the admin's key is not bound yet. Send /initadmin to the bot "
                           "or set the fingerprint with set_admin.py --fingerprint.")
        elif admin_dc_email and _bot_module.dc_bot_instance and _bot_module.dc_accid:
            dc_code_text = f"🔐 Login code for technical account:\n\n{msg.text}"
            threading.Thread(target=_send_admin_dc_message_bg, args=(dc_code_text,), daemon=True).start()
        return  # Don't process further

    # Ignore outgoing messages sent by the userbot itself (e.g. /start or /botsend)
    if getattr(msg, 'out', False):
        return

    tg_channel_id = msg.chat_id
    # Only channels bridged via the userbot are handled here, so check that
    # before marking the message as processed: the mark is shared with the Bot
    # API handlers, and marking a message of a Bot API-bridged group (the
    # userbot is often a member too and usually sees it first) made the Bot
    # API handler drop it as a "duplicate update".
    if not _get_cached_dc_channel_chat_id(tg_channel_id) and not (
            getattr(msg.chat, 'username', None)
            and database.get_unresolved_channel_by_username(msg.chat.username)):
        return
    event_key = f"edit_{_get_content_hash(msg)}" if is_edit else "new"
    if _mark_processed(tg_channel_id, msg.id, event_key):
        return

    if is_edit:
        # Check message age (older than 7 days)
        try:
            from datetime import datetime, timezone
            msg_date = getattr(msg, 'date', None)
            if msg_date:
                now = datetime.now(timezone.utc)
                age = now - msg_date
                if age.days > 7:
                    logger.info(f"Userbot: Skipping edit relay for post {msg.id} in channel {tg_channel_id} because it is older than 7 days ({age.days} days).")
                    return
        except Exception as e:
            logger.warning(f"Userbot: Failed to check message age for post {msg.id}: {e}")

    # Check database
    dc_chat_id = _get_cached_dc_channel_chat_id(tg_channel_id)

    # A row added by @username whose numeric ID is not stored yet
    if not dc_chat_id:
        chat_username = getattr(msg.chat, 'username', None)
        if chat_username:
            chan_data = database.get_unresolved_channel_by_username(chat_username)
            if chan_data:
                dc_chat_id = chan_data['dc_chat_id']
                logger.info(f"USERBOT: Found matching channel by username @{chat_username}. Updating numeric ID to {tg_channel_id}...")
                database.update_channel_tg_id(chat_username, tg_channel_id)
                _invalidate_dc_channel_cache(tg_channel_id)

    if not dc_chat_id or not _bot_module.dc_bot_instance or not _bot_module.dc_accid:
        return

    # De-duplication: check message_map directly (skip for edits)
    if not is_edit:
        existing_dc_msg_id = database.get_dc_msg_id(msg.id, tg_channel_id, dc_chat_id)
        if existing_dc_msg_id:
            logger.info(f"USERBOT: Post {msg.id} in channel {tg_channel_id} already exists in message_map (dc_msg_id={existing_dc_msg_id}). Updating watermark and skipping.")
            _update_cached_last_msg_id(tg_channel_id, msg.id)
            return

        last_msg_id = _get_cached_last_msg_id(tg_channel_id)
        if last_msg_id > 0 and msg.id <= last_msg_id:
            logger.info(f"USERBOT: Skipping already relayed/old post {msg.id} in channel {tg_channel_id} (last_msg_id is {last_msg_id})")
            return

    # Content-based change detection (prevent ghost edits from reactions/views)
    new_hash = _get_content_hash(msg)
    old_hash = database.get_message_content_hash(msg.id, tg_channel_id, dc_chat_id)
    
    if is_edit and old_hash and old_hash == new_hash:
        # Content hasn't changed, ignore metadata update (reactions, views)
        return

    # For broadcast channel edits: if post was never relayed to DC before, relay cleanly as a fresh post
    is_broadcast_channel = bool(database.get_channel_by_tg_id(tg_channel_id) or database.get_channel_by_dc_chat_id(dc_chat_id) or (getattr(msg, 'is_channel', False) and not getattr(msg, 'is_group', False)))
    if is_edit and is_broadcast_channel:
        existing_dc_msg_id = database.get_dc_msg_id(msg.id, tg_channel_id, dc_chat_id)
        if not existing_dc_msg_id:
            # Post was never relayed to DC before; relay cleanly as a fresh post without [Edited]
            is_edit = False

    # Relay the message using the shared helper
    await _bot_module._relay_userbot_message(dc_chat_id, msg, is_edit=is_edit)


_userbot_restart_failures = 0
_userbot_restart_after = 0.0
_userbot_restart_task = None


def _userbot_restart_delay(failures):
    return min(30 * 2 ** min(max(failures - 1, 0), 4), 300)


def _schedule_userbot_restart():
    global _userbot_restart_task
    if (_userbot_restart_task is not None and not _userbot_restart_task.done()) or time.monotonic() < _userbot_restart_after:
        return
    _userbot_restart_task = asyncio.create_task(_restart_userbot_with_backoff())


async def _restart_userbot_with_backoff():
    import bot as _bot_module
    global _userbot_restart_failures, _userbot_restart_after
    try:
        started = await _bot_module.start_userbot()
    except Exception as e:
        logger.warning("Userbot watchdog restart failed: %s", e)
        started = False
    if started:
        _userbot_restart_failures = 0
        _userbot_restart_after = 0.0
    else:
        _userbot_restart_failures += 1
        delay = _userbot_restart_delay(_userbot_restart_failures)
        _userbot_restart_after = time.monotonic() + delay
        logger.warning("Userbot restart failed; retrying in at least %s seconds", delay)


def _disconnect_pending():
    for task in asyncio.all_tasks():
        if task is asyncio.current_task() or task.done():
            continue
        coro = task.get_coro()
        name = getattr(coro, '__qualname__', getattr(coro, '__name__', ''))
        if '_disconnect_coro' in name:
            return True
    return False


async def _close_userbot_client(client):
    """Keep ownership of the session until all disconnect writers have stopped."""
    disconnect_task = None
    try:
        disconnect_task = asyncio.ensure_future(client.disconnect())
        await asyncio.wait_for(asyncio.shield(disconnect_task), timeout=10)
    except Exception as e:
        logger.warning("Error disconnecting old Userbot client: %s", e)

    deadline = time.monotonic() + 15
    while True:
        try:
            stopped = not client.is_connected() and not _disconnect_pending()
            stopped = stopped and (disconnect_task is None or disconnect_task.done())
        except Exception:
            stopped = False
        if stopped:
            if disconnect_task is not None:
                # Retrieve failures even if the initial disconnect wait timed out.
                try:
                    disconnect_task.result()
                except Exception:
                    pass
            try:
                session = getattr(client, 'session', None)
                if session is not None:
                    session.close()
                return True
            except Exception as e:
                logger.warning("Could not close old Userbot session: %s", e)
                return False
        if time.monotonic() >= deadline:
            logger.warning("Old Userbot client is still disconnecting; aborting restart")
            # Do not cancel Telethon's session-writing disconnect. Consume a late error.
            if disconnect_task is not None:
                disconnect_task.add_done_callback(lambda task: task.exception() if not task.cancelled() else None)
            return False
        await asyncio.sleep(0.25)


async def start_userbot():
    """Initialize and start the Telethon Userbot client."""
    import bot as _bot_module
    global _userbot_tasks, _is_starting_userbot, _channel_workers, _channel_queues, _last_live_event_ts
    if not TelegramClient:
        return
    
    if _is_starting_userbot:
        logger.info("Userbot start/restart is already in progress, skipping.")
        return

    _is_starting_userbot = True
    api_id = database.get_config("api_id")
    api_hash = database.get_config("api_hash")
    if not (api_id and api_hash):
        _is_starting_userbot = False
        return

    try:
        # 1. Stop and clear all pending tasks and queues from the old client
        if _channel_workers:
            logger.info(f"Cancelling {len(_channel_workers)} active channel queue worker tasks...")
            for task in _channel_workers.values():
                if not task.done():
                    task.cancel()
            await asyncio.gather(*_channel_workers.values(), return_exceptions=True)
            _channel_workers.clear()
            _channel_queues.clear()
            _channel_pending.clear()
            _channel_queued_max.clear()

        if _userbot_tasks:
            logger.info(f"Cancelling {len(_userbot_tasks)} pending Userbot tasks during restart...")
            for task in _userbot_tasks:
                if not task.done():
                    task.cancel()
            
            # Wait for tasks to actually exit
            await asyncio.gather(*_userbot_tasks, return_exceptions=True)
            _userbot_tasks.clear()

        # 2. Never open the same session while the old client can still write it.
        if _bot_module.userbot_client:
            if not await _close_userbot_client(_bot_module.userbot_client):
                return False
            _bot_module.userbot_client = None

        # Force garbage collection to clean up any unreferenced client/connection tasks
        import gc
        gc.collect()
        await asyncio.sleep(1.0)
        
        logger.info("Initializing new Telethon Userbot client...")
        try:
            import file_perms
            file_perms.harden_session_files(_bot_module.USERBOT_SESSION_PATH)   # a full login: owner only
        except Exception as perm_err:
            logger.debug(f"Could not tighten the session file mode: {perm_err}")
        _bot_module.userbot_client = TelegramClient(
            _bot_module.USERBOT_SESSION_PATH,
            int(api_id),
            api_hash,
            sequential_updates=False,
            connection_retries=5,
            auto_reconnect=True,
            flood_sleep_threshold=60,
            retry_delay=1
        )
        
        @_bot_module.userbot_client.on(tg_events.NewMessage())
        async def on_new_userbot_msg(event):
            global _last_live_event_ts
            _last_live_event_ts = time.time()
            asyncio.create_task(_process_userbot_event(event, is_edit=False))
            
        @_bot_module.userbot_client.on(tg_events.MessageEdited())
        async def on_edited_userbot_msg(event):
            asyncio.create_task(_process_userbot_event(event, is_edit=True))

        @_bot_module.userbot_client.on(tg_events.MessageDeleted())
        async def on_deleted_userbot_msg(event):
            asyncio.create_task(_process_userbot_deletion(event))

        await asyncio.wait_for(_bot_module.userbot_client.start(), timeout=60.0)
        logger.info("Telethon Userbot client started successfully.")
        _last_live_event_ts = time.time()
        
        # Auto-sync detection
        me = await asyncio.wait_for(_bot_module.userbot_client.get_me(), timeout=15.0)
        if me:
            last_id = database.get_config("userbot_last_user_id")
            if last_id != str(me.id):
                logger.info(f"New Userbot account detected ({me.id}). Scheduling auto-sync in 10s to allow connection to stabilize...")
                database.set_config("userbot_last_user_id", str(me.id))
                async def _delayed_sync():
                    await asyncio.sleep(10)
                    await sync_userbot_channels()
                asyncio.create_task(_delayed_sync())
        return True
    except Exception as e:
        logger.warning(f"Failed to start Userbot client: {e}")
        # Retain the failed client for the next attempt if it cannot stop safely.
        if _bot_module.userbot_client and await _close_userbot_client(_bot_module.userbot_client):
            _bot_module.userbot_client = None
        return False
    finally:
        _is_starting_userbot = False

