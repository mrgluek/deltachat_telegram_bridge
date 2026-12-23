"""Animated (.tgs) and video (.webm) Telegram stickers as animated WebP, at most MAX_BYTES each (2.43.0).

Delta Chat shows an animated WebP sent with viewtype Sticker as a moving sticker on every client (core does
not recode a Sticker message), which it does not for .tgs and .webm. Both the relayed stickers and the
sticker packs go through here; the conversion itself is sticker_worker.py in its own process.

What runs how often (the load gate):
  - one converter process per sticker NOT in the cache, at most CONVERT_PARALLEL at once for the whole bot,
    with TIMEOUT seconds, its own memory and CPU limits and a lower CPU priority. Nothing on the event loop:
    the loop only waits for the child; file work is in worker threads.
  - one conversion per sticker id however many chats and packs ask at once (the others wait for it);
    the result is cached in data/cache/sticker-anim/, and so is a failure (FAIL_TTL), so a sticker that
    cannot be converted costs one attempt a day, not one per message.
  - a relayed sticker goes ahead of pack stickers in the queue, waits at most RELAY_WAIT seconds, and is not
    queued at all behind MAX_RELAY_WAITING others: then it goes out as before (the conversion that was
    started still finishes and fills the cache).
  - the cache is swept at most once per SWEEP_INTERVAL: entries unused for CACHE_TTL, then the least
    recently used ones above CACHE_MAX_BYTES. No database or config read anywhere here.
"""
import asyncio
import heapq
import importlib.util
import itertools
import logging
import os
import re
import shutil
import signal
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
CONVERT_PARALLEL = max(1, min(2, os.cpu_count() or 1))
TIMEOUT = 45.0                             # wall clock of one conversion
RELAY_WAIT = 20.0                          # a relayed message waits this long for its sticker, then goes out as before
MAX_RELAY_WAITING = 8                      # relayed stickers waiting for a slot
CACHE_VERSION = 1                          # part of the file name: bump when the ladder changes
CACHE_TTL = 30 * 86400
CACHE_MAX_BYTES = 200 * 1024 * 1024
FAIL_TTL = 86400
SWEEP_INTERVAL = 600
PRIORITY_RELAY, PRIORITY_PACK = 0, 1
KINDS = {".tgs": "tgs", ".webm": "webm"}
_KEY_RE = re.compile(r"[A-Za-z0-9_-]{1,96}")
_WORKER = sticker_worker.__file__


def enabled() -> bool:
    """STICKER_ANIMATION=0 switches the conversion off; so does a missing renderer (then everything goes as before)."""
    if os.environ.get("STICKER_ANIMATION", "1").strip().lower() in ("0", "false", "no", "off"):
        return False
    return all(importlib.util.find_spec(m) is not None for m in ("rlottie_python", "imageio_ffmpeg"))


def cache_root() -> str:
    db_dir = os.path.dirname(os.path.abspath(database.DB_PATH)) if database.DB_PATH != ":memory:" else tempfile.gettempdir()
    return os.path.join(db_dir, "cache", "sticker-anim")


# ---- the queue ------------------------------------------------------------------------------------------
class _Slots:
    """CONVERT_PARALLEL slots handed out by priority, then in order of arrival."""

    def __init__(self, size: int):
        self.free = size
        self.waiting = []          # (priority, seq, future)
        self.seq = itertools.count()

    async def acquire(self, priority: int) -> None:
        if self.free > 0 and not self.waiting:
            self.free -= 1
            return
        fut = asyncio.get_running_loop().create_future()
        heapq.heappush(self.waiting, (priority, next(self.seq), fut))
        try:
            await fut
        except asyncio.CancelledError:
            if fut.done() and not fut.cancelled():
                self.release()     # the slot was handed over just as we were cancelled
            raise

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
        self.relay_waiting = 0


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
    return base + ".webp", base + ".fail"


def _lookup(key: str) -> tuple:
    """(cached file or None, True if it failed recently)."""
    good, bad = _paths(key)
    try:
        os.utime(good)             # also the "last used" of the sweep
        return good, False
    except OSError:
        pass
    try:
        return None, time.time() - os.path.getmtime(bad) < FAIL_TTL
    except OSError:
        return None, False


_last_sweep = None
_sweep_lock = threading.Lock()


def sweep(force: bool = False) -> None:
    global _last_sweep
    with _sweep_lock:
        if not force and _last_sweep is not None and time.monotonic() - _last_sweep < SWEEP_INTERVAL:
            return
        _last_sweep = time.monotonic()
        files = []
        try:
            for e in os.scandir(cache_root()):
                if e.name.startswith(".work-") and time.time() - e.stat(follow_symlinks=False).st_mtime > 3600:
                    shutil.rmtree(e.path, ignore_errors=True)      # left by a restart in the middle of a conversion
                elif e.is_file(follow_symlinks=False):
                    st = e.stat(follow_symlinks=False)
                    files.append((st.st_mtime, st.st_size, e.path))
        except OSError:
            return
        now, total = time.time(), sum(f[1] for f in files)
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
    env = {"TMPDIR": tmp, "HOME": tmp, "LANG": "C.UTF-8"}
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


