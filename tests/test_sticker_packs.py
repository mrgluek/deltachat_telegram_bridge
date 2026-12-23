"""2.41.0: a t.me/addstickers/<name> link becomes a WebXDC sticker app.

The scale tests (150 stickers) bound the calls a conversion makes: one GetStickerSet, one download per
sticker, at most DOWNLOAD_CONCURRENCY at the same time, one job for any number of requests for the same
set, nothing from the database. TestNaiveCodeFails shows the concurrency bound is a real check: the
obvious unbounded gather exceeds it."""
import asyncio
import io
import json
import calendar
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot
import database
import dc_events
import sticker_packs as sp
from PIL import Image
from deltachat2.types import Message


def _webp(color=(200, 30, 30, 255), size=(64, 64)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="WEBP")
    return buf.getvalue()


class StickerSetNotModified:
    pass


def _doc(i, mime="image/webp"):
    return SimpleNamespace(id=i, mime_type=mime, attributes=[SimpleNamespace(alt="😀")])


class FakeClient:
    """Stands in for the Telethon userbot client."""

    def __init__(self, n=150, title="Cats", set_hash=111, mimes=None, delay=0.003, blob=None):
        self.n, self.title, self.hash, self.delay = n, title, set_hash, delay
        self.mimes = mimes or {}
        self.blob = blob
        self.set_calls = []
        self.downloads = []
        self.active = 0
        self.peak = 0
        self.fail_ids = set()
        self.thumb_version = None
        self.thumb_bytes = None
        self.thumb_fail = False
        self.thumb_calls = []

    def is_connected(self):
        return True

    async def __call__(self, req):
        self.set_calls.append(req.hash)
        await asyncio.sleep(self.delay)
        if req.hash == self.hash:
            return StickerSetNotModified()
        if self.title == "__missing__":
            raise type("StickersetInvalidError", (Exception,), {})()
        docs = [_doc(i, self.mimes.get(i, "image/webp")) for i in range(self.n)]
        sset = SimpleNamespace(title=self.title, hash=self.hash, count=self.n, thumb_version=self.thumb_version,
                               thumb_dc_id=2, animated=False, videos=False)
        return SimpleNamespace(set=sset, documents=docs)

    async def download_file(self, loc, file=None, dc_id=None):
        self.thumb_calls.append((loc, dc_id))
        if self.thumb_fail:
            raise RuntimeError("no thumb")
        return self.thumb_bytes

    async def download_media(self, doc, file=None, thumb=None):
        self.downloads.append((doc.id, thumb))
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
            if doc.id in self.fail_ids:
                raise RuntimeError("boom")
            with open(file, "wb") as f:
                f.write(self.blob if self.blob is not None else _webp((doc.id % 250, 40, 90, 255)))
            return file
        finally:
            self.active -= 1


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "cache", "stickers")
        anim_cache = patch.object(sp.sticker_anim, "cache_root", lambda: os.path.join(self.tmp.name, "cache", "sticker-anim"))
        anim_cache.start()      # never the real data directory: a failure marker would outlive the test
        self.addCleanup(anim_cache.stop)
        sp._inflight.clear()
        sp._verified.clear()
        sp._user_requests.clear()
        sp._builds.clear()
        sp._lookups.clear()
        sp._missing.clear()
        import rpc_proxy
        rpc_proxy._download_semaphore = None      # one per event loop: every test runs its own loop
        import dc_helpers
        dc_helpers._privilege_cache.clear()

    def tearDown(self):
        import rpc_proxy
        rpc_proxy._download_semaphore = None      # the process-wide semaphore must not leak into other test files
        self.tmp.cleanup()

    def run_job(self, client, name="cats", **kw):
        import rpc_proxy
        rpc_proxy._download_semaphore = None      # bound to the previous asyncio.run loop otherwise

        async def go():
            job, cached = sp.start_pack_job(client, name, self.root, **kw)
            return cached if job is None else await job.task
        return asyncio.run(go())

    @staticmethod
    def zipnames(res):
        zf = zipfile.ZipFile(res.path)
        return zf.namelist(), zf


class TestLinkParsing(unittest.TestCase):
    def test_only_a_message_that_is_just_the_link(self):
        ok = ["t.me/addstickers/Cats", "https://t.me/addstickers/Cats", "http://t.me/addstickers/Cats/", "  https://t.me/addstickers/Cats\n",
              "https://www.t.me/addstickers/Cats", "telegram.me/addstickers/Cats", "HTTPS://T.ME/ADDSTICKERS/Cats_1"]
        for text in ok:
            self.assertIsNotNone(sp.parse_sticker_set_link(text), text)
        self.assertEqual(sp.parse_sticker_set_link("https://t.me/addstickers/Cats_1?x=1".split("?")[0]), "Cats_1")
        bad = ["look https://t.me/addstickers/Cats", "https://t.me/addstickers/Cats please", "/stickers https://t.me/addstickers/Cats",
               "https://t.me/addstickers/", "https://t.me/addstickers/Cats?start=1", "https://t.me/addemoji/Cats", "https://t.me/durov/42",
               "https://evil.example/t.me/addstickers/Cats", "https://t.me/addstickers/Ca ts", "https://t.me/addstickers/Cats\nhttps://t.me/addstickers/Dogs",
               "", None]
        for text in bad:
            self.assertIsNone(sp.parse_sticker_set_link(text), text)


