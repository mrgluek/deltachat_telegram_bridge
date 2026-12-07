"""A Telegram sticker pack link in Delta Chat becomes a WebXDC sticker app (new in 2.41.0).

A Delta Chat message that is nothing but `t.me/addstickers/<name>` makes the bridge fetch the whole
set through the userbot, download every sticker and send back one .xdc named after the set title.
The app shows the stickers as a numbered grid: a tap zooms, a long tap sends the sticker to a chat
(`webxdc.sendToChat`).

What runs how often (the load gate; production is a handful of users, a pack is up to 120 stickers):
  - per request: one regex, one per-contact rate-limit check (3 per 10 minutes; owner and sub-admins
    are exempt) and, on a cache hit, nothing else (a hit is revalidated against Telegram at most once
    per SET_VERIFY_TTL with `GetStickerSetRequest(hash=...)`, which answers "not modified").
  - per cache miss (one job per set name, concurrent requests for the same set share it): one
    GetStickerSet call, then ONE download per sticker (never one per requester), at most
    DOWNLOAD_CONCURRENCY at the same time across all jobs (a semaphore), at most MAX_PARALLEL_JOBS
    jobs running and MAX_QUEUED_JOBS waiting; strangers share MAX_BUILDS_PER_HOUR builds an hour.
    Image processing and zipping run in one worker thread per job, not on the event loop. No database
    or config read happens anywhere in the per-sticker path.
  - the cache is a directory per set (cache/stickers/<name>/<hash>/), swept when a job starts: entries
    unused for CACHE_TTL are deleted, and the total is capped at CACHE_MAX_BYTES.

Animated (.tgs) and video (.webm) stickers are not rendered (that would need a Lottie player in
every pack); they are included as the static preview Telegram stores for them, and the user is told.
"""
import asyncio
import collections
import io
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
import unicodedata
import zipfile

import imaging
from dataclasses import dataclass, field
from typing import List, Optional
from weakref import WeakKeyDictionary

logger = logging.getLogger("tg_dc_bridge")

# ---- limits ---------------------------------------------------------------------------------------
MAX_STICKERS = 200                 # Telegram sets hold 120 (static) or 200 (custom emoji) at most
DOWNLOAD_CONCURRENCY = 3           # downloads at the same time, all jobs and all channel relays together (rpc_proxy's semaphore)
MAX_PARALLEL_JOBS = 2              # packs being built at the same time
MAX_QUEUED_JOBS = 10               # packs being built or waiting; more are refused
PER_USER_REQUESTS = 3              # per contact ...
PER_USER_WINDOW = 600              # ... in this many seconds
MAX_BUILDS_PER_HOUR = 20           # cache-miss builds strangers share (the owner and sub-admins are exempt)
SET_VERIFY_TTL = 600               # a cached pack is revalidated with Telegram at most this often
APP_FORMAT = 2                     # bump when the generated app changes; a cache entry of another format is a miss
                                   # (1 = 2.41.0, no webxdc.js; 2 = 2.41.1)
CACHE_TTL = 3 * 86400              # an unused cache entry is deleted after this (the minimum promised is 24 h)
CACHE_MAX_BYTES = 300 * 1024 * 1024
STICKER_MAX_BYTES = 1024 * 1024    # a single downloaded sticker (Telegram's own limit is 512 KB)
# Longer than the userbot's flood_sleep_threshold (60 s): Telethon sleeps through a FloodWait up to that
# long inside the call, and a shorter timeout would cancel it and start the next sticker into the same wait.
DOWNLOAD_TIMEOUT = 90.0
SET_TIMEOUT = 75.0
MAX_TIMEOUTS = 4                   # a job that sees this many timeouts gives up: Telegram is not answering
MAX_SIDE = 2048                    # longest side of a sticker image accepted
MAX_LOOKUPS_PER_HOUR = 60          # GetStickerSet calls strangers share (not counting cache hits)
NEGATIVE_TTL = 600                 # a set that does not exist is not asked for again for this long
MAX_WAITERS = 5                    # requests that may wait on one job (each one sends status messages)
JOB_TIMEOUT = 1200.0
ICON_SIZE = 128
SHRINK_DIM = 256                   # when the package is too big the stickers are re-encoded to this size
XDC_OVERHEAD = 128 * 1024          # html, js, css, icon, manifest

