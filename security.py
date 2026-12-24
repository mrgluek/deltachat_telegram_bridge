"""Rate limiting, dedup/cooldown logic, and the message-filter cache.

Pure leaf module except `_wait_for_global_dc_rate_limit`, which reaches
`bot.tg_app` via a function-local `import bot` (never module-level, and
never `from bot import tg_app`) to avoid both a stale-reference bug
(tg_app is reassigned after this module loads) and the self-import
deadlock described in bot.py's run_cli() comment.
"""
import asyncio
import collections
import logging
import re
import threading
import time
from collections import defaultdict
from typing import Optional

import database
import dc_fingerprint
from telegram.error import NetworkError, TimedOut

logger = logging.getLogger("tg_dc_bridge")


DC_FALLBACK_PATTERN = re.compile(r'\s*\[(?:Image|Video|Voice|Audio|Document|File|Sticker|Gif)[ \-–]+[^\]]+\]', re.IGNORECASE)


RATE_LIMIT_WINDOW = 60   # seconds


RATE_LIMIT_MAX = 30       # max messages per window per chat


SENDER_RATE_MAX = 20      # of them at most this many from one sender, so that others keep a share


_filter_cache: list[str] = []


_filter_regex: Optional[re.Pattern] = None


_filter_cache_lock = threading.Lock()


def _reload_filter_cache():
    """Reload active filter patterns into memory and compile into a unified regex."""
    global _filter_cache, _filter_regex
    with _filter_cache_lock:
        try:
            patterns = database.get_all_filter_patterns()
            _filter_cache = [p.lower() for p in patterns]
            if _filter_cache:
                sorted_pats = sorted(_filter_cache, key=len, reverse=True)
                escaped = [re.escape(p) for p in sorted_pats]
                _filter_regex = re.compile("|".join(escaped), re.IGNORECASE)
            else:
                _filter_regex = None
        except Exception as e:
            logger.error(f"Failed to reload filter cache: {e}")


def is_text_filtered(text: str | None) -> tuple[bool, str | None]:
    """Check if text contains any configured filter pattern (case-insensitive) via compiled regex."""
    if not isinstance(text, str) or not text:
        return False, None
    with _filter_cache_lock:
        regex = _filter_regex
    if not regex:
        return False, None
    m = regex.search(text)
    if m:
        return True, m.group(0).lower()
    return False, None


# Senders (by key fingerprint) whose Delta Chat messages are not relayed to Telegram.
_filtered_bot_fps: frozenset = frozenset()

# (accid, contact id) -> (fingerprint or None, time read): one encryption-info lookup per
# sender per few minutes instead of one per message.
_sender_fp_cache: dict = {}
_SENDER_FP_TTL = 600
_SENDER_NOKEY_TTL = 60
_sender_fp_lock = threading.Lock()


def _reload_bot_filter_cache():
    """Reload the filtered sender keys into memory."""
    global _filtered_bot_fps
    try:
        _filtered_bot_fps = frozenset(fp for _e, fp, _n in database.get_filtered_bots())
    except Exception as e:
        logger.error(f"Failed to reload bot filter cache: {e}")
    with _sender_fp_lock:
        _sender_fp_cache.clear()


def filtered_sender_fp(bot, accid, from_id) -> str | None:
    """The fingerprint if the sender's key is in the filtered list, else None.

    Costs nothing while the list is empty; otherwise one RPC per sender per cache period."""
    fps = _filtered_bot_fps
    if not fps or not from_id or from_id <= 9:
        return None
    key = (accid, from_id)
    now = time.time()
    with _sender_fp_lock:
        hit = _sender_fp_cache.get(key)
    if hit and now - hit[1] < (_SENDER_FP_TTL if hit[0] else _SENDER_NOKEY_TTL):
        fp = hit[0]
    else:
        fp = dc_fingerprint.get_contact_fingerprint(bot.rpc, accid, from_id)
        with _sender_fp_lock:
            if len(_sender_fp_cache) > 5000:
                _sender_fp_cache.clear()
            _sender_fp_cache[key] = (fp, now)
        if fp and fp in fps:
            try:
                c = bot.rpc.get_contact(accid, from_id)
                database.update_filtered_bot_info(fp, getattr(c, "address", "") or "", getattr(c, "display_name", "") or "")
            except Exception:
                pass
    return fp if fp and fp in fps else None