class TestBuild(Base):
    def test_package_has_the_app_and_every_sticker(self):
        res = self.run_job(FakeClient(n=5))
        names, zf = self.zipnames(res)
        for n in ("index.html", "app.js", "data.js", "style.css", "manifest.toml", "icon.png"):
            self.assertIn(n, names)
        self.assertEqual(sorted(n for n in names if n.startswith("s/")), [f"s/{i}.webp" for i in range(1, 6)])
        data = zf.read("data.js").decode()
        pack = json.loads(data[len("window.PACK="):].rstrip(";\n"))
        self.assertEqual(pack["title"], "Cats")
        self.assertEqual(len(pack["items"]), 5)
        self.assertEqual(res.count, 5)
        self.assertTrue(res.path.endswith("Cats.xdc"))
        js = zf.read("app.js").decode()
        self.assertIn("sendToChat", js)
        self.assertIn("Стикерпак", js)
        self.assertIn("Тапните по иконке чтобы увеличить предпросмотр. Долгий тап, чтобы отправить в чат.", js)

    def test_index_loads_webxdc_js_before_app_js(self):
        # the client injects window.webxdc only when index.html asks for the client-provided webxdc.js
        res = self.run_job(FakeClient(n=2))
        names, zf = self.zipnames(res)
        self.assertNotIn("webxdc.js", names)   # provided by the client, never packed
        html = zf.read("index.html").decode()
        self.assertIn('<script src="webxdc.js"></script>', html)
        self.assertLess(html.index('src="webxdc.js"'), html.index('src="data.js"'))
        self.assertLess(html.index('src="webxdc.js"'), html.index('src="app.js"'))

    def test_footer_has_build_time_and_the_project_link(self):
        res = self.run_job(FakeClient(n=2))
        _, zf = self.zipnames(res)
        html = zf.read("index.html").decode()
        m = re.search(r"Stickers bridged at (\d{4}-\d\d-\d\d \d\d:\d\d) GMT by ", html)
        self.assertIsNotNone(m)
        built = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%d %H:%M"))
        self.assertLess(abs(time.time() - built), 120)
        self.assertNotIn("@@", html)
        self.assertIn('<a href="https://git.gluek.info/gluek/deltachat_telegram_bridge" target="_blank" rel="noopener noreferrer">Delta Chat Telegram Bridge</a>', html)
        self.assertNotIn("Cats", html)   # no Telegram-supplied text in the static page

    def test_telegram_supplied_title_is_escaped_and_the_file_name_is_safe(self):
        evil = '</script><img src=x onerror=alert(1)>"‮../../etc/passwd\n '
        res = self.run_job(FakeClient(n=2, title=evil))
        names, zf = self.zipnames(res)
        data = zf.read("data.js").decode()
        self.assertNotIn("<", data)
        self.assertNotIn(" ", data)
        self.assertNotIn("‮", data)
        self.assertNotIn("onerror", zf.read("index.html").decode())
        manifest = zf.read("manifest.toml").decode()
        self.assertEqual(manifest.count("\n"), 2)          # name and icon: the title cannot add a line
        base = os.path.basename(res.path)
        self.assertNotIn("/", base)
        self.assertNotIn("..", base)
        self.assertNotIn("‮", base)
        self.assertTrue(base.endswith(".xdc"))
        self.assertTrue(os.path.realpath(res.path).startswith(os.path.realpath(self.root)))
        # the title goes into the page only as textContent, never as markup
        js = zf.read("app.js").decode()
        self.assertNotIn("innerHTML", js)

    def test_empty_or_hostile_title_falls_back_to_the_set_name(self):
        self.assertEqual(sp.safe_filename("‮​", "cats"), "cats.xdc")
        self.assertEqual(sp.safe_filename("a/b\\c:d*?", "x"), "a_b_c_d.xdc")
        self.assertLessEqual(len(sp.safe_filename("я" * 500, "x").encode()), 130)

    def test_animated_and_video_use_the_stored_preview_and_say_so(self):
        client = FakeClient(n=6, mimes={1: "application/x-tgsticker", 2: "video/webm"})
        res = self.run_job(client)
        thumbs = {i: t for i, t in client.downloads}
        self.assertEqual(thumbs[0], None)
        self.assertEqual(thumbs[1], -1)
        self.assertEqual(thumbs[2], -1)
        self.assertEqual(res.count, 6)
        self.assertIn(("previews", 2), res.notes)
        self.assertTrue(any("2 animated or video" in line for line in sp.describe_notes(res)))

    def test_a_failed_download_is_skipped_and_reported(self):
        client = FakeClient(n=5)
        client.fail_ids = {3}
        res = self.run_job(client)
        self.assertEqual(res.count, 4)
        self.assertIn(("failed", 1), res.notes)

    def test_nothing_downloaded_is_an_error(self):
        client = FakeClient(n=3)
        client.fail_ids = {0, 1, 2}
        with self.assertRaises(sp.StickerPackError):
            self.run_job(client)
        self.assertEqual(sp._inflight, {})

    def test_unknown_set_is_reported(self):
        with self.assertRaisesRegex(sp.StickerPackError, "not found"):
            self.run_job(FakeClient(title="__missing__"))

    def test_too_big_is_shrunk_then_trimmed_and_the_user_is_told(self):
        import random
        rnd = random.Random(1)
        noisy = io.BytesIO()
        Image.frombytes("RGBA", (512, 512), bytes(rnd.randrange(256) for _ in range(512 * 512 * 4))).save(noisy, format="WEBP", lossless=True)
        blob = noisy.getvalue()
        n = 12
        limit = sp.XDC_OVERHEAD + 3 * 1024 * 1024
        client = FakeClient(n=n, blob=blob)
        res = self.run_job(client, max_bytes=limit)
        self.assertLessEqual(os.path.getsize(res.path), limit)
        kinds = [k for k, _ in res.notes]
        self.assertIn("shrunk", kinds)
        self.assertTrue(any("size limit of a sticker pack" in line for line in sp.describe_notes(res)))

    def test_impossible_limit_is_an_error(self):
        with self.assertRaises(sp.StickerPackError):
            self.run_job(FakeClient(n=2), max_bytes=1000)

    def test_more_than_the_cap_is_cut_and_reported(self):
        res = self.run_job(FakeClient(n=sp.MAX_STICKERS + 5, delay=0))
        self.assertEqual(res.count, sp.MAX_STICKERS)
        self.assertIn(("truncated", 5), res.notes)


