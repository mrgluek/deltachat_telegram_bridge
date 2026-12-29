"""Animated (.tgs) and video (.webm) Telegram stickers as animated WebP, at most MAX_BYTES each (2.43.0), and
an animated WebP from Delta Chat as a Telegram video sticker (.webm), at most MAX_BYTES too (2.45.0).

Delta Chat shows an animated WebP sent with viewtype Sticker as a moving sticker on every client (core does
not recode a Sticker message), which it does not for .tgs and .webm. Both the relayed stickers and the
sticker packs go through here, and so does the way back (video_sticker); the conversion itself is
sticker_worker.py in its own, confined process.

What runs how often (the load gate):
  - one converter process per sticker NOT in the cache, at most CONVERT_PARALLEL at once for the whole bot,
    with TIMEOUT seconds, its own memory and CPU limits and a lower CPU priority. Nothing on the event loop:
    the loop only waits for the child; file work is in worker threads.
  - one conversion per sticker id however many chats and packs ask at once (the others wait for it);
    the result is cached in data/cache/sticker-anim/, and so is a failure: a day for a sticker that cannot
    be converted, FAIL_TTL_TRANSIENT for a timeout or a fault of the machine.
  - a relayed sticker goes ahead of pack stickers in the queue and is not queued behind MAX_RELAY_WAITING
    other relayed ones. Its message waits for it at most RELAY_WAIT seconds, and not at all when another
    message of the same chat is already waiting behind it or that chat ran out of patience in the last
    CHAT_COOLDOWN seconds: then the sticker goes out as before and the conversion fills the cache.
  - the cache is swept at most once per SWEEP_INTERVAL: entries unused for CACHE_TTL, then the least
    recently used ones above CACHE_MAX_BYTES. No database or config read anywhere here.
  - a sticker sent from Delta Chat back to Telegram: one SHA-256 of the .webp and one file lookup.
  - an animated WebP from Delta Chat that did not come from Telegram: its chunk headers are read and bounded
    (bytes, size, frames, length) before anything is decoded or the converter starts; cached by the SHA-256
    of the file. A still WebP costs one header read. Any member of a bridged group can send any number of
    different files, so these conversions are held back: one at a time of the CONVERT_PARALLEL (the other
    slot stays for Telegram stickers and packs; on a one-CPU host it runs beside them), MAX_DC_WAITING running
    or queued, one for a Delta Chat chat at a time and DC_CHAT_BUDGET new ones in DC_CHAT_BUDGET_WINDOW
    seconds, and none is started for a chat that is crowded or cooling down.
  - failure markers are swept like the results: after FAIL_TTL, or above FAIL_MAX_FILES.
"""
import asyncio
import collections
import contextvars
import hashlib
import heapq
import importlib.util
import itertools
import logging
import os
import re
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from typing import Optional
from weakref import WeakKeyDictionary

import database
import sticker_worker

logger = logging.getLogger("tg_dc_bridge")

MAX_BYTES = 250 * 1024                     # an animated sticker, relayed or in a pack
MAX_OUTPUT_BYTES = 1024 * 1024             # nothing the converter writes is larger than this
CONVERT_PARALLEL = max(1, min(2, os.cpu_count() or 1))
TIMEOUT = 20.0                             # wall clock of one conversion (a real sticker takes about a second)
RELAY_WAIT = 5.0                           # a relayed message waits this long for its sticker, then goes out as before
CHAT_COOLDOWN = 60.0                       # ... and after that, this chat does not wait at all for this long
MAX_RELAY_WAITING = 8                      # relayed stickers being converted or queued
CACHE_VERSION = 1                          # part of the file name: bump when the ladder changes
CACHE_TTL = 30 * 86400
CACHE_MAX_BYTES = 200 * 1024 * 1024
FAIL_TTL = 86400
FAIL_TTL_TRANSIENT = 600
SWEEP_INTERVAL = 600
PRIORITY_RELAY, PRIORITY_DC, PRIORITY_PACK = 0, 1, 2
KINDS = {".tgs": "tgs", ".webm": "webm"}
VIDEO_KIND = "vsticker"                    # animated WebP -> .webm; its cache keys start with VIDEO_PREFIX
VIDEO_PREFIX = "dcv-"
MAX_DC_WAITING = 4                         # conversions for Delta Chat stickers running or queued, all chats
DC_CHAT_BUDGET = 6                         # new ones a Delta Chat chat may start ...
DC_CHAT_BUDGET_WINDOW = 600                # ... in this many seconds
FAIL_MAX_FILES = 2000
_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,96}")
_WORKER = sticker_worker.__file__