# Outgoing Delta Chat sends are paced by a token bucket, not a sliding window.
# chatmail relays limit each sender with GCRA: max_user_send_per_minute = 60
# and max_user_send_burst_size = 10. The old "60 per 60 s window" let up to 60
# messages out at once, so the relay answered "450 4.7.1 Too much mail" after
# the 10th and the core had to retry. 50/min (one every 1.2 s) with a burst of
# 5 leaves headroom for the core's own SMTP traffic (sync messages, receipts).
GLOBAL_DC_RATE_LIMIT = 50    # messages


GLOBAL_DC_RATE_WINDOW = 60   # seconds


DC_SEND_BURST = 5            # sends allowed back-to-back after an idle period


# Two queues: bridged groups are conversations and go first; broadcast channel
# posts (including catchup backlogs of hundreds of posts) wait behind them.
PRIORITY_GROUP = 0


PRIORITY_CHANNEL = 1


_dc_send_waiters: dict[int, collections.deque] = {
    PRIORITY_GROUP: collections.deque(),
    PRIORITY_CHANNEL: collections.deque(),
}


_dc_send_tokens: float = float(DC_SEND_BURST)


_dc_send_tokens_ts: float = time.monotonic()


_dc_send_dispatcher: Optional[asyncio.Task] = None


# Group messages go first, but after this many group sends in a row while channel posts are
# waiting, one channel post gets the next token (so busy groups cannot starve the channels).
CHANNEL_SHARE_AFTER_GROUPS = 4


_group_streak = 0


# Set when a new waiter arrives, so a group message doesn't sit out the
# dispatcher's pause while channel posts are held back.
_dc_send_wakeup: Optional[asyncio.Event] = None


# The core sends its SMTP queue strictly in order, and after a relay rejection
# it backs off with the rest of the queue waiting. A command reply sent while
# hundreds of channel posts sit in that queue arrives many minutes late. So
# channel posts are only handed to the core while few of the bridge's own
# messages are still pending there; group messages and command replies are
# never held back.
CORE_OUTBOX_MAX_PENDING = 8


CORE_OUTBOX_TRACK_TTL = 600   # stop waiting for a message the core sits on longer than this


CORE_OUTBOX_TRACK_MAX = 200   # tracked entries; the oldest fall out first, so the list cannot grow without bound


_core_outbox: collections.deque = collections.deque(maxlen=CORE_OUTBOX_TRACK_MAX)   # (dc_msg_id, sent_at)


# DC message states that mean "still in the core's outgoing queue".
_DC_STATE_OUT_PREPARING = 18


_DC_STATE_OUT_PENDING = 20


def track_dc_outgoing(dc_msg_id) -> None:
    """Remember a bridge message handed to the core, to measure the core's outbox."""
    if isinstance(dc_msg_id, int) and dc_msg_id > 0:
        _core_outbox.append((dc_msg_id, time.monotonic()))


def _core_outbox_pending_count() -> int:
    """How many tracked messages the core has not sent yet (counting stops at CORE_OUTBOX_MAX_PENDING).

    Blocking RPC; run in a thread. The core sends its queue in order, so the oldest entries are
    checked first and the check stops as soon as CORE_OUTBOX_MAX_PENDING of them are still pending:
    at most CORE_OUTBOX_MAX_PENDING RPCs plus one per entry that has finished since the last check
    (finished entries are dropped), never one per tracked message."""
    import bot as _bot_module
    now = time.monotonic()
    dc = _bot_module.dc_bot_instance
    entries = [e for e in list(_core_outbox) if now - e[1] <= CORE_OUTBOX_TRACK_TTL]
    keep = []
    unchecked = []
    for i, (msg_id, sent_at) in enumerate(entries):
        if len(keep) >= CORE_OUTBOX_MAX_PENDING:
            unchecked = entries[i:]
            break
        try:
            state = dc.rpc.get_message(_bot_module.dc_accid, msg_id).state
        except Exception:
            continue  # deleted or unreadable: not blocking anything
        if state in (_DC_STATE_OUT_PREPARING, _DC_STATE_OUT_PENDING):
            keep.append((msg_id, sent_at))
    _core_outbox.clear()
    _core_outbox.extend(keep + unchecked)
    return len(keep) + len(unchecked)