STICKER_LINK_RE = re.compile(r'(?:https?://)?(?:www\.)?(?:t|telegram)\.me/addstickers/([A-Za-z0-9_]{1,64})/?', re.IGNORECASE | re.ASCII)


class StickerPackError(Exception):
    """A failure the user is told about; the message is plain text for the chat."""


def parse_sticker_set_link(text: Optional[str]) -> Optional[str]:
    """The set name if the WHOLE message is a sticker pack link (nothing before or after), else None."""
    if not text:
        return None
    m = STICKER_LINK_RE.fullmatch(text.strip())
    return m.group(1) if m else None


# ---- per-user and global admission ----------------------------------------------------------------
_user_requests = {}
_user_lock = threading.Lock()
_builds = collections.deque()
_builds_lock = threading.Lock()


def allow_user_request(contact_id) -> bool:
    now = time.monotonic()
    with _user_lock:
        for sender, times in list(_user_requests.items()):
            while times and now - times[0] >= PER_USER_WINDOW:
                times.popleft()
            if not times:
                del _user_requests[sender]
        times = _user_requests.setdefault(contact_id, collections.deque())
        if len(times) >= PER_USER_REQUESTS:
            return False
        times.append(now)
        return True


_lookups = collections.deque()
_missing = {}   # set key -> monotonic time it was found not to exist


def _allow_lookup() -> bool:
    now = time.monotonic()
    with _builds_lock:
        while _lookups and now - _lookups[0] >= 3600:
            _lookups.popleft()
        if len(_lookups) >= MAX_LOOKUPS_PER_HOUR:
            return False
        _lookups.append(now)
        return True


def _allow_build() -> bool:
    now = time.monotonic()
    with _builds_lock:
        while _builds and now - _builds[0] >= 3600:
            _builds.popleft()
        if len(_builds) >= MAX_BUILDS_PER_HOUR:
            return False
        _builds.append(now)
        return True


# ---- text helpers ---------------------------------------------------------------------------------
def clean_title(title: str, fallback: str = "Stickers", limit: int = 80) -> str:
    """A Telegram-supplied title as plain text: no control or bidi/format characters, one line."""
    s = unicodedata.normalize("NFKC", str(title or ""))
    s = "".join(" " if unicodedata.category(c) in ("Cc", "Zl", "Zp") else c for c in s if unicodedata.category(c) != "Cf")
    s = re.sub(r"\s+", " ", s).strip()
    return s[:limit].strip() or fallback


def safe_filename(title: str, fallback: str) -> str:
    """A file name for the .xdc: letters, digits, spaces and a few marks of the title, nothing else."""
    s = clean_title(title, fallback, 60)
    s = re.sub(r"[^\w\-() ]", "_", s)
    s = re.sub(r"_+", "_", s).strip(" ._") or fallback
    while len(s.encode("utf-8")) > 120:
        s = s[:-1]
    return (s.strip(" ._") or fallback) + ".xdc"


# ---- the app --------------------------------------------------------------------------------------
_INDEX_HTML = """<!DOCTYPE html>
<html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Stickers</title><link rel="stylesheet" href="style.css"></head>
<body><header><h1 id="h"></h1><p id="sub"></p><p id="hint"></p></header>
<main id="grid"></main><div id="zoom" hidden><img id="big" alt=""><span id="zn"></span></div><div id="toast" hidden></div>
<footer id="ft">Stickers bridged at @@BRIDGED_AT@@ by <a href="https://git.gluek.info/gluek/deltachat_telegram_bridge" target="_blank" rel="noopener noreferrer">Delta Chat Telegram Bridge</a>.</footer>
<script src="webxdc.js"></script><script src="data.js"></script><script src="app.js"></script></body></html>
"""