# (chat id, asyncio.Event set when another message of that chat waits), set by the handlers that serialise a chat
waiting_room = contextvars.ContextVar("sticker_waiting_room", default=None)
_slow_chats = {}                           # chat id -> monotonic time until which its messages do not wait
_dc_starts = {}                            # Delta Chat chat id -> when its last video conversions started
_broken = False                            # the converter cannot confine itself here: switched off for this run


def enabled() -> bool:
    """STICKER_ANIMATION=0 switches the conversion off; so does a missing renderer (then everything goes as before)."""
    if _broken or os.environ.get("STICKER_ANIMATION", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    return all(importlib.util.find_spec(m) is not None for m in ("rlottie_python", "imageio_ffmpeg"))


def rlottie_commit() -> Optional[str]:
    """The upstream commit build_rlottie.sh built the installed rlottie from, None for the library of the wheel."""
    spec = importlib.util.find_spec("rlottie_python")
    try:
        with open(os.path.join(os.path.dirname(spec.origin), "librlottie.commit"), encoding="ascii") as f:
            return f.read().strip() or None
    except (OSError, AttributeError, TypeError, ValueError):
        return None


_rlottie_noted = False


def _note_rlottie() -> None:
    """Once: say so when .tgs stickers are rendered by the old library of the wheel."""
    global _rlottie_noted
    if _rlottie_noted:
        return
    _rlottie_noted = True
    commit = rlottie_commit()
    if commit:
        logger.info(f"Stickers: rlottie built from Samsung/rlottie {commit[:10]}")
    else:
        logger.warning("Stickers: rlottie is the library of the rlottie-python wheel, which lacks upstream security fixes; "
                       "build_rlottie.sh replaces it (the converter is confined either way)")


def cache_root() -> str:
    db_dir = os.path.dirname(os.path.abspath(database.DB_PATH)) if database.DB_PATH != ":memory:" else tempfile.gettempdir()
    return os.path.join(db_dir, "cache", "sticker-anim")


# ---- the queue ------------------------------------------------------------------------------------------
class _Slots:
    """CONVERT_PARALLEL slots handed out by priority, then in order of arrival."""

    def __init__(self, size: int):
        self.free = size
        self.waiting = []          # (priority, seq, future); a future promoted to a better priority is in twice
        self.seq = itertools.count()

    async def acquire(self, priority: int, on_wait=None) -> None:
        if self.free > 0 and not self.waiting:
            self.free -= 1
            return
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self.waiting, (priority, next(self.seq), fut))
        if on_wait:
            on_wait(fut)
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.release()     # the slot was handed over just as we were cancelled
            raise

    def promote(self, fut) -> None:
        """A relayed message now needs what a pack had queued: move it up."""
        if not fut.done():
            heapq.heappush(self.waiting, (PRIORITY_RELAY, next(self.seq), fut))

    def release(self) -> None:
        while self.waiting:
            _, _, fut = heapq.heappop(self.waiting)
            if not fut.done():
                fut.set_result(None)
                return
        self.free += 1


class _State:
    def __init__(self):
        self.slots = _Slots(CONVERT_PARALLEL)
        self.inflight = {}         # key -> task
        self.waiters = {}          # task -> pack jobs waiting for it
        self.relay_jobs = 0        # unfinished conversions a relayed message asked for
        self.video_gate = _Slots(1)     # one conversion for a Delta Chat sticker at a time
        self.video_jobs = {}       # key -> the Delta Chat chat whose sticker is being converted