class TestScale(Base):
    N = 150

    def test_150_stickers_calls_are_bounded(self):
        client = FakeClient(n=self.N)
        # the database must not be touched per sticker (or at all) by a conversion
        with patch.object(database, "_connect", side_effect=AssertionError("database read in the sticker path")), \
                patch.object(database, "get_config", side_effect=AssertionError("config read in the sticker path")):
            res = self.run_job(client)
        self.assertEqual(res.count, self.N)
        self.assertEqual(len(client.set_calls), 1)
        self.assertEqual(len(client.downloads), self.N)                  # one download per sticker, none twice
        self.assertEqual(len({i for i, _ in client.downloads}), self.N)
        self.assertLessEqual(client.peak, 3)
        self.assertGreater(client.peak, 1)                               # and it really is parallel

    def test_many_requests_for_one_set_share_one_job(self):
        client = FakeClient(n=self.N)

        async def go():
            starts = [sp.start_pack_job(client, "cats", self.root) for _ in range(sp.MAX_WAITERS)]
            jobs = {id(j) for j, c in starts if j}
            self.assertEqual(len(jobs), 1)
            with self.assertRaisesRegex(sp.StickerPackError, "waiting"):     # and the crowd on one job is capped
                sp.start_pack_job(client, "cats", self.root)
            return await asyncio.gather(*[j.task for j, c in starts])
        results = asyncio.run(go())
        self.assertEqual(len({r.path for r in results}), 1)
        self.assertEqual(len(client.set_calls), 1)
        self.assertEqual(len(client.downloads), self.N)

    def test_different_sets_are_limited_together(self):
        clients = [FakeClient(n=60) for _ in range(2)]
        total_active = {"now": 0, "peak": 0}
        orig = FakeClient.download_media

        async def counted(self, doc, file=None, thumb=None):
            total_active["now"] += 1
            total_active["peak"] = max(total_active["peak"], total_active["now"])
            try:
                return await orig(self, doc, file=file, thumb=thumb)
            finally:
                total_active["now"] -= 1

        async def go():
            jobs = [sp.start_pack_job(c, f"set{i}", self.root)[0] for i, c in enumerate(clients)]
            await asyncio.gather(*[j.task for j in jobs])
        with patch.object(FakeClient, "download_media", counted):
            asyncio.run(go())
        self.assertLessEqual(total_active["peak"], 3)

    def test_queue_is_capped(self):
        async def go():
            client = FakeClient(n=3, delay=0.05)
            for i in range(sp.MAX_QUEUED_JOBS):
                sp.start_pack_job(client, f"set{i}", self.root)
            with self.assertRaises(sp.StickerPackError):
                sp.start_pack_job(client, "one_too_many", self.root)
            for j in list(sp._inflight.values()):
                j.task.cancel()
            await asyncio.gather(*[j.task for j in list(sp._inflight.values())], return_exceptions=True)
        asyncio.run(go())

    def test_stranger_build_budget_per_hour(self):
        for _ in range(sp.MAX_BUILDS_PER_HOUR):
            self.assertTrue(sp._allow_build())
        with self.assertRaisesRegex(sp.StickerPackError, "last hour"):
            self.run_job(FakeClient(n=3), privileged=False)
        res = self.run_job(FakeClient(n=3), name="owners", privileged=True)     # the owner is not held to it
        self.assertEqual(res.count, 3)

    def test_per_user_rate_limit(self):
        self.assertTrue(all(sp.allow_user_request(7) for _ in range(sp.PER_USER_REQUESTS)))
        self.assertFalse(sp.allow_user_request(7))
        self.assertTrue(sp.allow_user_request(8))


class TestNaiveCodeFails(unittest.TestCase):
    def test_unbounded_gather_breaks_the_concurrency_bound(self):
        """The naive version (all downloads at once) peaks at N; the check in TestScale would fail on it."""
        client = FakeClient(n=150)

        async def naive():
            await asyncio.gather(*[client.download_media(_doc(i), file=os.devnull) for i in range(150)])
        with patch("builtins.open", MagicMock()):
            asyncio.run(naive())
        self.assertGreater(client.peak, 6)


class TestCache(Base):
    def test_hit_costs_nothing_then_revalidates_with_the_hash_then_rebuilds_on_change(self):
        client = FakeClient(n=10)
        first = self.run_job(client)
        self.assertFalse(first.from_cache)
        calls, downloads = len(client.set_calls), len(client.downloads)

        # 1. within SET_VERIFY_TTL: no Telegram call at all
        again = self.run_job(client)
        self.assertTrue(again.from_cache)
        self.assertEqual(again.path, first.path)
        self.assertEqual((len(client.set_calls), len(client.downloads)), (calls, downloads))

        # 2. later: one GetStickerSet carrying the cached hash; unchanged means "not modified", no downloads
        sp._verified.clear()
        again = self.run_job(client)
        self.assertTrue(again.from_cache)
        self.assertEqual(client.set_calls[-1], 111)
        self.assertEqual(len(client.downloads), downloads)

        # 3. the set was updated on Telegram: new hash, rebuilt, new directory
        sp._verified.clear()
        client.hash = 222
        client.n = 11
        rebuilt = self.run_job(client)
        self.assertFalse(rebuilt.from_cache)
        self.assertEqual(rebuilt.count, 11)
        self.assertNotEqual(os.path.dirname(rebuilt.path), os.path.dirname(first.path))
        self.assertEqual(len(client.downloads), downloads + 11)
        self.assertTrue(self.run_job(client).from_cache)

    def test_entry_survives_a_day_and_is_swept_after_ttl(self):
        res = self.run_job(FakeClient(n=3))
        d = os.path.dirname(res.path)
        day_old = time.time() - 86400 - 60
        os.utime(d, (day_old, day_old))
        sp._evict_cache(self.root)
        self.assertTrue(os.path.isdir(d))                       # CACHE_TTL is longer than the promised 24 h
        old = time.time() - sp.CACHE_TTL - 60
        os.utime(d, (old, old))
        sp._evict_cache(self.root)
        self.assertFalse(os.path.isdir(d))

    def test_cache_size_cap_removes_the_oldest_first(self):
        a = self.run_job(FakeClient(n=3), name="seta")
        b = self.run_job(FakeClient(n=3), name="setb")
        os.utime(os.path.dirname(a.path), (time.time() - 500, time.time() - 500))
        with patch.object(sp, "CACHE_MAX_BYTES", os.path.getsize(b.path) + 10):
            sp._evict_cache(self.root)
        self.assertFalse(os.path.exists(a.path))
        self.assertTrue(os.path.exists(b.path))