_STYLE_CSS = """:root{color-scheme:light dark;--bg:#fff;--fg:#1c1c1e;--mut:#6b6b70;--cell:#f1f1f4;--bd:#d9d9de}
@media (prefers-color-scheme:dark){:root{--bg:#17171a;--fg:#f2f2f4;--mut:#9a9aa2;--cell:#26262b;--bd:#3a3a41}}
*{box-sizing:border-box;-webkit-touch-callout:none;-webkit-user-select:none;user-select:none}
body{margin:0;background:var(--bg);color:var(--fg);font:15px/1.4 system-ui,sans-serif}
header{padding:14px 14px 4px}h1{margin:0;font-size:20px}#sub{margin:2px 0 0;font-weight:600;overflow-wrap:anywhere}
#ft{padding:0 14px 18px;font-size:12px;text-align:center;color:var(--mut)}#ft a{color:#2481cc;text-decoration:none}
#hint{margin:6px 0 0;color:var(--mut);font-size:13px}
main{display:grid;grid-template-columns:repeat(auto-fill,minmax(84px,1fr));gap:8px;padding:12px 14px 24px}
.c{position:relative;aspect-ratio:1;background:var(--cell);border:1px solid var(--bd);border-radius:12px;padding:6px;touch-action:pan-y;cursor:pointer}
.c img{width:100%;height:100%;object-fit:contain;pointer-events:none}
.c b{position:absolute;left:5px;top:3px;font-size:11px;color:var(--mut);font-weight:600}
.c.on{outline:3px solid #2481cc}
#zoom{position:fixed;inset:0;background:rgba(0,0,0,.72);display:flex;flex-direction:column;align-items:center;justify-content:center;z-index:5}
#zoom[hidden],#toast[hidden]{display:none}#big{max-width:88vw;max-height:78vh;object-fit:contain}
#zn{color:#fff;margin-top:8px;font-size:13px;opacity:.8}
#toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:#222;color:#fff;padding:8px 14px;border-radius:18px;font-size:13px;z-index:6}
"""

_APP_JS = """(function(){
var L=(navigator.language||'en').toLowerCase().indexOf('ru')===0?'ru':'en';
var T={ru:{h:'Стикерпак',hint:'Тапните по иконке чтобы увеличить предпросмотр. Долгий тап, чтобы отправить в чат.',sent:'Отправляю…',nosend:'Это приложение не умеет отправлять в чат',fail:'Не удалось отправить',close:'Нажмите, чтобы закрыть'},
en:{h:'Sticker pack',hint:'Tap an icon to enlarge the preview. Long tap to send it to a chat.',sent:'Sending…',nosend:'This app cannot send to a chat',fail:'Could not send',close:'Tap to close'}}[L];
var P=window.PACK,$=function(i){return document.getElementById(i)};
$('h').textContent=T.h;$('sub').textContent=P.title;$('hint').textContent=T.hint;document.title=P.title;
var grid=$('grid'),zoom=$('zoom'),big=$('big'),toast=$('toast'),tt=null;
function say(s){toast.textContent=s;toast.hidden=false;clearTimeout(tt);tt=setTimeout(function(){toast.hidden=true},2200)}
function send(s){
 if(!window.webxdc||!window.webxdc.sendToChat){say(T.nosend);return}
 say(T.sent);
 fetch(s.f).then(function(r){return r.blob()}).then(function(b){return new Promise(function(ok,no){var fr=new FileReader();fr.onload=function(){ok(String(fr.result).split(',')[1])};fr.onerror=no;fr.readAsDataURL(b)})})
 .then(function(b64){return window.webxdc.sendToChat({file:{name:'sticker.'+s.x,base64:b64}})}).catch(function(){say(T.fail)});
}
function press(el,s,onTap){
 var timer=null,long=false,x=0,y=0;
 function stop(){clearTimeout(timer);timer=null}
 el.addEventListener('pointerdown',function(e){long=false;x=e.clientX;y=e.clientY;stop();timer=setTimeout(function(){long=true;timer=null;el.classList.add('on');send(s)},450)});
 el.addEventListener('pointermove',function(e){if(timer&&(Math.abs(e.clientX-x)>10||Math.abs(e.clientY-y)>10))stop()});
 ['pointerup','pointercancel','pointerleave'].forEach(function(n){el.addEventListener(n,function(){stop();setTimeout(function(){el.classList.remove('on')},250)})});
 el.addEventListener('contextmenu',function(e){e.preventDefault()});
 el.addEventListener('click',function(e){if(long){long=false;e.stopPropagation();return}onTap()});
}
P.items.forEach(function(s,i){
 var c=document.createElement('div');c.className='c';
 var im=document.createElement('img');im.loading='lazy';im.decoding='async';im.src=s.f;im.alt=s.e||'';im.draggable=false;
 var n=document.createElement('b');n.textContent=String(i+1);
 c.appendChild(im);c.appendChild(n);grid.appendChild(c);
 press(c,s,function(){big.src=s.f;$('zn').textContent='#'+(i+1)+'  ·  '+T.close;zoom.hidden=false;zoom.onclick=function(){zoom.hidden=true}});
});
})();
"""