_states = WeakKeyDictionary()      # event loop -> _State


def _state() -> _State:
    loop = asyncio.get_running_loop()
    st = _states.get(loop)
    if st is None:
        st = _states[loop] = _State()
    return st


# ---- the cache ------------------------------------------------------------------------------------------
def _paths(key: str) -> tuple:
    base = os.path.join(cache_root(), f"{CACHE_VERSION}-{key}")
    return base + (".webm" if key.startswith(VIDEO_PREFIX) else ".webp"), base + ".fail"


def _lookup(key: str) -> tuple:
    """(cached file or None, how it failed recently: None, "bad" or "transient")."""
    good, bad = _paths(key)
    try:
        os.utime(good)             # also the "last used" of the sweep
        return good, None
    except OSError:
        pass
    try:
        with open(bad, "rb") as f:
            kind = "transient" if f.read(1) == b"t" else "bad"
        if time.time() - os.path.getmtime(bad) < (FAIL_TTL if kind == "bad" else FAIL_TTL_TRANSIENT):
            return None, kind
    except OSError:
        pass
    return None, None


def _digest(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            data = f.read(MAX_OUTPUT_BYTES + 1)
    except OSError:
        return None
    return hashlib.sha256(data).hexdigest() if len(data) <= MAX_OUTPUT_BYTES else None


def original_of(path: str) -> Optional[str]:
    """The .tgs or .webm a converted WebP was made from, or None. So that a sticker sent from Delta Chat back to
    Telegram (core keeps a sticker byte for byte) goes there as what it was. Blocking; run in a thread."""
    if os.path.splitext(path)[1].lower() != ".webp":
        return None
    digest = _digest(path)
    if digest is None:
        return None
    for ext in KINDS:
        original = os.path.join(cache_root(), f"orig-{digest}{ext}")
        try:
            os.utime(original)
            return original
        except OSError:
            pass
    return None


def _keep_original(webp: str, original: str, ext: str) -> None:
    digest = _digest(webp)
    if digest is not None:
        try:
            shutil.copyfile(original, os.path.join(cache_root(), f"orig-{digest}{ext}"))
        except OSError as e:
            logger.debug(f"Could not keep the original of a sticker: {e}")


_last_sweep = None
_sweep_lock = threading.Lock()


def sweep(force: bool = False) -> None:
    global _last_sweep
    with _sweep_lock:
        if not force and _last_sweep is not None and time.monotonic() - _last_sweep < SWEEP_INTERVAL:
            return
        _last_sweep = time.monotonic()
        files, markers = [], []
        try:
            for e in os.scandir(cache_root()):
                if e.name.startswith(".work-") and time.time() - e.stat(follow_symlinks=False).st_mtime > 3600:
                    shutil.rmtree(e.path, ignore_errors=True)      # left by a restart in the middle of a conversion
                elif e.is_file(follow_symlinks=False):
                    st = e.stat(follow_symlinks=False)
                    (markers if e.name.endswith(".fail") else files).append((st.st_mtime, st.st_size, e.path))
        except OSError:
            return
        # a marker weighs a byte, so they have an age and a number of their own
        now = time.time()
        for n, (mtime, _size, path) in enumerate(sorted(markers, reverse=True)):
            if n >= FAIL_MAX_FILES or now - mtime > FAIL_TTL:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        total = sum(f[1] for f in files)
        for mtime, size, path in sorted(files):
            if now - mtime > CACHE_TTL or total > CACHE_MAX_BYTES:
                try:
                    os.unlink(path)
                    total -= size
                except OSError:
                    pass


# ---- one conversion ---------------------------------------------------------------------------------
def _child_env(tmp: str) -> dict:
    """The converter gets no token, no database path, nothing of the bot's environment."""
    env = {"TMPDIR": tmp, "HOME": tmp, "LANG": "C.UTF-8", "MALLOC_ARENA_MAX": "2"}
    for name in ("PATH", "SYSTEMROOT", "IMAGEIO_FFMPEG_EXE"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    return env


def _kill(proc) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)      # the converter and its ffmpeg
    except (AttributeError, OSError):
        try:
            proc.kill()
        except OSError:
            pass


def _kill_leftovers(pgid: int) -> None:
    """Whatever the converter started and did not end (it cannot leave its process group)."""
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (AttributeError, OSError):
        pass                                     # nothing left, or a system without process groups


async def run_worker(kind: str, src: str, dst: str, max_bytes: int = MAX_BYTES) -> int:
    """The exit status of sticker_worker.py (-1: killed after TIMEOUT). The caller holds a slot. The converter
    can write only in the directory of `dst`."""
    tmp = os.path.dirname(os.path.abspath(dst))
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-I", "-B", _WORKER, kind, os.path.abspath(src), os.path.abspath(dst), str(int(max_bytes)),
        stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        cwd=tmp, env=_child_env(tmp), start_new_session=True)
    try:
        _, err = await asyncio.wait_for(proc.communicate(), timeout=TIMEOUT)
    except asyncio.TimeoutError:
        _kill(proc)
        await proc.wait()
        return -1
    except BaseException:
        _kill(proc)
        raise
    finally:
        _kill_leftovers(proc.pid)               # however it ended
    if proc.returncode != 0 and err:
        logger.info(f"Sticker converter: {err.decode('utf-8', 'replace').strip()[-200:]}")
    return proc.returncode