class TestCacheSettings(Base):
    """2.44.0: STICKER_PACK_CACHE_DAYS / STICKER_PACK_CACHE_MB."""

    def limits(self, **env):
        """(days, MB) as a fresh import of the module reads them."""
        clean = {k: v for k, v in os.environ.items() if not k.startswith("STICKER_PACK_CACHE_")}
        code = "import sticker_packs as s; print(s.CACHE_TTL // 86400, s.CACHE_MAX_BYTES // 1048576)"
        out = subprocess.check_output([sys.executable, "-c", code], env=dict(clean, **env), cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        return tuple(int(x) for x in out.split())

    def test_defaults(self):
        self.assertEqual(self.limits(), (30, 1024))

    def test_overrides(self):
        self.assertEqual(self.limits(STICKER_PACK_CACHE_DAYS="7", STICKER_PACK_CACHE_MB="2048"), (7, 2048))

    def test_bad_values_fall_back_to_the_default(self):
        for bad in ("", "a week", "1.5", "1GB"):
            self.assertEqual(self.limits(STICKER_PACK_CACHE_DAYS=bad, STICKER_PACK_CACHE_MB=bad), (30, 1024), bad)

    def test_values_are_bounded(self):
        self.assertEqual(self.limits(STICKER_PACK_CACHE_DAYS="0", STICKER_PACK_CACHE_MB="-5"), (1, 100))    # never under 24 h
        self.assertEqual(self.limits(STICKER_PACK_CACHE_DAYS="999999", STICKER_PACK_CACHE_MB="99999999"), (3650, 1048576))

    def entries(self, n, age_days, size=1000):
        """n cache entries, the i-th one `age_days(i)` days unused."""
        paths, now = [], time.time()
        for i in range(n):
            d = os.path.join(self.root, f"set{i}", "1")
            os.makedirs(d)
            with open(os.path.join(d, "a.xdc"), "wb") as f:
                f.truncate(size)
            os.utime(d, (now - age_days(i) * 86400, now - age_days(i) * 86400))
            paths.append(d)
        return paths

    def test_eviction_by_age_at_the_default(self):
        young, old = self.entries(2, lambda i: (29, 31)[i])
        sp._evict_cache(self.root)
        self.assertEqual((os.path.isdir(young), os.path.isdir(old)), (True, False))

    def test_eviction_by_size_with_hundreds_of_entries(self):
        paths = self.entries(500, lambda i: (500 - i) / 100, size=10 * 1024 * 1024)    # sparse files; set0 is the oldest
        real_open, opened = open, []

        def spy(*a, **k):
            opened.append(a)
            return real_open(*a, **k)
        with patch("builtins.open", spy):
            sp._evict_cache(self.root)
        kept = [os.path.isdir(p) for p in paths]
        fits = sp.CACHE_MAX_BYTES // (10 * 1024 * 1024)
        self.assertEqual(kept, [False] * (500 - fits) + [True] * fits)
        self.assertEqual(opened, [])          # the sweep stats the entries, it reads none of them


class TestCacheSweep(Base):
    """2.44.0: what stays in the cache, and how often and where the sweep runs."""

    def spy_sweeps(self):
        calls, real = [], sp._evict_cache

        def spy(*a):
            calls.append(threading.current_thread() is threading.main_thread())     # the event loop runs in it
            return real(*a)
        p = patch.object(sp, "_evict_cache", spy)
        p.start()
        self.addCleanup(p.stop)
        return calls

    def test_one_sweep_per_build_off_the_event_loop_none_on_a_hit_or_a_tap(self):
        calls = self.spy_sweeps()
        client = FakeClient(n=3)

        async def two_requesters():
            (job, _), (same, _) = sp.start_pack_job(client, "cats", self.root), sp.start_pack_job(client, "cats", self.root)
            self.assertIs(job, same)
            return await job.task
        res = asyncio.run(two_requesters())
        self.assertEqual(calls, [False])
        with patch.object(sp.os, "scandir", side_effect=AssertionError("walked the cache")):
            self.assertTrue(self.run_job(client).from_cache)                  # a fresh hit
            sp.extract_sticker(self.root, "cats", res.build, 0, self.tmp.name)   # a tap
            sp._verified.clear()
            self.assertTrue(self.run_job(client).from_cache)                  # "not modified"
        self.assertEqual(calls, [False])

    def test_scandir_calls_are_bounded_per_entry(self):
        for i in range(200):
            d = os.path.join(self.root, f"set{i}", "1")
            os.makedirs(d)
            with open(os.path.join(d, "a.xdc"), "wb") as f:
                f.write(b"x")
        real, calls = os.scandir, []

        def spy(path):
            calls.append(path)
            return real(path)
        with patch.object(sp.os, "scandir", spy):
            sp._evict_cache(self.root)
        self.assertEqual(len(calls), 1 + 2 * 200)      # the root, then each set and each build once

    def test_an_updated_set_keeps_only_its_newest_build(self):
        client = FakeClient(n=3)
        first = self.run_job(client)
        sp._verified.clear()
        client.hash = 222
        second = self.run_job(client)
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "cats"))), ["222", "meta.json"])
        self.assertFalse(os.path.exists(first.path))
        sp._verified.clear()
        client.hash, client.title = 333, "Dogs"
        third = self.run_job(client)
        with open(third.path, "rb"):
            pass
        self.assertFalse(os.path.exists(second.path))

    def test_the_same_hash_under_a_new_title_leaves_one_file(self):
        client = FakeClient(n=3)
        client.fail_ids = {1}                          # incomplete: stored with hash 0, built again
        first = self.run_job(client)
        sp._verified.clear()
        client.title = "Dogs"
        second = self.run_job(client)
        self.assertEqual(os.listdir(os.path.dirname(second.path)), [os.path.basename(second.path)])
        self.assertNotEqual(first.path, second.path)

    def test_old_work_dirs_go_and_a_running_one_stays(self):
        self.assertGreater(sp.WORK_TTL, sp.JOB_TIMEOUT)
        old, new = os.path.join(self.root, ".work-old"), os.path.join(self.root, ".work-new")
        for d in (old, new):
            os.makedirs(d)
            open(os.path.join(d, "0.bin"), "wb").close()
        then = time.time() - sp.WORK_TTL - 60
        os.utime(old, (then, then))
        sp._evict_cache(self.root)
        self.assertEqual(os.listdir(self.root), [".work-new"])
        self.assertEqual(os.listdir(new), ["0.bin"])

    def test_the_set_directory_goes_with_its_last_build(self):
        res = self.run_job(FakeClient(n=2))
        old = time.time() - sp.CACHE_TTL - 60
        os.utime(os.path.dirname(res.path), (old, old))
        os.makedirs(os.path.join(self.root, "leftover"))
        open(os.path.join(self.root, "leftover", "meta.json"), "w").close()
        sp._evict_cache(self.root)
        self.assertEqual(os.listdir(self.root), [])

    def test_a_directory_that_vanishes_does_not_end_the_sweep(self):
        old = time.time() - sp.CACHE_TTL - 60
        for name in ("a", "b", "c"):
            d = os.path.join(self.root, name, "1")
            os.makedirs(d)
            os.utime(d, (old, old))
        real = os.scandir
        for gone in (os.path.join(self.root, "a"), os.path.join(self.root, "b", "1")):
            def flaky(path, gone=gone):
                if path == gone:
                    raise FileNotFoundError(path)
                return real(path)
            for name in ("a", "b", "c"):
                d = os.path.join(self.root, name, "1")
                os.makedirs(d, exist_ok=True)
                os.utime(d, (old, old))
            with patch.object(sp.os, "scandir", flaky), patch.object(sp.shutil, "rmtree", wraps=shutil.rmtree) as rm:
                sp._evict_cache(self.root)
            self.assertIn(os.path.join(self.root, "c", "1"), [c.args[0] for c in rm.call_args_list], gone)
            self.assertFalse(os.path.exists(os.path.join(self.root, "c")), gone)