async def _core_outbox_has_room() -> bool:
    global _core_outbox_full
    if len(_core_outbox) < CORE_OUTBOX_MAX_PENDING:
        _core_outbox_full = False
        return True
    try:
        pending = await asyncio.to_thread(_core_outbox_pending_count)
    except Exception as e:
        logger.warning(f"Could not check the core outbox: {e}")
        return True
    _core_outbox_full = pending >= CORE_OUTBOX_MAX_PENDING
    return not _core_outbox_full


# Send counters since the last flush_send_stats(); stored hourly for /status.
_send_stats = {"group": 0, "channel": 0, "rate_wait": 0.0, "outbox_wait": 0.0}


_core_outbox_full = False   # result of the last outbox check, shown in /status


def get_dc_backlog() -> int:
    """Messages the bridge still has to hand to the core (both priorities)."""
    waiting = get_dc_send_waiting()
    try:
        import userbot as _userbot_module
        pending = _userbot_module.get_pending_event_count()
    except Exception:
        pending = 0
    return max(pending, waiting[PRIORITY_CHANNEL]) + waiting[PRIORITY_GROUP]


def flush_send_stats() -> None:
    """Write the counters collected since the last call into the hourly table."""
    snap = dict(_send_stats)
    for k in _send_stats:
        _send_stats[k] = 0 if isinstance(_send_stats[k], int) else 0.0
    try:
        database.record_send_stats(snap["group"], snap["channel"], snap["rate_wait"], snap["outbox_wait"], get_dc_backlog())
    except Exception as e:
        logger.warning(f"Could not store send stats: {e}")


def get_core_outbox_pending() -> int:
    """Bridge messages the core has not sent yet. Blocking RPC; call from a thread."""
    return _core_outbox_pending_count()


def is_core_outbox_full() -> bool:
    return _core_outbox_full


# Recent send timestamps, kept for diagnostics.
_global_dc_send_times = collections.deque(maxlen=GLOBAL_DC_RATE_LIMIT)


_last_owner_notification_time = 0


RATE_LIMIT_NOTIFY_MIN_BACKLOG = 30   # posts waiting before the owner is told


RATE_LIMIT_NOTIFY_INTERVAL = 900     # seconds between owner notifications


def get_dc_send_waiting() -> dict[int, int]:
    """Number of sends currently waiting for a token, per priority."""
    return {prio: sum(1 for f in q if not f.done()) for prio, q in _dc_send_waiters.items()}


def _refill_dc_send_tokens() -> None:
    global _dc_send_tokens, _dc_send_tokens_ts
    now = time.monotonic()
    rate = GLOBAL_DC_RATE_LIMIT / GLOBAL_DC_RATE_WINDOW
    _dc_send_tokens = min(float(DC_SEND_BURST), _dc_send_tokens + (now - _dc_send_tokens_ts) * rate)
    _dc_send_tokens_ts = now


def _notify_owner_about_backlog() -> None:
    """Tell the owner about a real send backlog, at most every RATE_LIMIT_NOTIFY_INTERVAL."""
    import bot as _bot_module
    global _last_owner_notification_time
    now = time.time()
    if now - _last_owner_notification_time <= RATE_LIMIT_NOTIFY_INTERVAL:
        return
    waiting = get_dc_send_waiting()
    # Most of a channel backlog sits in the per-channel userbot queues, not here.
    backlog = get_dc_backlog()
    if backlog < RATE_LIMIT_NOTIFY_MIN_BACKLOG:
        return
    admin_tg_id = database.get_config("admin_tg_id")
    if not (admin_tg_id and _bot_module.tg_app):
        return
    _last_owner_notification_time = now
    eta_min = max(1, round(backlog * GLOBAL_DC_RATE_WINDOW / GLOBAL_DC_RATE_LIMIT / 60))
    notification = (
        f"⏳ *Delta Chat send limit reached* ({GLOBAL_DC_RATE_LIMIT} msgs / {GLOBAL_DC_RATE_WINDOW}s)\n"
        f"{backlog} posts are waiting, sending them takes ~{eta_min} min.\n"
        f"Bridged groups are sent first, channel posts after them. Nothing is lost."
    )
    logger.info(f"DC send backlog: {backlog} waiting (groups: {waiting[PRIORITY_GROUP]}, channel events: {backlog - waiting[PRIORITY_GROUP]}).")
    asyncio.create_task(_bot_module.tg_app.bot.send_message(chat_id=admin_tg_id, text=notification, parse_mode='Markdown'))