def _data_js(title: str, items: list) -> str:
    """data.js: the pack as a JSON literal; `<` and the JS line separators are escaped."""
    payload = json.dumps({"title": title, "items": items}, ensure_ascii=False)
    payload = payload.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")
    return "window.PACK=" + payload + ";\n"


# ---- image work (runs in a worker thread) ----------------------------------------------------------
@dataclass
class _Item:
    data: bytes
    ext: str
    emoji: str = ""


def _normalise(data: bytes) -> Optional[_Item]:
    """Check that the bytes are a still image Pillow can read; return it as webp or png, else None."""
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            imaging.check_pixels(im)
            if max(im.size) > MAX_SIDE:
                return None
            fmt = (im.format or "").upper()
            im.load()
            if fmt == "WEBP" and not getattr(im, "is_animated", False):
                return _Item(data, "webp")
            if fmt == "PNG":
                return _Item(data, "png")
            out = io.BytesIO()
            im.convert("RGBA").save(out, format="WEBP", quality=85)   # a thumbnail (jpeg) or an odd format
            return _Item(out.getvalue(), "webp")
    except Exception:
        return None


def _shrink(item: _Item) -> _Item:
    try:
        from PIL import Image
        with Image.open(io.BytesIO(item.data)) as im:
            im = im.convert("RGBA")
            im.thumbnail((SHRINK_DIM, SHRINK_DIM), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            im.save(out, format="WEBP", quality=50)
            return _Item(out.getvalue(), "webp", item.emoji)
    except Exception:
        return item


def _icon(item: _Item) -> Optional[bytes]:
    try:
        from PIL import Image
        with Image.open(io.BytesIO(item.data)) as im:
            im = im.convert("RGBA")
            im.thumbnail((ICON_SIZE, ICON_SIZE), Image.Resampling.LANCZOS)   # before any canvas: a 1 x 30000 image must stay small
            sq = Image.new("RGBA", (ICON_SIZE, ICON_SIZE), (0, 0, 0, 0))
            sq.paste(im, ((ICON_SIZE - im.width) // 2, (ICON_SIZE - im.height) // 2))
            out = io.BytesIO()
            sq.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except Exception:
        return None


def _write_xdc(path: str, title: str, items: List[_Item], icon_src: Optional[_Item] = None) -> int:
    from formatting import _clean_toml_string
    entries = [{"f": f"s/{i + 1}.{it.ext}", "x": it.ext, "e": it.emoji} for i, it in enumerate(items)]
    icon = (_icon(icon_src) if icon_src else None) or (_icon(items[0]) if items else None)   # the set's own thumbnail, else the first sticker
    manifest = f'name = "{_clean_toml_string(title[:80])}"\n' + ('icon = "icon.png"\n' if icon else "")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        # the build time is fixed text (UTC, minute precision), the same form as the post apps' footer
        bridged_at = time.strftime("%Y-%m-%d %H:%M GMT", time.gmtime())
        zf.writestr("index.html", _INDEX_HTML.replace("@@BRIDGED_AT@@", bridged_at))
        zf.writestr("style.css", _STYLE_CSS)
        zf.writestr("app.js", _APP_JS)
        zf.writestr("data.js", _data_js(title, entries))
        zf.writestr("manifest.toml", manifest)
        if icon:
            zf.writestr("icon.png", icon)
        for e, it in zip(entries, items):
            zf.writestr(zipfile.ZipInfo(e["f"], (2026, 1, 1, 0, 0, 0)), it.data, compress_type=zipfile.ZIP_STORED)
    return os.path.getsize(path)


def _build_package(path: str, title: str, items: List[_Item], limit: int, icon_src: Optional[_Item] = None) -> tuple:
    """Write the .xdc. Returns (kept item count, notes). Over the limit the stickers are re-encoded
    smaller first, then the last ones are dropped."""
    notes = []
    total = sum(len(i.data) for i in items) + XDC_OVERHEAD
    if total > limit:
        items = [_shrink(i) for i in items]
        notes.append(("shrunk", SHRINK_DIM))
        total = sum(len(i.data) for i in items) + XDC_OVERHEAD
        kept = len(items)
        while kept > 1 and total > limit:
            kept -= 1
            total -= len(items[kept].data)
        if kept < len(items):
            notes.append(("dropped", len(items) - kept))
            items = items[:kept]
    size = _write_xdc(path, title, items, icon_src)
    while size > limit and len(items) > 1:       # the estimate above ignores zip headers: trim once more
        drop = max(1, len(items) // 20)
        items = items[:-drop]
        notes = [n for n in notes if n[0] != "dropped"] + [("dropped", -1)]
        size = _write_xdc(path, title, items, icon_src)
    if size > limit:
        raise StickerPackError(f"The sticker app is {size // 1024 // 1024} MB, over the {limit // 1024 // 1024} MB attachment limit.")
    return len(items), notes


# ---- the cache ------------------------------------------------------------------------------------
@dataclass
class PackResult:
    path: str
    title: str
    name: str
    count: int                     # stickers in the app
    total: int                     # stickers in the set
    hash: int = 0
    notes: list = field(default_factory=list)   # [("shrunk", 256), ("dropped", n), ("previews", n), ("failed", n), ("truncated", n)]
    from_cache: bool = False


_verified = {}   # set key -> monotonic time of the last check against Telegram


def _entry_dir(root: str, key: str) -> str:
    return os.path.join(root, key)


def _read_cache(root: str, key: str) -> Optional[PackResult]:
    try:
        with open(os.path.join(_entry_dir(root, key), "meta.json"), "r", encoding="utf-8") as f:
            meta = json.load(f)
        if meta.get("app_format") != APP_FORMAT:   # built by an older app template (or no marker): rebuild
            return None
        path = os.path.join(_entry_dir(root, key), str(meta["dir"]), str(meta["file"]))
        # meta.json is data on disk: the file it names must be a regular file inside the cache
        real_root = os.path.realpath(root)
        if os.path.islink(path) or not os.path.realpath(path).startswith(real_root + os.sep) or not os.path.isfile(path):
            return None
        return PackResult(path=path, title=meta["title"], name=meta["name"], count=int(meta["count"]), total=int(meta["total"]),
                          hash=int(meta["hash"]), notes=[tuple(n) for n in meta.get("notes", [])], from_cache=True)
    except (OSError, ValueError, KeyError, TypeError):
        return None


def _touch(res: PackResult) -> None:
    try:
        os.utime(os.path.dirname(res.path))
    except OSError:
        pass


_evict_lock = threading.Lock()


def _evict_cache(root: str, keep: Optional[str] = None) -> None:
    with _evict_lock:      # two jobs sweeping at once would delete under each other's scandir
        _evict_cache_locked(root, keep)


def _evict_cache_locked(root: str, keep: Optional[str] = None) -> None:
    """Delete hash directories unused for CACHE_TTL, then the least recently used ones until the
    cache fits CACHE_MAX_BYTES. `keep` (a hash directory) is never deleted."""
    try:
        dirs = []
        for key in os.scandir(root):
            if not key.is_dir(follow_symlinks=False):
                continue
            for h in os.scandir(key.path):
                if h.is_dir(follow_symlinks=False):
                    size = sum(e.stat().st_size for e in os.scandir(h.path) if e.is_file(follow_symlinks=False))
                    dirs.append((h.stat().st_mtime, size, h.path))
    except OSError:
        return
    keep = os.path.abspath(keep) if keep else None
    now = time.time()
    total = sum(d[1] for d in dirs)
    for mtime, size, path in sorted(dirs):
        if keep and os.path.abspath(path) == keep:
            continue
        if now - mtime > CACHE_TTL or total > CACHE_MAX_BYTES:
            shutil.rmtree(path, ignore_errors=True)
            total -= size


def _store(root: str, key: str, res: PackResult, built_path: str, meta_hash: Optional[int] = None) -> PackResult:
    """Move a freshly built .xdc into its cache slot and write meta.json."""
    hdir = re.sub(r"[^0-9A-Za-z_-]", "_", str(res.hash))
    fname = safe_filename(res.title, key)
    dest_dir = os.path.join(_entry_dir(root, key), hdir)
    os.makedirs(dest_dir, exist_ok=True)
    dest = os.path.join(dest_dir, fname)
    os.replace(built_path, dest)
    meta = {"hash": res.hash if meta_hash is None else meta_hash, "title": res.title, "name": res.name, "count": res.count, "total": res.total,
            "notes": res.notes, "dir": hdir, "file": fname, "app_format": APP_FORMAT}
    tmp = os.path.join(_entry_dir(root, key), "meta.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(meta, f)
    os.replace(tmp, os.path.join(_entry_dir(root, key), "meta.json"))
    res.path = dest
    return res


# ---- jobs -----------------------------------------------------------------------------------------
class Job:
    def __init__(self, key: str):
        self.key = key
        self.done = 0
        self.total = 0
        self.task: Optional[asyncio.Task] = None
        self.privileged = False
        self.waiters = 0
        self.timeouts = 0


_inflight = {}   # set key -> Job
_loop_state = WeakKeyDictionary()   # loop -> (job semaphore, download semaphore)


def _semaphores():
    loop = asyncio.get_running_loop()
    st = _loop_state.get(loop)
    if st is None:
        import rpc_proxy
        # the userbot's download semaphore: channel relays and sticker packs share one budget on the one session
        st = (asyncio.Semaphore(MAX_PARALLEL_JOBS), rpc_proxy._get_download_semaphore())
        _loop_state[loop] = st
    return st


async def _download_set_thumb(client, name: str, sset, sem: asyncio.Semaphore) -> Optional[_Item]:
    """The set's own thumbnail (the one Telegram shows in its sticker list) as a still image, or None.
    One extra download per build. Only static sets: the thumbnail of an animated or video set is a .tgs or
    .webm, not a still, so those packs use their first sticker's preview as before. Any failure is None."""
    version = getattr(sset, "thumb_version", None)
    if not version or getattr(sset, "animated", False) or getattr(sset, "videos", False):
        return None
    try:
        from telethon.tl.types import InputStickerSetShortName, InputStickerSetThumb
        loc = InputStickerSetThumb(stickerset=InputStickerSetShortName(name), thumb_version=version)
        async with sem:
            data = await asyncio.wait_for(client.download_file(loc, file=bytes, dc_id=getattr(sset, "thumb_dc_id", None)), timeout=DOWNLOAD_TIMEOUT)
        if not data or len(data) > STICKER_MAX_BYTES:
            return None
        return await asyncio.to_thread(_normalise, bytes(data))     # the same pixel and side limits as a sticker
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.info(f"Sticker set thumbnail failed for {name}: {type(e).__name__}")
        return None


def _kind(doc) -> str:
    mime = (getattr(doc, "mime_type", "") or "").lower()
    if mime == "application/x-tgsticker":
        return "animated"
    if mime == "video/webm":
        return "video"
    return "static"


def _emoji_of(doc) -> str:
    for a in getattr(doc, "attributes", None) or []:
        alt = getattr(a, "alt", None)
        if alt:
            return clean_title(alt, "", 8)
    return ""


def _is_flood(e: Exception) -> Optional[int]:
    if type(e).__name__.startswith("FloodWait"):
        return int(getattr(e, "seconds", 0) or 0)
    return None


def _read_download(path) -> Optional[bytes]:
    if not path or not os.path.isfile(path) or os.path.getsize(path) > STICKER_MAX_BYTES:
        return None
    with open(path, "rb") as f:
        return f.read()


def _unlink(path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass


async def _download_one(client, doc, kind: str, dest: str, sem: asyncio.Semaphore, job: Job):
    """One sticker (or the preview of an animated one). Returns its bytes, or None when it failed."""
    size = getattr(doc, "size", 0)
    if kind == "static" and isinstance(size, int) and size > STICKER_MAX_BYTES:
        job.done += 1
        return None
    async with sem:
        try:
            kw = {"file": dest}
            if kind != "static":
                kw["thumb"] = -1
            got = await asyncio.wait_for(client.download_media(doc, **kw), timeout=DOWNLOAD_TIMEOUT)
            return await asyncio.to_thread(_read_download, got)
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            job.timeouts += 1
            if job.timeouts >= MAX_TIMEOUTS:
                raise StickerPackError("Telegram is not answering; try again later.")
            return None
        except Exception as e:
            wait = _is_flood(e)
            if wait is not None:
                raise StickerPackError(f"Telegram asks to wait {wait} s before more downloads; try again later.")
            logger.info(f"Sticker download failed in set {job.key}: {type(e).__name__}")
            return None
        finally:
            job.done += 1
            await asyncio.shield(asyncio.to_thread(_unlink, dest))


async def _run_job(client, name: str, root: str, job: Job, privileged: bool, max_bytes: int) -> PackResult:
    from telethon.tl.functions.messages import GetStickerSetRequest
    from telethon.tl.types import InputStickerSetShortName
    key = job.key
    job_sem, dl_sem = _semaphores()
    async with job_sem:
        cached = await asyncio.to_thread(_read_cache, root, key)
        if not job.privileged and not _allow_lookup():
            raise StickerPackError("Too many sticker packs were requested in the last hour; try again later.")
        try:
            res = await asyncio.wait_for(client(GetStickerSetRequest(InputStickerSetShortName(name), cached.hash if cached else 0)), timeout=SET_TIMEOUT)
        except asyncio.TimeoutError:
            raise StickerPackError("Telegram did not answer in time; try again later.")
        except Exception as e:
            wait = _is_flood(e)
            if wait is not None:
                raise StickerPackError(f"Telegram asks to wait {wait} s; try again later.")
            if "StickerSetInvalid" in type(e).__name__ or "StickersetInvalid" in type(e).__name__ or isinstance(e, ValueError):
                _missing[key] = time.monotonic()
                raise StickerPackError("Sticker pack not found.")
            logger.warning(f"GetStickerSet failed for {key}: {type(e).__name__}: {e}")
            raise StickerPackError("Could not read the sticker pack from Telegram.")
        if type(res).__name__ == "StickerSetNotModified" and cached:
            _verified[key] = time.monotonic()
            _touch(cached)
            return cached

        sset = res.set
        docs = list(res.documents or [])
        notes = []
        if len(docs) > MAX_STICKERS:
            notes.append(("truncated", len(docs) - MAX_STICKERS))
            docs = docs[:MAX_STICKERS]
        if not docs:
            raise StickerPackError("The sticker pack is empty.")
        if not job.privileged and not _allow_build():
            raise StickerPackError("Too many sticker packs were converted in the last hour; try again later.")

        title = clean_title(getattr(sset, "title", ""), name)
        set_hash = int(getattr(sset, "hash", 0) or 0)
        job.total = len(docs)
        await asyncio.to_thread(os.makedirs, root, exist_ok=True)
        # in the cache directory itself: the finished file is moved with os.replace, which cannot cross file systems
        work = await asyncio.to_thread(tempfile.mkdtemp, "", ".work-", root)
        try:
            kinds = [_kind(d) for d in docs]
            thumb_item = await _download_set_thumb(client, name, sset, dl_sem)
            tasks = [asyncio.ensure_future(_download_one(client, d, k, os.path.join(work, f"{i}.bin"), dl_sem, job))
                     for i, (d, k) in enumerate(zip(docs, kinds))]
            try:
                blobs = await asyncio.gather(*tasks)
            except BaseException:
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                raise
            emojis = [_emoji_of(d) for d in docs]
            out = os.path.join(work, "pack.xdc")

            def work_thread():
                items, failed = [], 0
                for blob, emoji in zip(blobs, emojis):
                    it = _normalise(blob) if blob else None
                    if it is None:
                        failed += 1
                        continue
                    it.emoji = emoji
                    items.append(it)
                if not items:
                    raise StickerPackError("None of the stickers could be downloaded.")
                kept, more = _build_package(out, title, items, max_bytes, thumb_item)
                return kept, more, failed

            kept, more, failed = await asyncio.to_thread(work_thread)
            notes += more
            previews = sum(1 for k, b in zip(kinds, blobs) if k != "static" and b)
            if previews:
                notes.append(("previews", previews))
            if failed:
                notes.append(("failed", failed))
            result = PackResult(path=out, title=title, name=name, count=kept, total=int(getattr(sset, "count", len(docs)) or len(docs)),
                                hash=set_hash, notes=notes)
            # A pack with missing stickers is stored with hash 0: Telegram never answers "not modified" for it,
            # so the next request after SET_VERIFY_TTL builds it again instead of keeping the hole for days.
            complete = not failed
            result = await asyncio.to_thread(_store, root, key, result, out, set_hash if complete else 0)
            await asyncio.to_thread(_evict_cache, root, os.path.dirname(result.path))
            if complete:
                _verified[key] = time.monotonic()
            return result
        finally:
            await asyncio.to_thread(shutil.rmtree, work, True)


def start_pack_job(client, name: str, root: str, privileged: bool = False, max_bytes: int = 50 * 1024 * 1024):
    """Return (job, cached): the finished PackResult when it is cached and fresh (job None), or the
    job that builds it (a running one for the same set is shared). Raises StickerPackError when the
    queue is full. Must run on the event loop that does the work."""
    key = name.lower()
    cached = _read_cache(root, key)
    if cached and time.monotonic() - _verified.get(key, -1e9) < SET_VERIFY_TTL:
        _touch(cached)
        return None, cached
    job = _inflight.get(key)
    if job is not None:
        if job.waiters >= MAX_WAITERS:
            raise StickerPackError("Many people are waiting for this sticker pack; try again in a few minutes.")
        job.waiters += 1
        job.privileged = job.privileged or privileged     # an owner joining a stranger's job is not held to the stranger limits
        return job, None
    missed = _missing.get(key)
    if missed is not None and time.monotonic() - missed < NEGATIVE_TTL:
        raise StickerPackError("Sticker pack not found.")
    if len(_inflight) >= MAX_QUEUED_JOBS:
        raise StickerPackError("Too many sticker packs are being converted right now; try again in a few minutes.")
    job = Job(key)
    job.privileged = privileged
    job.waiters = 1
    _inflight[key] = job

    async def runner():
        try:
            return await asyncio.wait_for(_run_job(client, name, root, job, job.privileged, max_bytes), timeout=JOB_TIMEOUT)
        except asyncio.TimeoutError:
            raise StickerPackError("Converting took too long and was stopped.")
        finally:
            pass

    def _finished(t):
        if _inflight.get(key) is job:     # also runs when the task was cancelled before runner() started
            del _inflight[key]
        t.cancelled() or t.exception()    # never "exception was never retrieved"

    job.task = asyncio.ensure_future(runner())
    job.task.add_done_callback(_finished)
    return job, None


def describe_notes(res: PackResult) -> List[str]:
    """What the user should know about this pack, as plain English lines."""
    lines = []
    for kind, n in res.notes:
        if kind == "previews":
            lines.append(f"{n} animated or video stickers are shown as a still preview.")
        elif kind == "shrunk":
            lines.append(f"The stickers were reduced to {n} px to fit the attachment limit.")
        elif kind == "dropped":
            lines.append("The last stickers were left out to fit the attachment limit." if n < 0 else f"The last {n} stickers were left out to fit the attachment limit.")
        elif kind == "failed":
            lines.append(f"{n} stickers could not be downloaded and are missing.")
        elif kind == "truncated":
            lines.append(f"The set has {n} more stickers than the {MAX_STICKERS} the app holds.")
    return lines