class TestHandler(Base):
    def setUp(self):
        super().setUp()
        self.db = tempfile.TemporaryDirectory()
        self.old_db = database.DB_PATH
        database.DB_PATH = os.path.join(self.db.name, "t.db")
        self.sent, self.reacts = [], []

    def tearDown(self):
        database.DB_PATH = self.old_db
        self.db.cleanup()
        super().tearDown()

    def run_handler(self, client, privileged=False, interval=60.0, rpc=None):
        async def fake_send(b, accid, chat_id, md):
            self.sent.append(md)

        b = MagicMock()
        b.rpc = rpc or MagicMock()
        with patch.object(bot, "userbot_client", client), \
                patch.object(dc_events, "_send_preview_reply", fake_send), \
                patch.object(dc_events, "_react", lambda *a: self.reacts.append(a[3])), \
                patch.object(dc_events, "STICKER_STATUS_INTERVAL", interval):
            asyncio.run(dc_events._async_handle_sticker_pack(b, 1, 10, "cats", 55, privileged=privileged))
        return b

    def deliver(self, *states, wait=600.0):
        """The handler with a real message id, whose state the core reports in this order (the last one stays)."""
        seen = list(states)
        rpc = MagicMock()
        rpc.get_message.side_effect = lambda accid, mid: Message({"state": seen.pop(0) if len(seen) > 1 else seen[0]})

        async def send(b, accid, chat_id, md):
            self.sent.append(md)
            return 901
        b = MagicMock(rpc=rpc)
        real_sleep = asyncio.sleep

        async def no_pause(seconds, *a, **k):
            await real_sleep(0.001)
        with patch.object(bot, "userbot_client", FakeClient(n=3)), patch.object(dc_events, "_send_preview_reply", send), \
                patch.object(dc_events, "_react", lambda *a: self.reacts.append(a[3])), \
                patch.object(dc_events, "PACK_DELIVERY_WAIT", wait), patch.object(dc_events.asyncio, "sleep", no_pause):
            asyncio.run(dc_events._async_handle_sticker_pack(b, 1, 10, "cats", 55))
        return rpc

    def test_the_check_mark_waits_until_the_message_has_left(self):
        rpc = self.deliver(20, 20, 26)
        self.assertEqual(self.reacts, ["☑️"])
        self.assertEqual(rpc.get_message.call_count, 3)
        self.assertEqual(len(self.sent), 1)

    def test_a_refused_message_is_a_failure_and_says_so(self):
        with self.assertLogs("tg_dc_bridge", level="WARNING") as logs:
            self.deliver(20, 24)
        self.assertEqual(self.reacts, ["❌"])
        self.assertIn("not sent", self.sent[-1].text)
        self.assertIsNone(self.sent[-1].file)
        self.assertTrue(any("could not be sent" in line for line in logs.output))

    def test_a_message_that_stays_queued_gets_no_check_mark(self):
        self.deliver(20, wait=0.05)
        self.assertEqual(self.reacts, [])
        self.assertIn("has not accepted", self.sent[-1].text)

    def test_success_sends_the_xdc_with_the_title_and_reacts(self):
        self.run_handler(FakeClient(n=4, title="My Cats"))
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(self.sent[0].file.endswith("My Cats.xdc"))
        self.assertIn("My Cats", self.sent[0].text)
        self.assertEqual(self.reacts, ["☑️"])
        self.assertTrue(os.path.isfile(self.sent[0].file))      # a cached file is kept after the send

    def test_a_long_job_shows_progress_edits_it_and_removes_it(self):
        client = FakeClient(n=40, delay=0.05)
        rpc = MagicMock()
        rpc.send_edit_request.return_value = None
        sent_status = []

        async def fake_status_send(b, accid, chat_id, md):
            sent_status.append(md.text)
            return 77

        async def fake_wait():
            return None

        b = MagicMock(rpc=rpc)
        with patch.object(bot, "userbot_client", client), \
                patch.object(bot, "_dc_send_msg_with_stats", lambda b_, a, c, md: sent_status.append(md.text) or 77), \
                patch.object(dc_events, "_wait_for_global_dc_rate_limit", fake_wait), \
                patch.object(dc_events, "_send_preview_reply", AsyncMock(side_effect=lambda b_, a, c, md: self.sent.append(md))), \
                patch.object(dc_events, "_react", lambda *a: self.reacts.append(a[3])), \
                patch.object(dc_events, "STICKER_STATUS_INTERVAL", 0.05):
            asyncio.run(dc_events._async_handle_sticker_pack(b, 1, 10, "cats", 55))
        self.assertEqual(len(sent_status), 1)                       # one status message, then edits
        self.assertTrue(sent_status[0].startswith("⏳ converting"), sent_status)
        self.assertTrue(rpc.send_edit_request.called)
        self.assertRegex(rpc.send_edit_request.call_args[0][2], r"⏳ converting \(\d+/40\)")
        rpc.delete_messages.assert_called_once_with(1, [77])
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.reacts, ["☑️"])

    def test_a_fast_job_sends_no_status_message(self):
        rpc = MagicMock()
        self.run_handler(FakeClient(n=3), rpc=rpc)
        rpc.send_edit_request.assert_not_called()
        rpc.delete_messages.assert_not_called()

    def test_failure_says_why(self):
        self.run_handler(FakeClient(title="__missing__"))
        self.assertEqual(self.reacts, ["❌"])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("not found", self.sent[0].text)
        self.assertIsNone(self.sent[0].file)

    def test_offline_userbot_is_reported(self):
        self.run_handler(None)
        self.assertEqual(self.reacts, ["❌"])
        self.assertIn("userbot", self.sent[0].text)

    def test_the_daily_file_budget_applies(self):
        calls = []

        async def send(b_, a, c, md):
            calls.append(md)
            if md.file:
                raise dc_events._PreviewBudgetExceeded()
        b = MagicMock()
        with patch.object(bot, "userbot_client", FakeClient(n=2)), patch.object(dc_events, "_send_preview_reply", send), \
                patch.object(dc_events, "_react", lambda *a: self.reacts.append(a[3])):
            asyncio.run(dc_events._async_handle_sticker_pack(b, 1, 10, "cats", 55))
        self.assertEqual(self.reacts, ["⛔"])
        self.assertIn("daily limit", calls[-1].text)


