"""A Telegram sticker pack link in Delta Chat becomes a WebXDC sticker app (new in 2.41.0).

A Delta Chat message that is nothing but `t.me/addstickers/<name>` makes the bridge fetch the whole
set through the userbot, download every sticker and send back one .xdc named after the set title.
The app shows the stickers as a numbered grid: a tap zooms, a long tap asks the bot to send the sticker
(2.42.0: a webxdc status update; the bot answers with the file as a real Sticker message, which a webxdc
cannot send itself). If the bot does not answer in ACK_TIMEOUT_MS the app falls back to
`webxdc.sendToChat`, which sends the file as an ordinary picture the user sends themselves.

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
  - the cache is a directory per set (cache/stickers/<name>/<hash>/) holding its newest build only, swept
    once at the end of each pack build (there is no timer, so the age limit applies at the next build):
    entries unused for CACHE_TTL (STICKER_PACK_CACHE_DAYS) are deleted, the total is capped at
    CACHE_MAX_BYTES (STICKER_PACK_CACHE_MB), a set without builds is removed, and so are .work-* dirs older
    than WORK_TTL. The sweep runs in a worker thread and only lists and stats, it opens no file; nothing
    else walks the cache (a request or a tap reads the meta.json of one set).

Taps (2.42.0), what runs how often: one status update per tap in, one Sticker message and one ack out. Per
  update: one RPC to read it, then (only for a sticker request) one to read the app message, one zip read
  and one send, all in worker threads. No loop over items, nothing stored per request but a bounded LRU
  of request ids (REQUEST_LRU). Bounds: TAP_EVENTS_PER_MIN updates examined, TAP_PER_CHAT stickers per
  chat per minute, TAP_GLOBAL all chats. Delta Chat does not tell the bot who sent a status update, so
  there is no per-sender limit: the per-chat one is the one that bounds a group.

Animated (.tgs) and video (.webm) stickers are converted to animated WebP of at most 250 KB each
(2.43.0, sticker_anim.py: cached per sticker, its own process, CONVERT_PARALLEL at once for the whole
bot, relayed stickers go first). Per animated sticker of a pack not in that cache: one download of the
sticker file and one conversion; one that fails or does not fit is included as the static preview
Telegram stores for it (one more download) and the user is told.
"""
import asyncio
import collections
import io
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import unicodedata
import zipfile

import imaging
import sticker_anim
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
APP_FORMAT = 5                     # bump when the generated app changes; a cache entry of another format is a miss
                                   # (1 = 2.41.0, no webxdc.js; 2 = 2.41.1; 3 = 2.42.0, pack.json and the bot-sent sticker; 4 = 2.42.1, 10 s wait; 5 = 2.43.0, moving stickers)


def _env_int(name: str, default: int, low: int, high: int) -> int:
    """An integer setting clamped to low..high; unset or unreadable is the default."""
    try:
        return max(low, min(high, int(os.environ.get(name, default))))
    except (TypeError, ValueError):
        return default