def _output(path: str, video: bool = False) -> Optional[bytes]:
    """What the converter wrote, if it is a plain WebP (or, for a video sticker, WebM) file of a sane size. The converter handles untrusted
    input, so its output directory is not trusted: a link to the database must not be read and sent."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= MAX_OUTPUT_BYTES:
            return None
        data = f.read(MAX_OUTPUT_BYTES)
    if video:
        return data if data[:4] == b"\x1aE\xdf\xa3" else None
    return data if data[:4] == b"RIFF" and data[8:12] == b"WEBP" else None


def _no_sandbox() -> None:
    global _broken
    if not _broken:
        _broken = True
        logger.warning("Animated stickers are switched off: the converter cannot confine itself on this system "
                       "(it needs a Linux kernel with Landlock and seccomp). Stickers go out as they are.")


def _copy(src: str, dst: str) -> None:
    shutil.copyfile(src, dst)


def _mark_failed(key: str, transient: bool) -> None:
    try:
        with open(_paths(key)[1], "w") as f:
            f.write("t" if transient else "b")
    except OSError:
        pass


def _store_result(data: bytes, key: str, original: str, ext: str) -> str:
    good, _ = _paths(key)
    partial = original + ".out"                    # beside the work directory's copy: same file system
    with open(partial, "wb") as f:
        f.write(data)
    os.replace(partial, good)
    if ext in KINDS:
        _keep_original(good, original, ext)
    return good


def _prepare(src: str, keep_copy: bool = True) -> str:
    root = cache_root()
    os.makedirs(root, exist_ok=True)
    work = tempfile.mkdtemp(prefix=".work-", dir=root)     # same file system: os.replace into the cache
    try:
        os.mkdir(os.path.join(work, "box"))                # all the converter may touch
        if keep_copy:
            shutil.copyfile(src, os.path.join(work, "in"))  # and a copy it cannot, for the way back to Telegram
        shutil.copyfile(src, os.path.join(work, "box", "in"))
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return work


async def _convert(kind: str, src: str, key: str, priority: int, ready: asyncio.Event) -> Optional[str]:
    """The task behind `convert`: owns a private copy of the source (once `ready` is set, the caller may delete
    its file)."""
    st = _state()
    task = asyncio.current_task()
    try:
        if kind == "tgs":
            _note_rlottie()
        video = kind == VIDEO_KIND
        work = await asyncio.to_thread(_prepare, src, not video)
    finally:
        ready.set()
    try:
        # a Delta Chat sticker passes its own gate first, and leaves the other shared slot to the rest; with a
        # single shared slot it runs beside it (two converters at most either way)
        shared = not video or CONVERT_PARALLEL > 1
        if video:
            await st.video_gate.acquire(0)
        try:
            if shared:
                await st.slots.acquire(getattr(task, "priority", priority), lambda fut: setattr(task, "slot", fut))
            try:
                out = os.path.join(work, "box", "out.webm" if video else "out.webp")
                started = time.monotonic()
                code = await run_worker(kind, os.path.join(work, "box", "in"), out)
            finally:
                if shared:
                    st.slots.release()
        finally:
            if video:
                st.video_gate.release()
        data = await asyncio.to_thread(_output, out, video) if code == 0 else None
        if data is not None:
            good = await asyncio.to_thread(_store_result, data, key, os.path.join(work, "in"), "." + kind)
            logger.debug(f"Sticker {key}: converted in {time.monotonic() - started:.1f} s")
            await asyncio.to_thread(sweep)
            return good
        if code == sticker_worker.EXIT_NO_SANDBOX:
            _no_sandbox()                          # nothing is wrong with the sticker: no marker
            return None
        permanent = code in (sticker_worker.EXIT_UNFIT, sticker_worker.EXIT_BAD)
        why = "timeout" if code == -1 else "does not fit" if code == sticker_worker.EXIT_UNFIT else "no usable output" if code == 0 else f"exit {code}"
        logger.info(f"Sticker {key}: not converted ({why})")
        await asyncio.to_thread(_mark_failed, key, not permanent)
        await asyncio.to_thread(sweep)             # failures alone must not pile up markers
        return None
    finally:
        await asyncio.shield(asyncio.to_thread(shutil.rmtree, work, True))


def _start(kind: str, src: str, key: str, priority: int) -> asyncio.Task:
    """The conversion of `key`: the running one if there is one."""
    st = _state()
    task = st.inflight.get(key)
    if task is None:
        ready = asyncio.Event()
        task = st.inflight[key] = asyncio.ensure_future(_convert(kind, src, key, priority, ready))
        task.ready, task.priority, task.slot, task.for_relay = ready, priority, None, False

        def done(t):
            st.waiters.pop(t, None)
            if t.for_relay:
                st.relay_jobs -= 1
            if st.inflight.get(key) is t:
                del st.inflight[key]
            t.cancelled() or t.exception()      # never "exception was never retrieved"
        task.add_done_callback(done)
    elif priority < task.priority:
        task.priority = priority
        if task.slot is not None:
            st.slots.promote(task.slot)
    return task


async def cached(key: str) -> tuple:
    """(cached file or None, None or how the sticker failed recently: "bad" or "transient")."""
    if not _KEY_RE.fullmatch(key):
        return None, "bad"
    return await asyncio.to_thread(_lookup, key)


async def convert(kind: str, src: str, key: str, priority: int = PRIORITY_PACK) -> Optional[str]:
    """The animated WebP (a file in the cache: copy it, do not move it) of the sticker file `src`, or None.
    `key` names the sticker (`ub-<document id>` / `bot-<file_unique_id>`). Waits for a slot as long as needed.
    For pack jobs: when the last one waiting is cancelled (the job failed or timed out), so is the conversion."""
    good, failed = await cached(key)
    if good or failed:
        return good
    st = _state()
    try:
        task = _start(kind, src, key, priority)
        st.waiters[task] = st.waiters.get(task, 0) + 1
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if st.waiters.get(task) == 1 and not task.for_relay:
                task.cancel()
            raise
        finally:
            if task in st.waiters:
                st.waiters[task] -= 1
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(f"Sticker {key}: conversion failed: {type(e).__name__}: {e}")
        return None


async def _wait_for_relay(task: asyncio.Task) -> bool:
    """Wait for a relayed sticker as long as it delays nobody else; True if the conversion finished."""
    await task.ready.wait()                        # the caller will delete its file
    if task.done():
        return True
    room = waiting_room.get()
    chat, crowded = room if room else (None, None)
    if (crowded is not None and crowded.is_set()) or time.monotonic() < _slow_chats.get(chat, 0):
        return False
    waiting = {task}
    crowd = asyncio.ensure_future(crowded.wait()) if crowded is not None else None
    if crowd is not None:
        waiting.add(crowd)
    try:
        finished, _ = await asyncio.wait(waiting, timeout=RELAY_WAIT, return_when=asyncio.FIRST_COMPLETED)
    finally:
        if crowd is not None:
            crowd.cancel()
    if task in finished:
        return True
    if not finished and chat is not None:          # ran out of patience (not: somebody queued up behind)
        now = time.monotonic()
        for other in [c for c, until in _slow_chats.items() if until <= now]:
            del _slow_chats[other]
        _slow_chats[chat] = now + CHAT_COOLDOWN
    return False


async def _relayed(kind: str, src: str, key: str) -> Optional[str]:
    """The cached result for a relayed message, converting if need be; None if it failed before, the queue is
    full, or it is not ready within the time a message may wait (the conversion then goes on for the next time)."""
    good, failed = await cached(key)
    if good or failed:
        return good
    st = _state()
    running = st.inflight.get(key)
    if (running is None or not running.for_relay) and st.relay_jobs >= MAX_RELAY_WAITING:
        logger.info(f"Sticker {key}: converter queue is full; sending the original")
        return None
    task = _start(kind, src, key, PRIORITY_RELAY)
    if not task.for_relay:
        task.for_relay = True      # finishes even if nobody waits any more: it fills the cache
        st.relay_jobs += 1
    if not await _wait_for_relay(task):
        logger.info(f"Sticker {key}: not ready, not holding the chat up; sending the original")
        return None
    return task.result()


# ---- an animated WebP from Delta Chat -------------------------------------------------------------------
def _video_held_back(st: _State, chat) -> str:
    """Why no conversion is started now for a sticker of this Delta Chat chat, "" if one may be."""
    room = waiting_room.get()
    relay_chat, crowded = room if room else (None, None)
    now = time.monotonic()
    if (crowded is not None and crowded.is_set()) or now < _slow_chats.get(relay_chat, 0):
        return "the chat is busy"
    if len(st.video_jobs) >= MAX_DC_WAITING:
        return "the converter queue is full"
    if chat in st.video_jobs.values():
        return "one of this chat is being converted"
    for other in [c for c, starts in _dc_starts.items() if starts[-1] <= now - DC_CHAT_BUDGET_WINDOW]:
        del _dc_starts[other]
    if sum(1 for t in _dc_starts.get(chat, ()) if t > now - DC_CHAT_BUDGET_WINDOW) >= DC_CHAT_BUDGET:
        return "the chat has used up its conversions"
    return ""


async def _relayed_video(src: str, key: str, chat) -> Optional[str]:
    """_relayed for a Delta Chat sticker, which is converted only if the message can wait for it and its chat
    has room: what is refused now is neither queued nor remembered."""
    good, failed = await cached(key)
    if good or failed:
        return good
    st = _state()
    task = st.inflight.get(key)
    if task is None:
        reason = _video_held_back(st, chat)     # no await from here to the start
        if reason:
            logger.info(f"Sticker {key}: not converted now ({reason})")
            return None
        _dc_starts.setdefault(chat, collections.deque(maxlen=DC_CHAT_BUDGET)).append(time.monotonic())
        st.video_jobs[key] = chat
        task = _start(VIDEO_KIND, src, key, PRIORITY_DC)
        task.add_done_callback(lambda _: st.video_jobs.pop(key, None))
    if not await _wait_for_relay(task):
        logger.info(f"Sticker {key}: not ready, not holding the chat up; sending the original")
        return None
    return task.result()

def _read_webp(path: str, limit: int = sticker_worker.WEBP_MAX_INPUT_BYTES + 1) -> tuple:
    """(the first `limit` bytes, webp_info of them); by default one more than the converter takes. Blocking;
    run in a thread."""
    try:
        with open(path, "rb") as f:
            data = f.read(limit)
    except OSError:
        return b"", None
    return data, sticker_worker.webp_info(data)


async def webp_header(path: str) -> Optional[tuple]:
    """(width, height, animated) from the first bytes of a WebP file, or None."""
    info = (await asyncio.to_thread(_read_webp, path, 30))[1]
    return info[:3] if info else None


async def video_sticker(src: str, chat=None) -> Optional[str]:
    """For an animated WebP sent in the Delta Chat chat `chat`: a Telegram video sticker (a .webm in the cache: read it, do
    not delete it), or None to send `src` as before. One over the bounds is refused from its headers, without
    decoding, and a conversion is held back as _video_held_back says. Never raises and never waits longer
    than RELAY_WAIT."""
    if not enabled():
        return None
    key = None
    try:
        data, info = await asyncio.to_thread(_read_webp, src)
        refusal = sticker_worker.webp_refusal(len(data), info)
        if refusal:
            logger.info(f"Sticker {os.path.basename(src)}: not converted ({refusal})")
            return None
        key = VIDEO_PREFIX + await asyncio.to_thread(lambda: hashlib.sha256(data).hexdigest())
        return await _relayed_video(src, key, chat)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(f"Sticker {key or os.path.basename(src)}: conversion failed: {type(e).__name__}: {e}")
        return None


async def relay_file(src: str, key: str) -> Optional[str]:
    """For a relayed sticker: a new temporary .webp file (the caller deletes it), or None to send `src` as it is.
    Never raises and never waits longer than RELAY_WAIT."""
    kind = KINDS.get(os.path.splitext(src)[1].lower())
    if not kind or not enabled():
        return None
    try:
        good = await _relayed(kind, src, key)
        if good:
            await asyncio.to_thread(original_of, good)          # keep the original as long as the sticker is used
        if not good:
            return None
        fd, out = tempfile.mkstemp(suffix=".webp")
        os.close(fd)
        try:
            await asyncio.to_thread(_copy, good, out)
        except BaseException:
            os.unlink(out)
            raise
        return out
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.warning(f"Sticker {key}: conversion failed: {type(e).__name__}: {e}")
        return None


async def shrink(data: bytes, max_bytes: int) -> Optional[bytes]:
    """An animated sticker of ours re-encoded to max_bytes, or as near as the ladder gets (for a pack over its
    size limit), or None. Waits for a slot like any pack sticker."""
    st = _state()
    await st.slots.acquire(PRIORITY_PACK)
    try:
        with tempfile.TemporaryDirectory(prefix="tgb-shrink-") as box:
            src, out = os.path.join(box, "in"), os.path.join(box, "out.webp")

            def write():
                with open(src, "wb") as f:
                    f.write(data)

            await asyncio.to_thread(write)
            code = await run_worker("webp", src, out, max_bytes)
            if code == sticker_worker.EXIT_NO_SANDBOX:
                _no_sandbox()
            small = await asyncio.to_thread(_output, out) if code == 0 else None
    finally:
        st.slots.release()
    if small is not None:
        await asyncio.to_thread(_remember_smaller, data, small)
    return small


def _remember_smaller(data: bytes, small: bytes) -> None:
    """The original of a sticker is also the original of its smaller version (a tap in a pack sends that one)."""
    for ext in KINDS:
        original = os.path.join(cache_root(), f"orig-{hashlib.sha256(data).hexdigest()}{ext}")
        if os.path.isfile(original):
            try:
                shutil.copyfile(original, os.path.join(cache_root(), f"orig-{hashlib.sha256(small).hexdigest()}{ext}"))
            except OSError:
                pass
            return