class TestAuditFollowup(Base):
    """Fixes from the Neon audit of PR 16 (each fails on the first version of the code)."""

    def test_scratch_dir_is_inside_the_cache_so_the_final_move_stays_on_one_file_system(self):
        import tempfile as tf
        seen = []
        real = tf.mkdtemp

        def spy(*a, **k):
            d = real(*a, **k)
            seen.append(d)
            return d
        with patch.object(tf, "mkdtemp", spy):
            self.run_job(FakeClient(n=2))
        self.assertTrue(seen and all(os.path.realpath(d).startswith(os.path.realpath(self.root) + os.sep) for d in seen), seen)
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith(".work-")], [])

    def test_eviction_never_deletes_the_entry_just_built(self):
        a = self.run_job(FakeClient(n=3), name="seta")
        b = self.run_job(FakeClient(n=3), name="setb")
        with patch.object(sp, "CACHE_MAX_BYTES", 0):
            sp._evict_cache(self.root, os.path.dirname(b.path))
        self.assertFalse(os.path.exists(a.path))
        self.assertTrue(os.path.exists(b.path))

    def test_the_job_keeps_its_own_fresh_entry_even_when_the_cache_is_over_the_cap(self):
        with patch.object(sp, "CACHE_MAX_BYTES", 0):
            res = self.run_job(FakeClient(n=3))
        self.assertTrue(os.path.isfile(res.path))

    def test_entry_built_by_an_older_app_format_is_not_served(self):
        self.run_job(FakeClient(n=2))
        meta_path = os.path.join(self.root, "cats", "meta.json")
        with open(meta_path) as f:
            meta = json.load(f)
        self.assertEqual(meta["app_format"], sp.APP_FORMAT)
        self.assertIsNotNone(sp._read_cache(self.root, "cats"))
        for old in (sp.APP_FORMAT - 1, None, "2"):   # old format, missing marker (2.41.0), wrong type
            bad = dict(meta)
            if old is None:
                bad.pop("app_format")
            else:
                bad["app_format"] = old
            with open(meta_path, "w") as f:
                json.dump(bad, f)
            self.assertIsNone(sp._read_cache(self.root, "cats"), old)

    def test_meta_json_cannot_point_outside_the_cache(self):
        res = self.run_job(FakeClient(n=2))
        meta_path = os.path.join(self.root, "cats", "meta.json")
        secret = os.path.join(self.tmp.name, "secret.txt")
        with open(secret, "w") as f:
            f.write("x")
        with open(meta_path) as f:
            meta = json.load(f)
        for file_value in (secret, "../../../secret.txt"):
            bad = dict(meta, file=file_value)
            with open(meta_path, "w") as f:
                json.dump(bad, f)
            self.assertIsNone(sp._read_cache(self.root, "cats"), file_value)
        # a symlink inside the cache that leads out of it
        link = os.path.join(os.path.dirname(res.path), "link.xdc")
        os.symlink(secret, link)
        with open(meta_path, "w") as f:
            json.dump(dict(meta, file="link.xdc"), f)
        self.assertIsNone(sp._read_cache(self.root, "cats"))

    def test_unicode_lookalikes_do_not_match_the_link(self):
        for name in ("\u212Aats", "\u017Ftick", "\u0130stanbul", "\u0131stanbul"):   # Kelvin sign, long s, dotted I, dotless i
            self.assertIsNone(sp.parse_sticker_set_link(f"https://t.me/addstickers/{name}"), name)

    def test_budgets_are_checked_before_any_telegram_call(self):
        client = FakeClient(n=3)
        for _ in range(sp.MAX_LOOKUPS_PER_HOUR):
            self.assertTrue(sp._allow_lookup())
        with self.assertRaisesRegex(sp.StickerPackError, "last hour"):
            self.run_job(client, privileged=False)
        self.assertEqual(client.set_calls, [])
        self.assertEqual(self.run_job(client, name="owners", privileged=True).count, 3)

    def test_a_set_that_does_not_exist_is_not_asked_for_again(self):
        client = FakeClient(title="__missing__")
        for _ in range(3):
            with self.assertRaisesRegex(sp.StickerPackError, "not found"):
                self.run_job(client)
        self.assertEqual(len(client.set_calls), 1)

    def test_an_owner_joining_a_strangers_job_is_not_refused_by_the_stranger_limits(self):
        for _ in range(sp.MAX_BUILDS_PER_HOUR):
            sp._allow_build()
        client = FakeClient(n=3)

        async def go():
            stranger, _ = sp.start_pack_job(client, "cats", self.root, privileged=False)
            owner, _ = sp.start_pack_job(client, "cats", self.root, privileged=True)
            self.assertIs(stranger, owner)
            return await owner.task
        self.assertEqual(asyncio.run(go()).count, 3)

    def test_a_pack_with_missing_stickers_is_not_kept_as_up_to_date(self):
        client = FakeClient(n=6)
        client.fail_ids = {2}
        first = self.run_job(client)
        self.assertEqual(first.count, 5)
        downloads = len(client.downloads)
        sp._verified.clear()
        client.fail_ids = set()
        second = self.run_job(client)                     # Telegram's hash is unchanged, but the pack had a hole
        self.assertEqual(client.set_calls[-1], 0)
        self.assertEqual(second.count, 6)
        self.assertEqual(len(client.downloads), downloads + 6)

    def test_a_tall_thin_image_cannot_blow_up_the_icon_or_the_decoder(self):
        from PIL import Image as PI
        buf = io.BytesIO()
        PI.new("RGBA", (1, 30000), (1, 2, 3, 255)).save(buf, format="PNG")
        self.assertIsNone(sp._normalise(buf.getvalue()))                       # longer than MAX_SIDE
        buf = io.BytesIO()
        PI.new("RGBA", (1, 1500), (1, 2, 3, 255)).save(buf, format="PNG")
        item = sp._normalise(buf.getvalue())
        self.assertIsNotNone(item)
        sizes = []
        real_new = PI.new
        with patch.object(PI, "new", lambda mode, size, *a, **k: sizes.append(size) or real_new(mode, size, *a, **k)):
            self.assertIsNotNone(sp._icon(item))
        self.assertTrue(sizes and max(max(sz) for sz in sizes) <= sp.ICON_SIZE, sizes)
        buf = io.BytesIO()
        PI.new("RGBA", (6000, 5000), (1, 2, 3, 255)).save(buf, format="WEBP")
        self.assertIsNone(sp._normalise(buf.getvalue()))                       # over the pixel limit

    def test_an_oversized_document_is_not_downloaded(self):
        client = FakeClient(n=3)
        orig = client.__call__

        class Big(FakeClient):
            async def __call__(self, req):
                res = await FakeClient.__call__(self, req)
                if hasattr(res, "documents"):
                    res.documents[1].size = 5 * 1024 * 1024
                return res
        client = Big(n=3)
        res = self.run_job(client)
        self.assertEqual(sorted(i for i, _ in client.downloads), [0, 2])
        self.assertEqual(res.count, 2)

    def test_cancelled_before_it_started_does_not_leak_a_queue_slot(self):
        async def go():
            job, _ = sp.start_pack_job(FakeClient(n=3), "cats", self.root)
            job.task.cancel()
            await asyncio.gather(job.task, return_exceptions=True)
            return dict(sp._inflight)
        self.assertEqual(asyncio.run(go()), {})

    def test_a_telegram_that_stops_answering_ends_the_job_early(self):
        client = FakeClient(n=60, delay=0.5)
        with patch.object(sp, "DOWNLOAD_TIMEOUT", 0.05):
            with self.assertRaisesRegex(sp.StickerPackError, "not answering"):
                self.run_job(client)
        self.assertLess(len(client.downloads), 20)       # not one wait per sticker for the whole set

    def test_the_download_timeout_outlasts_telethons_flood_sleep(self):
        self.assertGreater(sp.DOWNLOAD_TIMEOUT, 60)       # userbot.py: flood_sleep_threshold=60
        self.assertGreater(sp.SET_TIMEOUT, 60)

    def test_downloads_share_the_userbots_semaphore(self):
        import rpc_proxy

        async def go():
            sem = rpc_proxy._get_download_semaphore()
            return sp._semaphores()[1] is sem
        self.assertTrue(asyncio.run(go()))