def _first_live_waiter(prio: int) -> Optional[asyncio.Future]:
    q = _dc_send_waiters[prio]
    while q and q[0].done():
        q.popleft()
    return q[0] if q else None


async def _dc_send_dispatch_loop():
    """Hand out send tokens one by one while anyone is waiting, then exit."""
    global _dc_send_tokens, _dc_send_dispatcher, _group_streak
    rate = GLOBAL_DC_RATE_LIMIT / GLOBAL_DC_RATE_WINDOW
    try:
        while True:
            group = _first_live_waiter(PRIORITY_GROUP)
            channel = _first_live_waiter(PRIORITY_CHANNEL)
            if group is None and channel is None:
                break
            _refill_dc_send_tokens()
            if _dc_send_tokens < 1:
                _notify_owner_about_backlog()
                pause = (1 - _dc_send_tokens) / rate
                _send_stats["rate_wait"] += pause
                await asyncio.sleep(pause)
                continue
            serve_channel = group is None or (channel is not None and _group_streak >= CHANNEL_SHARE_AFTER_GROUPS)
            if serve_channel and not await _core_outbox_has_room():
                # Channel posts also wait until the core has worked off its outbox.
                if group is not None:
                    serve_channel = False   # the core is busy: a group message may still go
                else:
                    _notify_owner_about_backlog()
                    _dc_send_wakeup.clear()
                    held_since = time.monotonic()
                    try:
                        await asyncio.wait_for(_dc_send_wakeup.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass
                    _send_stats["outbox_wait"] += time.monotonic() - held_since
                    continue
            # The outbox check above awaits: a waiter picked before it may have been cancelled
            # meanwhile, so the live waiters are looked at again and a done future never gets a
            # result (and no token is spent on it).
            if serve_channel:
                if _first_live_waiter(PRIORITY_CHANNEL) is None:
                    continue
                fut = _dc_send_waiters[PRIORITY_CHANNEL].popleft()
            else:
                if _first_live_waiter(PRIORITY_GROUP) is None:
                    continue
                fut = _dc_send_waiters[PRIORITY_GROUP].popleft()
            if fut.done():
                continue
            if serve_channel:
                _group_streak = 0
            else:
                _group_streak += 1
            _dc_send_tokens -= 1
            _send_stats["channel" if serve_channel else "group"] += 1
            _global_dc_send_times.append(time.time())
            fut.set_result(None)
    finally:
        _dc_send_dispatcher = None


async def _wait_for_global_dc_rate_limit(priority: int = PRIORITY_GROUP):
    """Wait for a slot to send one Delta Chat message.

    Sends are paced to GLOBAL_DC_RATE_LIMIT per window with bursts of at most
    DC_SEND_BURST. Waiters of the same priority go in arrival order (keeps the
    order of messages within a chat); PRIORITY_GROUP always goes before
    PRIORITY_CHANNEL.
    """
    global _dc_send_dispatcher, _dc_send_wakeup
    fut = asyncio.get_running_loop().create_future()
    _dc_send_waiters[priority].append(fut)
    if _dc_send_dispatcher is None or _dc_send_dispatcher.done():
        # Created here so it belongs to the running event loop.
        _dc_send_wakeup = asyncio.Event()
        _dc_send_dispatcher = asyncio.create_task(_dc_send_dispatch_loop())
    else:
        _dc_send_wakeup.set()
    try:
        await fut
    except asyncio.CancelledError:
        # A cancelled waiter is skipped by the dispatcher (fut.done() is True).
        fut.cancel()
        raise


_processed_tg_msgs: dict[tuple[int, int, str], float] = {}


DELETE_SYNC_MAX = 10          # max messages to auto-delete


DELETE_SYNC_WINDOW = 60       # seconds


_deletion_sync_times: list[float] = []


_deletion_sync_lock = threading.Lock()


_bot_initiated_dc_deletes: set[int] = set()


_bot_initiated_dc_deletes_lock = threading.Lock()


def _register_bot_initiated_delete(dc_msg_id: int):
    """Mark a DC message as being deleted by the bot (e.g. edit replacement). Thread-safe."""
    with _bot_initiated_dc_deletes_lock:
        _bot_initiated_dc_deletes.add(dc_msg_id)


def _consume_bot_initiated_delete(dc_msg_id: int) -> bool:
    """Returns True (and removes the mark) if this deletion was bot-initiated."""
    with _bot_initiated_dc_deletes_lock:
        if dc_msg_id in _bot_initiated_dc_deletes:
            _bot_initiated_dc_deletes.discard(dc_msg_id)
            return True
        return False


def _is_deletion_rate_limited() -> bool:
    """Returns True if too many deletions have been synced recently (safety guard)."""
    with _deletion_sync_lock:
        now = time.time()
        _deletion_sync_times[:] = [t for t in _deletion_sync_times if now - t < DELETE_SYNC_WINDOW]
        if len(_deletion_sync_times) >= DELETE_SYNC_MAX:
            return True
        _deletion_sync_times.append(now)
        return False


def _mark_processed(chat_id: int, msg_id: int, event_type: str = 'new') -> bool:
    """Returns True if this message event was already processed in the last 120 seconds."""
    now = time.time()
    key = (chat_id, msg_id, event_type)
    last = _processed_tg_msgs.get(key, 0)
    if now - last < 120:
        return True
    _processed_tg_msgs[key] = now
    if len(_processed_tg_msgs) > 2000:
        cutoff = now - 120
        keys_to_delete = [k for k, v in _processed_tg_msgs.items() if v < cutoff]
        for k in keys_to_delete:
            del _processed_tg_msgs[k]
    return False


async def retry_async(coro_func, *args, max_retries=5, delay=2.0, backoff=2.0, exceptions=(TimeoutError, asyncio.TimeoutError, ConnectionError, OSError, NetworkError, TimedOut), **kwargs):
    """Retries an async function with exponential backoff."""
    last_exception = None
    for attempt in range(max_retries):
        try:
            return await coro_func(*args, **kwargs)
        except exceptions as e:
            last_exception = e
            if attempt == max_retries - 1:
                break
            wait = delay * (backoff ** attempt)
            logger.warning(f"Operation failed with {type(e).__name__}, retrying in {wait:.1f}s (attempt {attempt + 1}/{max_retries})")
            await asyncio.sleep(wait)
    raise last_exception


# Per-sender limit for bot commands on Delta Chat (a stranger can write to the bot): 6 a minute,
# then further commands are dropped without an answer. Memory is bounded.
COMMAND_RATE_MAX = 6


COMMAND_RATE_WINDOW = 60


_COMMAND_RATE_MAX_SENDERS = 2000


_command_hits: dict = {}


_command_hits_lock = threading.Lock()


def allow_command(sender_key) -> bool:
    """True if this sender may run another command now (token window per sender)."""
    now = time.monotonic()
    with _command_hits_lock:
        if len(_command_hits) > _COMMAND_RATE_MAX_SENDERS:
            for k in [k for k, q in _command_hits.items() if not q or now - q[-1] >= COMMAND_RATE_WINDOW]:
                del _command_hits[k]
            if len(_command_hits) > _COMMAND_RATE_MAX_SENDERS:
                _command_hits.clear()
        q = _command_hits.setdefault(sender_key, collections.deque())
        while q and now - q[0] >= COMMAND_RATE_WINDOW:
            q.popleft()
        if len(q) >= COMMAND_RATE_MAX:
            return False
        q.append(now)
        return True


# All command replies together (a stranger with many accounts has one per-sender allowance each):
# 20 a minute for non-privileged senders. The owner and sub-admins skip this budget.
COMMAND_REPLY_PER_MINUTE = 20


_reply_tokens = float(COMMAND_REPLY_PER_MINUTE)


_reply_tokens_ts = time.monotonic()


def allow_command_reply() -> bool:
    """Take one token of the global command-reply budget; False when it is used up."""
    global _reply_tokens, _reply_tokens_ts
    with _command_hits_lock:
        now = time.monotonic()
        _reply_tokens = min(float(COMMAND_REPLY_PER_MINUTE), _reply_tokens + (now - _reply_tokens_ts) * COMMAND_REPLY_PER_MINUTE / 60.0)
        _reply_tokens_ts = now
        if _reply_tokens < 1:
            return False
        _reply_tokens -= 1
        return True


# Notices to the owner that outsiders or floods can trigger (the bot made admin of a channel, "bulk
# deletion blocked"): each kind is limited per key and per hour overall.
_notice_times: dict = {}


_notice_lock = threading.Lock()


def owner_notice_allowed(kind: str, key=None, per_key_seconds: float = 3600, max_per_hour: int = 6) -> bool:
    """True if a notice of this kind may go to the owner now; records it when allowed."""
    now = time.time()
    with _notice_lock:
        kinds = _notice_times.setdefault(kind, {"keys": {}, "recent": collections.deque()})
        recent = kinds["recent"]
        while recent and now - recent[0] >= 3600:
            recent.popleft()
        if len(recent) >= max_per_hour:
            return False
        last = kinds["keys"].get(key)
        if last is not None and now - last < per_key_seconds:
            return False
        if len(kinds["keys"]) > 1000:
            kinds["keys"].clear()
        kinds["keys"][key] = now
        recent.append(now)
        return True


def recent_command_count(sender_key) -> int:
    """How many commands this sender has made in the current window (no side effect)."""
    now = time.monotonic()
    with _command_hits_lock:
        q = _command_hits.get(sender_key)
        return sum(1 for t in q if now - t < COMMAND_RATE_WINDOW) if q else 0


_rate_limits: dict[int, list[float]] = defaultdict(list)


_rate_lock = threading.Lock()   # the counters are used by the Delta Chat thread and the asyncio loop


_sender_rate_limits: dict = {}   # (chat id, sender) -> times of this sender's relayed messages
_SENDER_RATE_KEYS_MAX = 2000


def _recent(timestamps, now: float) -> list[float]:
    return [t for t in timestamps if now - t < RATE_LIMIT_WINDOW]


def _rate_limit_exceeded(chat_id: int, sender=None) -> bool:
    """True if this chat (or this sender in it) is over the limit right now. Unlike _is_rate_limited
    it counts nothing."""
    now = time.time()
    with _rate_lock:
        if sender is not None and len(_recent(_sender_rate_limits.get((chat_id, sender), ()), now)) >= SENDER_RATE_MAX:
            return True
        return len(_recent(_rate_limits.get(chat_id, ()), now)) >= RATE_LIMIT_MAX


def _is_rate_limited(chat_id: int, sender=None) -> bool:
    """Returns True if this chat, or this sender in it, has exceeded the rate limit; else counts the
    message. A message over the sender's share does not use up the chat's allowance."""
    with _rate_lock:
        now = time.time()
        own = None
        if sender is not None:
            if len(_sender_rate_limits) >= _SENDER_RATE_KEYS_MAX:
                for key in [k for k, v in _sender_rate_limits.items() if not _recent(v, now)]:
                    del _sender_rate_limits[key]
                if len(_sender_rate_limits) >= _SENDER_RATE_KEYS_MAX:
                    _sender_rate_limits.clear()
            own = _sender_rate_limits[(chat_id, sender)] = _recent(_sender_rate_limits.get((chat_id, sender), ()), now)
            if len(own) >= SENDER_RATE_MAX:
                return True
        _rate_limits[chat_id] = _recent(_rate_limits[chat_id], now)
        if len(_rate_limits[chat_id]) >= RATE_LIMIT_MAX:
            return True
        _rate_limits[chat_id].append(now)
        if own is not None:
            own.append(now)
        return False


# Senders are told when a message of theirs is not relayed, but not about every one of a flood:
# once per sender a window, and at most this many notices per chat in it.
RATE_NOTICES_PER_CHAT = 3
_rate_notices: dict[int, dict] = {}


def rate_notice_due(chat_id: int, sender) -> bool:
    """True if a "not relayed" notice may be sent now; records it."""
    now = time.time()
    with _rate_lock:
        if len(_rate_notices) >= _SENDER_RATE_KEYS_MAX:
            _rate_notices.clear()
        sent = _rate_notices[chat_id] = {k: t for k, t in _rate_notices.get(chat_id, {}).items() if now - t < RATE_LIMIT_WINDOW}
        if sender in sent or len(sent) >= RATE_NOTICES_PER_CHAT:
            return False
        sent[sender] = now
        return True


_notice_tasks: set = set()


def notify_rate_limited(message, chat_id: int, sender) -> None:
    """Answer a Telegram message that is over the rate limit (not every message of a flood). The
    reply is sent in its own task: the update handler does not wait for Telegram."""
    if not rate_notice_due(chat_id, sender):
        return
    logger.warning(f"TG→DC: rate limit reached in TG chat {chat_id}; some messages are not relayed")

    async def send():
        try:
            await message.reply_text("⚠️ Too many messages at once: some are not relayed to Delta Chat.")
        except Exception as e:
            logger.debug(f"Could not send the rate limit notice to TG chat {chat_id}: {e}")

    task = asyncio.get_running_loop().create_task(send())
    _notice_tasks.add(task)
    task.add_done_callback(_notice_tasks.discard)


# Edits and reactions going to Telegram. What is too early is held back and sent once, with the latest
# state, when its turn comes (see dc_events). Held messages are in memory only: a restart, or more
# than SYNC_HELD_MAX of them, loses them.
SYNC_MIN_INTERVAL = 5.0   # seconds between two syncs of the same kind for one message
SYNC_CHAT_MAX = 20        # Telegram calls for edits and reactions per chat per window
SYNC_HELD_MAX = 500       # messages waiting for their turn
_sync_lock = threading.Lock()
_sync_last: dict = {}     # (kind, message id) -> time of the last sync
_sync_times: dict[int, list[float]] = {}
_sync_held: set = set()


def _room_wait(chat_id: int, cost: int, now: float) -> float:
    """Seconds until the chat's allowance has room for this many calls (call under _sync_lock)."""
    times = _sync_times[chat_id] = [t for t in _sync_times.get(chat_id, ()) if now - t < RATE_LIMIT_WINDOW]
    if len(times) + cost <= SYNC_CHAT_MAX:
        return 0.0
    return max(times[len(times) + cost - SYNC_CHAT_MAX - 1] + RATE_LIMIT_WINDOW - now, 0.1)


def sync_delay(kind: str, chat_id: int, msg_id: int, cost: int = 1) -> float:
    """0 if this message may be synced now (and records it), else seconds to wait."""
    now = time.monotonic()
    cost = min(cost, SYNC_CHAT_MAX)
    with _sync_lock:
        last = _sync_last.get((kind, msg_id))
        if last is not None and now - last < SYNC_MIN_INTERVAL:
            return last + SYNC_MIN_INTERVAL - now
        wait = _room_wait(chat_id, cost, now)
        if wait:
            return wait
        _sync_times[chat_id].extend([now] * cost)
        if len(_sync_last) >= _SENDER_RATE_KEYS_MAX:
            for key in [k for k, t in _sync_last.items() if now - t >= SYNC_MIN_INTERVAL]:
                del _sync_last[key]
        _sync_last[(kind, msg_id)] = now
        return 0.0


def sync_room_in(chat_id: int, cost: int = 1) -> float:
    """Seconds until the chat's allowance has room again (0: it has now). Counts nothing."""
    with _sync_lock:
        return _room_wait(chat_id, min(cost, SYNC_CHAT_MAX), time.monotonic())


def sync_held(kind: str, msg_id: int) -> bool:
    with _sync_lock:
        return (kind, msg_id) in _sync_held


def hold_sync(kind: str, msg_id: int) -> bool:
    """Marks a message as waiting; False if it already waits or too many do."""
    with _sync_lock:
        if (kind, msg_id) in _sync_held or len(_sync_held) >= SYNC_HELD_MAX:
            return False
        _sync_held.add((kind, msg_id))
        return True


def release_sync(kind: str, msg_id: int) -> None:
    with _sync_lock:
        _sync_held.discard((kind, msg_id))


EDIT_DEBOUNCE_SECONDS = 60


_edit_timestamps: dict[tuple[int, int], float] = {}


def _is_edit_debounced(chat_id: int, msg_id: int) -> bool:
    """Returns True if an edit for this message was relayed too recently."""
    now = time.time()
    key = (chat_id, msg_id)
    last = _edit_timestamps.get(key, 0)
    if now - last < EDIT_DEBOUNCE_SECONDS:
        return True
    _edit_timestamps[key] = now
    # Purge old entries periodically
    if len(_edit_timestamps) > 500:
        _edit_timestamps.clear()  # Simple cleanup
    return False


_reload_filter_cache()
_reload_bot_filter_cache()