# An unused cache entry is deleted after CACHE_TTL (never less than the promised 24 h). Once a pack has left the
# cache, apps already sent can no longer have the bot send its stickers (a rebuild gets a new build id).
CACHE_TTL = _env_int("STICKER_PACK_CACHE_DAYS", 30, 1, 3650) * 86400
CACHE_MAX_BYTES = _env_int("STICKER_PACK_CACHE_MB", 1024, 100, 1024 * 1024) * 1024 * 1024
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
WORK_TTL = 3600                    # a .work-* dir this old was left by a restart (a job ends after JOB_TIMEOUT)
ICON_SIZE = 128
SHRINK_DIM = 256                   # when the package is too big the stickers are re-encoded to this size
XDC_OVERHEAD = 128 * 1024          # html, js, css, icon, manifest
DEFAULT_MAX_BYTES = 20 * 1024 * 1024   # the app's size limit; the bot passes MAX_STICKER_PACK_SIZE_MB (bot.py)
# The long tap asks the bot (a status update goes app -> relay -> bot, the Sticker message and the ack go back).
# Chatmail delivery is normally 1-5 s per hop (2.42.1: 20 s was far too long to stare at "Sending..." when the bot
# cannot answer, e.g. the app was forwarded; the bot now also answers such a tap with an error at once, so this is only
# the last resort for a bot that is not in the chat or is offline).
# A fallback that fires too early only offers the user the picture draft as well (nothing is sent until they send it).
ACK_TIMEOUT_MS = 10000
TAP_PER_CHAT = 8                   # stickers the bot sends into one chat per TAP_WINDOW (any member can tap)
TAP_WINDOW = 60
TAP_GLOBAL = 40                    # ... over all chats
TAP_EVENTS_PER_MIN = 120           # status updates of any app examined per minute, before any RPC
REQUEST_LRU = 1024                 # request ids remembered for idempotence
REQUEST_ID_RE = re.compile(r'[A-Za-z0-9_-]{8,40}')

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
var T={ru:{h:'Стикерпак',hint:'Тапните по иконке чтобы увеличить предпросмотр. Долгий тап, чтобы отправить в чат.',sent:'Отправляю…',done:'Отправлено',nosend:'Это приложение не умеет отправлять в чат',fail:'Не удалось отправить',nobot:'Бот не ответил. Отправьте картинкой.',boterr:'Бот не смог отправить. Отправьте картинкой.',close:'Нажмите, чтобы закрыть'},
en:{h:'Sticker pack',hint:'Tap an icon to enlarge the preview. Long tap to send it to a chat.',sent:'Sending…',done:'Sent',nosend:'This app cannot send to a chat',fail:'Could not send',nobot:'The bot did not answer. Send it as a picture.',boterr:'The bot could not send it. Send it as a picture.',close:'Tap to close'}}[L];
var ACK_MS=@@ACK_MS@@,pend={};
var P=window.PACK,$=function(i){return document.getElementById(i)};
$('h').textContent=T.h;$('sub').textContent=P.title;$('hint').textContent=T.hint;document.title=P.title;
var grid=$('grid'),zoom=$('zoom'),big=$('big'),toast=$('toast'),tt=null;
function say(s,ms){toast.textContent=s;toast.hidden=false;clearTimeout(tt);tt=setTimeout(function(){toast.hidden=true},ms||2200)}
function viaChat(s,quiet){
 if(!window.webxdc||!window.webxdc.sendToChat){say(T.nosend);return}
 if(!quiet)say(T.sent);
 fetch(s.f).then(function(r){return r.blob()}).then(function(b){return new Promise(function(ok,no){var fr=new FileReader();fr.onload=function(){ok(String(fr.result).split(',')[1])};fr.onerror=no;fr.readAsDataURL(b)})})
 .then(function(b64){return window.webxdc.sendToChat({file:{name:'sticker.'+s.x,base64:b64}})}).catch(function(){say(T.fail)});
}
function rid(){var a='';while(a.length<16)a+=Math.random().toString(36).slice(2);return a.slice(0,16)}
function done(id){var q=pend[id];if(!q)return null;clearTimeout(q.t);delete pend[id];return q}
function send(s,i){
 var w=window.webxdc;
 if(!w||!w.sendUpdate||!w.setUpdateListener){viaChat(s);return}
 var id=rid();
 pend[id]={s:s,t:setTimeout(function(){var q=done(id);if(q){say(T.nobot,5000);viaChat(q.s,true)}},ACK_MS)};
 say(T.sent,ACK_MS+1000);
 try{w.sendUpdate({payload:{k:'sticker',id:id,i:i,n:String(w.selfName||'').slice(0,64)}},'')}catch(e){done(id);viaChat(s)}
}
if(window.webxdc&&window.webxdc.setUpdateListener){
 window.webxdc.setUpdateListener(function(u){
  var p=u&&u.payload;if(!p||typeof p.id!=='string')return;
  if(p.k==='ack'){if(done(p.id))say(T.done)}
  else if(p.k==='err'){var q=done(p.id);if(q){say(T.boterr,5000);viaChat(q.s,true)}}
 },0);
}
function press(el,s,i,onTap){
 var timer=null,long=false,x=0,y=0;
 function stop(){clearTimeout(timer);timer=null}
 el.addEventListener('pointerdown',function(e){long=false;x=e.clientX;y=e.clientY;stop();timer=setTimeout(function(){long=true;timer=null;el.classList.add('on');send(s,i)},450)});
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
 press(c,s,i,function(){big.src=s.f;$('zn').textContent='#'+(i+1)+'  ·  '+T.close;zoom.hidden=false;zoom.onclick=function(){zoom.hidden=true}});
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
    animated: bool = False         # an animated WebP of our own converter: never re-encoded with Pillow here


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
    if item.animated:
        return item                # the converter does that (_shrink_animated): here it would keep one frame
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


def _write_xdc(path: str, title: str, items: List[_Item], icon_src: Optional[_Item] = None, ident: Optional[dict] = None) -> int:
    from formatting import _clean_toml_string
    entries = [{"f": f"s/{i + 1}.{it.ext}", "x": it.ext, "e": it.emoji} for i, it in enumerate(items)]
    icon = (_icon(icon_src) if icon_src else None) or (_icon(items[0]) if items else None)   # the set's own thumbnail, else the first sticker
    manifest = f'name = "{_clean_toml_string(title[:80])}"\n' + ('icon = "icon.png"\n' if icon else "")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        # the build time is fixed text (UTC, minute precision), the same form as the post apps' footer
        bridged_at = time.strftime("%Y-%m-%d %H:%M GMT", time.gmtime())
        zf.writestr("index.html", _INDEX_HTML.replace("@@BRIDGED_AT@@", bridged_at))
        zf.writestr("style.css", _STYLE_CSS)
        zf.writestr("app.js", _APP_JS.replace("@@ACK_MS@@", str(int(ACK_TIMEOUT_MS))))
        if ident:      # which cache entry this app came from: the bot reads it back when a sticker is asked for
            zf.writestr("pack.json", json.dumps(ident))
        zf.writestr("data.js", _data_js(title, entries))
        zf.writestr("manifest.toml", manifest)
        if icon:
            zf.writestr("icon.png", icon)
        for e, it in zip(entries, items):
            zf.writestr(zipfile.ZipInfo(e["f"], (2026, 1, 1, 0, 0, 0)), it.data, compress_type=zipfile.ZIP_STORED)
    return os.path.getsize(path)


def _share(sizes: list, available: int) -> Optional[int]:
    """The largest size a sticker may keep so that all of them, cut to it, fit `available` bytes: the small
    ones stay as they are and leave their room to the big ones. None when everything already fits."""
    left = max(0, available)
    for i, size in enumerate(sorted(sizes)):
        share = left // (len(sizes) - i)
        if size > share:
            return share
        left -= size
    return None


async def _shrink_animated(items: List[_Item], limit: int) -> int:
    """When the pack is over its limit, re-encode the animated stickers that are larger than their share of it
    (lower quality, frame rate and size, still moving), so that stickers are dropped only if that is not enough.
    Returns how many became smaller. CONVERT_PARALLEL at a time, like the conversions."""
    if sum(len(i.data) for i in items) + XDC_OVERHEAD <= limit:
        return 0
    moving = [i for i in items if i.animated]
    share = _share([len(i.data) for i in moving], limit - XDC_OVERHEAD - sum(len(i.data) for i in items if not i.animated))
    if share is None:
        return 0

    async def one(item):
        small = await sticker_anim.shrink(item.data, share)
        if small and len(small) < len(item.data):
            item.data = small
            return 1
        return 0

    tasks = [asyncio.ensure_future(one(i)) for i in moving if len(i.data) > share]
    try:
        return sum(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


def _build_package(path: str, title: str, items: List[_Item], limit: int, icon_src: Optional[_Item] = None, ident: Optional[dict] = None) -> tuple:
    """Write the .xdc. Returns (kept item count, notes). Over the limit the stickers are re-encoded
    smaller first, then the last ones are dropped."""
    notes = []
    total = sum(len(i.data) for i in items) + XDC_OVERHEAD
    if total > limit:
        smaller = [_shrink(i) for i in items]
        if any(a is not b for a, b in zip(smaller, items)):
            notes.append(("shrunk", SHRINK_DIM))
        items = smaller
        total = sum(len(i.data) for i in items) + XDC_OVERHEAD
        kept = len(items)
        while kept > 1 and total > limit:
            kept -= 1
            total -= len(items[kept].data)
        if kept < len(items):
            notes.append(("dropped", len(items) - kept))
            items = items[:kept]
    size = _write_xdc(path, title, items, icon_src, ident)
    while size > limit and len(items) > 1:       # the estimate above ignores zip headers: trim once more
        drop = max(1, len(items) // 20)
        items = items[:-drop]
        notes = [n for n in notes if n[0] != "dropped"] + [("dropped", -1)]
        size = _write_xdc(path, title, items, icon_src, ident)
    if size > limit:
        raise StickerPackError(f"The sticker app is {size // 1024 // 1024} MB, over the {limit // 1024 // 1024} MB limit for sticker packs.")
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
    build: str = ""                # random id of this build, also inside the app (pack.json)


_verified = {}   # set key -> monotonic time of the last check against Telegram


def _entry_dir(root: str, key: str) -> str:
    return os.path.join(root, key)


def _read_cache(root: str, key: str, limit: Optional[int] = None) -> Optional[PackResult]:
    """The cached app of a set, or None. With `limit` (serving the pack) an app built under another size limit
    is a miss; without it (a tap on an app already sent) the limit does not matter."""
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
        if limit is not None and (meta.get("limit") != limit or os.path.getsize(path) > limit):
            return None
        return PackResult(path=path, title=meta["title"], name=meta["name"], count=int(meta["count"]), total=int(meta["total"]),
                          hash=int(meta["hash"]), notes=[tuple(n) for n in meta.get("notes", [])], from_cache=True, build=str(meta.get("build", "")))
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
    cache fits CACHE_MAX_BYTES; `keep` (a hash directory) is never deleted. A set left without a build
    is removed, as are old .work-* directories. An entry that cannot be read is skipped."""
    try:
        top = list(os.scandir(root))
    except OSError:
        return
    now = time.time()
    dirs, builds = [], {}          # builds: set directory -> how many of its hash directories remain
    for key in top:
        try:
            if not key.is_dir(follow_symlinks=False):
                continue
            if key.name.startswith(".work-"):
                if now - key.stat(follow_symlinks=False).st_mtime > WORK_TTL:
                    shutil.rmtree(key.path, ignore_errors=True)
                continue
            hashes = [h for h in os.scandir(key.path) if h.is_dir(follow_symlinks=False)]
        except OSError:
            continue
        builds[key.path] = len(hashes)
        for h in hashes:
            try:
                size = sum(e.stat().st_size for e in os.scandir(h.path) if e.is_file(follow_symlinks=False))
                dirs.append((h.stat().st_mtime, size, h.path, key.path))
            except OSError:
                continue
    keep = os.path.abspath(keep) if keep else None
    total = sum(d[1] for d in dirs)
    for mtime, size, path, set_dir in sorted(dirs):
        if keep and os.path.abspath(path) == keep:
            continue
        if now - mtime > CACHE_TTL or total > CACHE_MAX_BYTES:
            shutil.rmtree(path, ignore_errors=True)
            total -= size
            if not os.path.lexists(path):
                builds[set_dir] -= 1
    for set_dir, left in builds.items():
        if not left:
            _remove_set_dir(set_dir)


def _remove_set_dir(set_dir: str) -> None:
    """A set with no build left: its meta.json names nothing."""
    for name in ("meta.json", "meta.json.tmp"):
        _unlink(os.path.join(set_dir, name))
    try:
        os.rmdir(set_dir)          # only if nothing else is in it
    except OSError:
        pass


def _remove_other_builds(set_dir: str, hdir: str, fname: str) -> None:
    """meta.json names one build: the others can never be served again and would only take room."""
    try:
        for e in os.scandir(set_dir):
            if e.name != hdir and e.is_dir(follow_symlinks=False):
                shutil.rmtree(e.path, ignore_errors=True)
        for e in os.scandir(os.path.join(set_dir, hdir)):
            if e.name != fname and e.is_file(follow_symlinks=False):      # the same hash under an older title
                _unlink(e.path)
    except OSError as e:
        logger.info(f"Could not remove old sticker pack builds: {type(e).__name__}")


def _store(root: str, key: str, res: PackResult, built_path: str, meta_hash: Optional[int] = None, limit: Optional[int] = None) -> PackResult:
    """Move a freshly built .xdc into its cache slot, write meta.json and drop the set's older builds."""
    hdir = re.sub(r"[^0-9A-Za-z_-]", "_", str(res.hash))
    fname = safe_filename(res.title, key)
    set_dir = _entry_dir(root, key)
    dest_dir = os.path.join(set_dir, hdir)
    with _evict_lock:      # a sweep of another job must not remove the set directory while it is being filled
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, fname)
        os.replace(built_path, dest)
        meta = {"hash": res.hash if meta_hash is None else meta_hash, "title": res.title, "name": res.name, "count": res.count, "total": res.total,
                "notes": res.notes, "dir": hdir, "file": fname, "app_format": APP_FORMAT, "build": res.build, "limit": limit}
        tmp = os.path.join(set_dir, "meta.json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(meta, f)
        os.replace(tmp, os.path.join(set_dir, "meta.json"))
        _remove_other_builds(set_dir, hdir, fname)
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


async def _fetch_sticker(client, doc, kind: str, dest: str, sem: asyncio.Semaphore, job: Job):
    """One sticker of the set. Returns (bytes or None when it failed, True if they are an animated WebP,
    True if the conversion failed for now only, so that the pack is worth building again).
    An animated or video sticker: the converted one from the cache (no download), else its file converted
    (sticker_anim), else the preview Telegram stores for it."""
    try:
        later = False
        if kind != "static" and sticker_anim.enabled():
            blob = await _animated(client, doc, kind, dest, sem, job)
            if blob:
                return blob, True, False
            later = (await sticker_anim.cached(f"ub-{getattr(doc, 'id', None)}"))[1] != "bad"
        return await _download_one(client, doc, kind, dest, sem, job), False, later
    finally:
        job.done += 1


async def _animated(client, doc, kind: str, dest: str, sem: asyncio.Semaphore, job: Job) -> Optional[bytes]:
    doc_id = getattr(doc, "id", None)
    if not isinstance(doc_id, int):
        return None
    key = f"ub-{doc_id}"           # the same id as a relayed sticker (media._userbot_sticker_id)
    good, failed = await sticker_anim.cached(key)
    if not good:
        if failed:
            return None
        src = dest + (".tgs" if kind == "animated" else ".webm")
        try:
            if not await _download_one(client, doc, "static", src, sem, job, keep=True):
                return None
            good = await sticker_anim.convert("tgs" if kind == "animated" else "webm", src, key)
        finally:
            await asyncio.shield(asyncio.to_thread(_unlink, src))
    if not good:
        return None
    return await asyncio.to_thread(_read_download, good)


async def _download_one(client, doc, kind: str, dest: str, sem: asyncio.Semaphore, job: Job, keep: bool = False):
    """The sticker file (kind "static": the document itself) or the preview of an animated one. Returns its
    bytes, or None when it failed. `keep` leaves the file at `dest` for the caller to delete."""
    size = getattr(doc, "size", 0)
    if kind == "static" and isinstance(size, int) and size > STICKER_MAX_BYTES:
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
            if not keep:
                await asyncio.shield(asyncio.to_thread(_unlink, dest))


async def _run_job(client, name: str, root: str, job: Job, privileged: bool, max_bytes: int) -> PackResult:
    from telethon.tl.functions.messages import GetStickerSetRequest
    from telethon.tl.types import InputStickerSetShortName
    key = job.key
    job_sem, dl_sem = _semaphores()
    async with job_sem:
        cached = await asyncio.to_thread(_read_cache, root, key, max_bytes)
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
            tasks = [asyncio.ensure_future(_fetch_sticker(client, d, k, os.path.join(work, f"{i}.bin"), dl_sem, job))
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
            build = secrets.token_hex(8)      # tells this build from a later one of the same set (the stickers may have moved)

            def read_items():
                items, failed = [], 0
                for (blob, animated, _), emoji in zip(blobs, emojis):
                    it = (_Item(blob, "webp", animated=True) if animated else _normalise(blob)) if blob else None
                    if it is None:
                        failed += 1
                        continue
                    it.emoji = emoji
                    items.append(it)
                if not items:
                    raise StickerPackError("None of the stickers could be downloaded.")
                return items, failed

            items, failed = await asyncio.to_thread(read_items)
            reduced = await _shrink_animated(items, max_bytes)
            if reduced:
                notes.append(("reduced", reduced))
            kept, more = await asyncio.to_thread(_build_package, out, title, items, max_bytes, thumb_item, {"name": key, "build": build})
            notes += more
            previews = sum(1 for k, (b, animated, _) in zip(kinds, blobs) if k != "static" and b and not animated)
            if previews:
                notes.append(("previews", previews))
            if failed:
                notes.append(("failed", failed))
            result = PackResult(path=out, title=title, name=name, count=kept, total=int(getattr(sset, "count", len(docs)) or len(docs)),
                                hash=set_hash, notes=notes, build=build)
            # A pack with missing stickers, or with previews for a conversion that may work later, is stored with hash 0: Telegram never answers "not modified" for it,
            # so the next request after SET_VERIFY_TTL builds it again instead of keeping the hole for days.
            complete = not failed and not any(later for _, _, later in blobs)
            result = await asyncio.to_thread(_store, root, key, result, out, set_hash if complete else 0, max_bytes)
            await asyncio.to_thread(_evict_cache, root, os.path.dirname(result.path))
            if complete:
                _verified[key] = time.monotonic()
            return result
        finally:
            await asyncio.to_thread(shutil.rmtree, work, True)


def start_pack_job(client, name: str, root: str, privileged: bool = False, max_bytes: int = DEFAULT_MAX_BYTES):
    """Return (job, cached): the finished PackResult when it is cached and fresh (job None), or the
    job that builds it (a running one for the same set is shared). Raises StickerPackError when the
    queue is full. Must run on the event loop that does the work."""
    key = name.lower()
    cached = _read_cache(root, key, max_bytes)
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
            lines.append(f"{n} animated or video stickers could not be converted and are shown as a still preview.")
        elif kind == "shrunk":
            lines.append(f"The stickers were reduced to {n} px to fit the size limit of a sticker pack.")
        elif kind == "reduced":
            lines.append(f"{n} animations were reduced in quality to fit the size limit of a sticker pack.")
        elif kind == "dropped":
            lines.append("The last stickers were left out to fit the size limit of a sticker pack." if n < 0 else f"The last {n} stickers were left out to fit the size limit of a sticker pack.")
        elif kind == "failed":
            lines.append(f"{n} stickers could not be downloaded and are missing.")
        elif kind == "truncated":
            lines.append(f"The set has {n} more stickers than the {MAX_STICKERS} the app holds.")
    return lines


# ---- a sticker asked for from the app (2.42.0) ------------------------------------------------------
# Delta Chat gives the bot the update but not who sent it, so the limits are per chat and global.
_tap_lock = threading.Lock()
_tap_chats = {}                          # chat id -> deque of monotonic times
_tap_all = collections.deque()
_tap_events = collections.deque()
_requests = collections.OrderedDict()    # (app message id, request id) -> True, at most REQUEST_LRU


def _within(times: collections.deque, now: float, limit: int, window: float) -> bool:
    while times and now - times[0] >= window:
        times.popleft()
    if len(times) >= limit:
        return False
    times.append(now)
    return True


def allow_tap_event() -> bool:
    """Gate before any RPC: status updates of every app in the account are examined at most this often."""
    with _tap_lock:
        return _within(_tap_events, time.monotonic(), TAP_EVENTS_PER_MIN, 60)


def allow_tap(chat_id) -> bool:
    now = time.monotonic()
    with _tap_lock:
        for cid, times in list(_tap_chats.items()):
            while times and now - times[0] >= TAP_WINDOW:
                times.popleft()
            if not times:
                del _tap_chats[cid]
        times = _tap_chats.setdefault(chat_id, collections.deque())
        if len(times) >= TAP_PER_CHAT or not _within(_tap_all, now, TAP_GLOBAL, TAP_WINDOW):
            return False
        times.append(now)
        return True


def first_request(msg_id, rid: str) -> bool:
    """True the first time a request id is seen for an app message (a status update can arrive twice)."""
    key = (msg_id, rid)
    with _tap_lock:
        if key in _requests:
            return False
        _requests[key] = True
        while len(_requests) > REQUEST_LRU:
            _requests.popitem(last=False)
        return True


TAP_NAME_LIMIT = 64


def parse_tap(payload) -> Optional[tuple]:
    """(request id, index, sender name) of a sticker request payload {k:'sticker', id, i, n}, else None. The name is
    the display name the tapper's own client reports (Delta Chat does not tell the bot who sent an update, so it is
    a claim, not proof); it is cleaned like any foreign text and may be empty. Nothing else in the payload is read:
    the pack is never named by the sender."""
    if not isinstance(payload, dict) or payload.get("k") != "sticker":
        return None
    rid, i = payload.get("id"), payload.get("i")
    if not isinstance(rid, str) or not REQUEST_ID_RE.fullmatch(rid):
        return None
    if isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < MAX_STICKERS:
        return None
    n = payload.get("n")
    return rid, i, clean_title(n, "", TAP_NAME_LIMIT) if isinstance(n, str) else ""


def read_pack_identity(app_path: str) -> Optional[tuple]:
    """(cache key, build id) from the pack.json of a sticker app the bot sent, or None (not a sticker app,
    an older one, unreadable). Run in a worker thread."""
    try:
        with zipfile.ZipFile(app_path) as zf:
            info = zf.getinfo("pack.json")
            if info.file_size > 4096:
                return None
            d = json.loads(zf.read(info))
        name, build = d.get("name"), d.get("build")
        if isinstance(name, str) and isinstance(build, str) and re.fullmatch(r"[a-z0-9_]{1,64}", name) and re.fullmatch(r"[0-9a-f]{16}", build):
            return name, build
    except (OSError, KeyError, ValueError, TypeError, zipfile.BadZipFile):
        pass
    return None


def extract_sticker(root: str, key: str, build: str, index: int, dest_dir: str) -> str:
    """Write sticker `index` (0-based) of the cached pack `key` to dest_dir and return the path. The pack must be in
    the cache and be the same build the app came from, else StickerPackError (the app then falls back to
    sendToChat). Run in a worker thread."""
    res = _read_cache(root, key)
    if res is None or not res.build or res.build != build:
        raise StickerPackError("gone")
    pat = re.compile(rf"s/{index + 1}\.([a-z0-9]{{2,5}})")
    try:
        with zipfile.ZipFile(res.path) as zf:
            for info in zf.infolist():
                m = pat.fullmatch(info.filename)
                if m:
                    if info.file_size > STICKER_MAX_BYTES:
                        raise StickerPackError("big")
                    out = os.path.join(dest_dir, "sticker." + m.group(1))
                    with open(out, "wb") as f:
                        f.write(zf.read(info))
                    _touch(res)
                    return out
    except (OSError, zipfile.BadZipFile):
        raise StickerPackError("gone")
    raise StickerPackError("index")