async def run_worker(kind: str, src: str, dst: str, max_bytes: int = MAX_BYTES) -> int:
    """The exit status of sticker_worker.py (-1: killed after TIMEOUT). The caller holds a slot."""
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
    if proc.returncode != 0 and err:
        logger.info(f"Sticker converter: {err.decode('utf-8', 'replace').strip()[-200:]}")
    return proc.returncode


def _copy(src: str, dst: str) -> None:
    shutil.copyfile(src, dst)


def _mark_failed(key: str) -> None:
    try:
        with open(_paths(key)[1], "w"):
            pass
    except OSError:
        pass


async def _convert(kind: str, src: str, key: str, priority: int) -> Optional[str]:
    """The task behind `convert`: owns a private copy of the source, so the caller may delete its file."""
    st = _state()
    work = await asyncio.to_thread(_prepare, src)
    try:
        await st.slots.acquire(priority)
        try:
            out = os.path.join(work, "out.webp")
            started = time.monotonic()
            code = await run_worker(kind, os.path.join(work, "in"), out)
        finally:
            st.slots.release()
        good, _ = _paths(key)
        if code == 0:
            await asyncio.to_thread(os.replace, out, good)
            logger.debug(f"Sticker {key}: converted in {time.monotonic() - started:.1f} s")
            await asyncio.to_thread(sweep)
            return good
        logger.info(f"Sticker {key}: not converted ({'timeout' if code == -1 else 'does not fit' if code == sticker_worker.EXIT_UNFIT else f'exit {code}'})")
        await asyncio.to_thread(_mark_failed, key)
        return None
    finally:
        await asyncio.shield(asyncio.to_thread(shutil.rmtree, work, True))


def _prepare(src: str) -> str:
    root = cache_root()
    os.makedirs(root, exist_ok=True)
    work = tempfile.mkdtemp(prefix=".work-", dir=root)     # same file system: os.replace into the cache
    try:
        shutil.copyfile(src, os.path.join(work, "in"))
    except BaseException:
        shutil.rmtree(work, ignore_errors=True)
        raise
    return work


def _start(kind: str, src: str, key: str, priority: int) -> asyncio.Task:
    """The conversion of `key`: the running one if there is one."""
    st = _state()
    task = st.inflight.get(key)
    if task is None:
        task = st.inflight[key] = asyncio.ensure_future(_convert(kind, src, key, priority))

        def done(t):
            st.waiters.pop(t, None)
            if st.inflight.get(key) is t:
                del st.inflight[key]
            t.cancelled() or t.exception()      # never "exception was never retrieved"
        task.add_done_callback(done)
    return task


async def cached(key: str) -> tuple:
    """(cached file or None, True if the sticker failed recently and is not worth another try)."""
    if not _KEY_RE.fullmatch(key):
        return None, True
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
            if st.waiters.get(task) == 1 and not getattr(task, "for_relay", False):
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


async def relay_file(src: str, key: str) -> Optional[str]:
    """For a relayed sticker: a new temporary .webp file (the caller deletes it), or None to send `src` as it is.
    Never raises and never waits longer than RELAY_WAIT."""
    kind = KINDS.get(os.path.splitext(src)[1].lower())
    if not kind or not enabled():
        return None
    try:
        good, failed = await cached(key)
        if failed:
            return None
        if not good:
            st = _state()
            if key not in st.inflight and st.relay_waiting >= MAX_RELAY_WAITING:
                logger.info(f"Sticker {key}: converter queue is full; sending the original")
                return None
            st.relay_waiting += 1
            try:
                task = _start(kind, src, key, PRIORITY_RELAY)
                task.for_relay = True      # finishes even if nobody waits any more: it fills the cache
                good = await asyncio.wait_for(asyncio.shield(task), timeout=RELAY_WAIT)
            except asyncio.TimeoutError:
                logger.info(f"Sticker {key}: not ready in {RELAY_WAIT:.0f} s; sending the original")
                return None
            finally:
                st.relay_waiting -= 1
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
        with tempfile.TemporaryDirectory(prefix="tgb-shrink-") as work:
            src, out = os.path.join(work, "in"), os.path.join(work, "out.webp")

            def write():
                with open(src, "wb") as f:
                    f.write(data)

            def read():
                with open(out, "rb") as f:
                    return f.read()

            await asyncio.to_thread(write)
            code = await run_worker("webp", src, out, max_bytes)
            return await asyncio.to_thread(read) if code == 0 else None
    finally:
        st.slots.release()