class TestPackByteBudget(unittest.TestCase):
    def setUp(self):
        dc_events._pack_bytes.clear()
        self.addCleanup(dc_events._pack_bytes.clear)

    def test_packs_have_a_budget_of_their_own(self):
        with tempfile.NamedTemporaryFile(suffix=".xdc") as f:
            f.write(b"x" * 1000)
            f.flush()
            before = dc_events._preview_bytes_today()

            async def send(counting_as_pack):
                dc_events._preview_privileged.set(False)
                dc_events._counting_as_pack.set(counting_as_pack)
                await dc_events._send_preview_reply(MagicMock(), 1, 10, SimpleNamespace(file=f.name))
            with patch.object(dc_events, "STICKER_PACK_DAILY_BYTES", 2500), patch.object(bot, "_dc_send_msg_with_stats", lambda *a: 1), \
                    patch.object(dc_events, "_wait_for_global_dc_rate_limit", AsyncMock()):
                asyncio.run(send(True))
                asyncio.run(send(True))
                with self.assertRaises(dc_events._PreviewBudgetExceeded):
                    asyncio.run(send(True))                       # the third pack is over the pack budget
                self.assertEqual(dc_events._preview_bytes_today(), before)      # previews are not used up by packs
                asyncio.run(send(False))                          # and go on
            self.assertEqual(dc_events._pack_bytes_today(), 2000)


class TestHandlerBudgets(TestHandler):
    def test_a_stranger_is_stopped_before_any_telegram_call_when_the_byte_budget_is_used_up(self):
        client = FakeClient(n=5)
        with patch.object(dc_events, "_pack_bytes_today", lambda: dc_events.STICKER_PACK_DAILY_BYTES):
            self.run_handler(client, privileged=False)
        self.assertEqual(client.set_calls, [])
        self.assertEqual(self.reacts, ["⛔"])

    def test_a_stranger_is_stopped_when_the_global_reply_budget_is_used_up(self):
        client = FakeClient(n=5)
        with patch.object(dc_events, "allow_command_reply", lambda: False):
            self.run_handler(client, privileged=False)
        self.assertEqual(client.set_calls, [])
        self.assertEqual(self.reacts, ["⛔"])

    def test_the_owner_is_not_held_to_them(self):
        client = FakeClient(n=3)
        with patch.object(dc_events, "_pack_bytes_today", lambda: dc_events.STICKER_PACK_DAILY_BYTES), patch.object(dc_events, "allow_command_reply", lambda: False):
            self.run_handler(client, privileged=True)
        self.assertEqual(self.reacts, ["☑️"])

    def test_reactions_run_off_the_event_loop(self):
        import threading
        threads = []
        client = FakeClient(n=2)

        async def fake_send(b, accid, chat_id, md):
            pass
        with patch.object(bot, "userbot_client", client), patch.object(dc_events, "_send_preview_reply", fake_send), \
                patch.object(dc_events, "_react", lambda *a: threads.append(threading.current_thread())):
            asyncio.run(dc_events._async_handle_sticker_pack(MagicMock(), 1, 10, "cats", 55, privileged=True))
        self.assertTrue(threads)
        self.assertNotIn(threading.main_thread(), threads)


class TestSetThumbnailIcon(Base):
    def _icon_color(self, res):
        with zipfile.ZipFile(res.path) as zf:
            im = Image.open(io.BytesIO(zf.read("icon.png"))).convert("RGBA")
        self.assertEqual(im.size, (sp.ICON_SIZE, sp.ICON_SIZE))
        return im.getpixel((sp.ICON_SIZE // 2, sp.ICON_SIZE // 2))[:3]

    def test_the_sets_own_thumbnail_is_the_icon(self):
        client = FakeClient(n=3)
        client.thumb_version = 7
        client.thumb_bytes = _webp((0, 255, 0, 255), (100, 100))
        res = self.run_job(client)
        self.assertEqual(len(client.thumb_calls), 1)               # one extra download, however many stickers
        loc, dc = client.thumb_calls[0]
        self.assertEqual((loc.thumb_version, dc), (7, 2))
        self.assertEqual(loc.stickerset.short_name, "cats")
        r, g, b = self._icon_color(res)
        self.assertTrue(g > 240 and r < 15 and b < 15, (r, g, b))

    def test_no_thumbnail_uses_the_first_sticker(self):
        client = FakeClient(n=3)                                     # thumb_version None
        res = self.run_job(client)
        self.assertEqual(client.thumb_calls, [])
        self.assertEqual(self._icon_color(res), (0, 40, 90))         # sticker 0 of FakeClient

    def test_a_failed_or_bad_thumbnail_uses_the_first_sticker(self):
        for fail, data in ((True, None), (False, b"not an image"), (False, None)):
            client = FakeClient(n=3)
            client.thumb_version, client.thumb_fail, client.thumb_bytes = 7, fail, data
            res = self.run_job(client, name=f"s{fail}{bool(data)}")
            self.assertEqual(res.count, 3)
            self.assertEqual(self._icon_color(res), (0, 40, 90))

    def test_animated_set_does_not_use_the_thumbnail_file(self):
        client = FakeClient(n=3)
        client.thumb_version, client.thumb_bytes = 7, _webp((0, 255, 0, 255))
        orig = FakeClient.__call__

        async def animated(self, req):
            res = await orig(self, req)
            res.set.animated = True
            return res
        with patch.object(FakeClient, "__call__", animated):
            res = self.run_job(client)
        self.assertEqual(client.thumb_calls, [])
        self.assertEqual(self._icon_color(res), (0, 40, 90))

    def test_an_oversized_thumbnail_is_refused(self):
        client = FakeClient(n=3)
        buf = io.BytesIO()
        Image.new("RGBA", (30000, 1), (0, 255, 0, 255)).save(buf, format="PNG")
        client.thumb_version, client.thumb_bytes = 7, buf.getvalue()
        res = self.run_job(client)
        self.assertEqual(self._icon_color(res), (0, 40, 90))


class TestTrigger(unittest.TestCase):
    def _fire(self, text, from_id=99, admin=False, allow=True):
        import dc_helpers
        dc_helpers._privilege_cache.clear()
        mock_bot = MagicMock()
        mock_bot.has_command.return_value = False
        mock_bot.rpc.get_basic_chat_info.return_value = {"type": 1}
        ev = MagicMock()
        ev.command = None
        ev.msg.chat_id, ev.msg.from_id, ev.msg.id, ev.msg.text = 10, from_id, 55, text
        loop = MagicMock()
        loop.is_running.return_value = True
        scheduled, reacts = [], []
        handler = MagicMock(return_value="coro")
        with patch.object(bot, "main_loop", loop), patch.object(bot, "_async_handle_sticker_pack", handler), \
                patch.object(bot, "_async_handle_direct_tg_post", MagicMock()) as direct, \
                patch.object(bot, "_is_dc_admin", return_value=admin), patch.object(bot, "_dc_subadmin_fp", return_value=None), \
                patch.object(sp, "allow_user_request", return_value=allow), \
                patch("dc_events.asyncio.run_coroutine_threadsafe", lambda c, l: scheduled.append(c) if c == "coro" else c.close()), \
                patch.object(dc_events, "_react", lambda *a: reacts.append(a[3])):
            dc_events.handle_dc_message(mock_bot, 1, ev)
        return handler, scheduled, reacts, direct

    def test_a_bare_link_starts_a_job(self):
        handler, scheduled, reacts, direct = self._fire("https://t.me/addstickers/Cats")
        handler.assert_called_once_with(unittest.mock.ANY, 1, 10, "Cats", 55, privileged=False)
        self.assertEqual(scheduled, ["coro"])
        self.assertEqual(reacts, ["⏳"])
        direct.assert_not_called()

    def test_a_link_inside_text_does_nothing(self):
        handler, scheduled, reacts, _ = self._fire("see https://t.me/addstickers/Cats now")
        handler.assert_not_called()
        self.assertEqual(scheduled, [])

    def test_over_the_per_user_limit_is_refused_with_a_reaction(self):
        handler, scheduled, reacts, _ = self._fire("t.me/addstickers/Cats", allow=False)
        handler.assert_not_called()
        self.assertEqual(reacts, ["⛔"])

    def test_the_owner_is_not_rate_limited(self):
        handler, scheduled, reacts, _ = self._fire("t.me/addstickers/Cats", admin=True, allow=False)
        handler.assert_called_once()
        self.assertEqual(handler.call_args.kwargs, {"privileged": True})


if __name__ == "__main__":
    unittest.main()
