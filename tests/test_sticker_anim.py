"""2.43.0: .tgs and .webm stickers become animated WebP, relayed and in sticker packs.

The converter runs for real here (its own process, rlottie, the ffmpeg of imageio-ffmpeg) on small stickers
made by the test. The queue tests replace only the child process, and bound what a pack or a burst costs:
converter processes, how many at once, one per sticker however many ask. The relay tests use the real types
of python-telegram-bot, Telethon and deltachat2."""
import asyncio
import datetime
import gzip
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot
import database
import dc_events
import security
import sticker_anim as anim
import sticker_packs as sp
import sticker_worker as worker
import tg_events
from PIL import Image
from telethon.tl import types as tl

from test_sticker_packs import Base


def lottie(seconds=2.0, fr=60, size=512, **extra) -> dict:
    """A half-transparent red square that moves to the right: enough to see motion and alpha."""
    frames = int(seconds * fr)
    shape = {"ty": "gr", "it": [
        {"ty": "rc", "p": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [200, 200]}, "r": {"a": 0, "k": 0}},
        {"ty": "fl", "c": {"a": 0, "k": [1, 0, 0, 1]}, "o": {"a": 0, "k": 50}},
        {"ty": "tr", "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]}, "s": {"a": 0, "k": [100, 100]},
         "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100}}]}
    layer = {"ddd": 0, "ind": 1, "ty": 4, "sr": 1, "ip": 0, "op": frames, "st": 0, "ao": 0, "shapes": [shape],
             "ks": {"o": {"a": 0, "k": 100}, "r": {"a": 0, "k": 0}, "a": {"a": 0, "k": [0, 0, 0]}, "s": {"a": 0, "k": [100, 100, 100]},
                    "p": {"a": 1, "k": [{"t": 0, "s": [120, 256, 0], "i": {"x": 1, "y": 1}, "o": {"x": 0, "y": 0}},
                                        {"t": frames, "s": [390, 256, 0]}]}}}
    return {"v": "5.5.2", "fr": fr, "ip": 0, "op": frames, "w": size, "h": size, "nm": "t", "assets": [], "layers": [layer], **extra}


def tgs(data=None) -> bytes:
    return gzip.compress(json.dumps(data if data is not None else lottie()).encode())


_WEBM = None


def webm() -> bytes:
    """A 1 s VP9 video with an alpha plane, as a Telegram video sticker: left half opaque green, right half clear."""
    global _WEBM
    if _WEBM is None:
        import imageio_ffmpeg
        im = Image.new("RGBA", (512, 384), (0, 0, 0, 0))
        im.paste((0, 200, 0, 255), (0, 0, 256, 384))
        with tempfile.TemporaryDirectory() as d:
            out = os.path.join(d, "a.webm")
            subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgba", "-s", "512x384",
                            "-r", "30", "-i", "pipe:0", "-c:v", "libvpx-vp9", "-pix_fmt", "yuva420p", "-b:v", "200k", out],
                           input=im.tobytes() * 30, check=True)
            with open(out, "rb") as f:
                _WEBM = f.read()
    return _WEBM


def frames_of(blob: bytes) -> list:
    out = []
    with Image.open(io.BytesIO(blob)) as im:
        assert im.format == "WEBP"
        for i in range(getattr(im, "n_frames", 1)):
            im.seek(i)
            out.append(im.convert("RGBA"))
    return out


def run_converter(kind, data, max_bytes=anim.MAX_BYTES):
    """The real child process: (exit status, output bytes or None)."""
    async def go():
        with tempfile.TemporaryDirectory() as d:
            src, out = os.path.join(d, "in"), os.path.join(d, "out.webp")
            with open(src, "wb") as f:
                f.write(data)
            code = await anim.run_worker(kind, src, out, max_bytes)
            if os.path.isfile(out):
                with open(out, "rb") as f:
                    return code, f.read()
            return code, None
    return asyncio.run(go())


class AnimBase(unittest.TestCase):
    """A cache of its own for every test."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = os.path.join(self.tmp.name, "anim")
        p = patch.object(anim, "cache_root", lambda: self.cache)
        p.start()
        self.addCleanup(p.stop)
        anim._last_sweep = None

    def source(self, data: bytes, name="s.tgs") -> str:
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as f:
            f.write(data)
        return path


class TestConverter(unittest.TestCase):
    def test_tgs_becomes_an_animated_webp_with_straight_alpha(self):
        code, blob = run_converter("tgs", tgs())
        self.assertEqual(code, 0)
        self.assertLessEqual(len(blob), anim.MAX_BYTES)
        frames = frames_of(blob)
        self.assertGreater(len(frames), 20)          # 2 s at the top rung
        self.assertEqual(frames[0].size, (384, 384))
        self.assertEqual(frames[0].getpixel((2, 2))[3], 0)                       # the background stays clear
        r, g, b, a = frames[0].getpixel((90, 192))                               # inside the square at the start
        self.assertAlmostEqual(a, 128, delta=16)
        self.assertGreater(r, 220)                   # premultiplied colours would give ~128 here
        self.assertLess(g, 40)
        self.assertNotEqual(frames[0].tobytes(), frames[-1].tobytes())           # it moves

    def test_video_sticker_keeps_its_alpha_and_shape(self):
        code, blob = run_converter("webm", webm())
        self.assertEqual(code, 0)
        self.assertLessEqual(len(blob), anim.MAX_BYTES)
        frames = frames_of(blob)
        self.assertEqual(frames[0].size, (384, 288))                             # 4:3 kept
        self.assertEqual(frames[0].getpixel((360, 140))[3], 0)                   # ffmpeg's own VP9 decoder would give 255
        self.assertEqual(frames[0].getpixel((60, 140))[3], 255)

    def test_one_that_cannot_fit_is_refused_not_truncated(self):
        code, blob = run_converter("tgs", tgs(), max_bytes=200)
        self.assertEqual((code, blob), (worker.EXIT_UNFIT, None))

    def test_bombs_and_junk_are_refused(self):
        bomb = gzip.compress(b'{"w":1,"x":"' + b"A" * (50 * 1024 * 1024) + b'"}')
        self.assertLess(len(bomb), worker.MAX_INPUT_BYTES)
        cases = {
            "inflates to 50 MB": bomb,
            "not gzip": b"hello",
            "not json": gzip.compress(b"\x00\x01"),
            "nested to death": gzip.compress(b"[" * 200000),
            "image asset": tgs(lottie(assets=[{"id": "a", "p": "../../../etc/passwd", "u": "", "w": 10, "h": 10}])),
            "embedded image": tgs(lottie(assets=[{"id": "a", "p": "data:image/png;base64,AAAA", "e": 1}])),
            "an hour long": tgs(lottie(seconds=3600)),
            "no size": tgs({"layers": []}),
            "huge": os.urandom(worker.MAX_INPUT_BYTES + 1),
        }
        for name, data in cases.items():
            with self.subTest(name):
                started = time.monotonic()
                self.assertEqual(run_converter("tgs", data), (worker.EXIT_BAD, None))
                self.assertLess(time.monotonic() - started, 15)
        self.assertEqual(run_converter("webm", b"\x1aE\xdf\xa3junk"), (worker.EXIT_BAD, None))
        self.assertEqual(run_converter("webm", tgs()), (worker.EXIT_BAD, None))

    def test_the_converter_gets_nothing_of_the_bots_environment(self):
        with patch.dict(os.environ, {"TELEGRAM_TOKEN": "secret", "DB_PATH": "/x"}):
            env = anim._child_env("/tmp/w")
        self.assertNotIn("TELEGRAM_TOKEN", env)
        self.assertNotIn("DB_PATH", env)

    def test_only_the_vp9_decoder_and_matroska_reader_are_allowed(self):
        cmd = worker.ffmpeg_command("ffmpeg", "in", 384, 24)
        self.assertEqual(cmd[cmd.index("-codec_whitelist") + 1], "libvpx-vp9")
        self.assertEqual(cmd[cmd.index("-format_whitelist") + 1], "matroska,webm")
        self.assertEqual(cmd[cmd.index("-protocol_whitelist") + 1], "file,pipe")


class TestLadder(unittest.TestCase):
    def fake(self, bytes_per_cost):
        tried = []

        def encode(rung):
            tried.append(rung)
            return b"x" * int(worker.cost(rung) * bytes_per_cost)
        return tried, encode

    def test_a_light_sticker_takes_one_encode(self):
        tried, encode = self.fake(10)
        worker.fit_ladder(encode, 250_000)
        self.assertEqual(tried, [worker.RUNGS[0]])

    def test_a_heavy_one_jumps_down_instead_of_trying_every_rung(self):
        tried, encode = self.fake(110)            # the top rung is about 4 times too big
        blob = worker.fit_ladder(encode, 250_000)
        self.assertLessEqual(len(blob), 250_000)
        self.assertLessEqual(len(tried), 2)

    def test_it_ends_at_the_last_rung(self):
        tried, encode = self.fake(10_000)
        with self.assertRaises(worker.Unfit):
            worker.fit_ladder(encode, 250_000)
        self.assertEqual(tried[-1], worker.RUNGS[-1])
        self.assertLessEqual(len(tried), len(worker.RUNGS))


class FakeWorker:
    """In place of the converter process: counts the calls and how many run at once."""

    def __init__(self, delay=0.003, code=0, blob=b"RIFF\x00\x00\x00\x00WEBPfake"):
        self.delay, self.code, self.blob = delay, code, blob
        self.calls, self.order = 0, []
        self.active = self.peak = 0

    async def __call__(self, kind, src, dst, max_bytes=anim.MAX_BYTES):
        self.calls += 1
        with open(src, "rb") as f:
            self.order.append(f.read())
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await asyncio.sleep(self.delay)
            if self.code == 0:
                with open(dst, "wb") as f:
                    f.write(self.blob)
            return self.code
        finally:
            self.active -= 1


class TestQueueAndCache(AnimBase):
    def test_150_stickers_and_their_repeats(self):
        fake = FakeWorker()

        async def go():
            jobs = [anim.convert("tgs", self.source(str(i % 150).encode(), f"{i}.tgs"), f"ub-{i % 150}") for i in range(600)]
            first = await asyncio.gather(*jobs)
            again = await asyncio.gather(*[anim.relay_file(self.source(b"x"), f"ub-{i}") for i in range(150)])
            return first, again
        with patch.object(anim, "run_worker", fake):
            first, again = asyncio.run(go())
        self.assertEqual(fake.calls, 150)                       # one per sticker, never one per request
        self.assertLessEqual(fake.peak, anim.CONVERT_PARALLEL)
        self.assertTrue(all(first) and all(again))
        for path in again:
            os.unlink(path)
        self.assertEqual([n for n in os.listdir(self.cache) if n.startswith(".work-")], [])

    def test_a_relayed_sticker_goes_ahead_of_a_pack(self):
        fake = FakeWorker(delay=0.02)

        async def go():
            pack = [asyncio.ensure_future(anim.convert("tgs", self.source(f"pack{i}".encode(), f"p{i}.tgs"), f"ub-{i}")) for i in range(20)]
            while fake.calls < anim.CONVERT_PARALLEL:
                await asyncio.sleep(0.001)
            out = await anim.relay_file(self.source(b"relay", "r.tgs"), "bot-r")
            os.unlink(out)
            done_at = fake.order.index(b"relay")
            await asyncio.gather(*pack)
            return done_at
        with patch.object(anim, "run_worker", fake):
            self.assertLessEqual(asyncio.run(go()), 2 * anim.CONVERT_PARALLEL)

    def test_a_full_queue_sends_the_original_at_once(self):
        fake = FakeWorker(delay=0.3)

        async def go():
            tasks = [asyncio.ensure_future(anim.relay_file(self.source(str(i).encode(), f"{i}.tgs"), f"bot-{i}")) for i in range(anim.MAX_RELAY_WAITING)]
            await asyncio.sleep(0.05)
            started = time.monotonic()
            extra = await anim.relay_file(self.source(b"x", "x.tgs"), "bot-extra")
            took = time.monotonic() - started
            for out in await asyncio.gather(*tasks):
                os.unlink(out)
            return extra, took
        with patch.object(anim, "run_worker", fake):
            extra, took = asyncio.run(go())
        self.assertIsNone(extra)
        self.assertLess(took, 0.25)
        self.assertEqual(fake.calls, anim.MAX_RELAY_WAITING)

    def test_a_slow_one_is_not_waited_for_but_still_fills_the_cache(self):
        fake = FakeWorker(delay=0.3)

        async def go():
            src = self.source(b"slow")
            self.assertIsNone(await anim.relay_file(src, "bot-slow"))
            os.unlink(src)                       # the caller sends and deletes its file
            for _ in range(200):
                if (await anim.cached("bot-slow"))[0]:
                    break
                await asyncio.sleep(0.01)
            return await anim.relay_file(self.source(b"slow"), "bot-slow")
        with patch.object(anim, "run_worker", fake), patch.object(anim, "RELAY_WAIT", 0.05):
            out = asyncio.run(go())
        self.assertTrue(out.endswith(".webp"))
        os.unlink(out)
        self.assertEqual(fake.calls, 1)

    def test_a_failure_is_remembered_for_a_day(self):
        fake = FakeWorker(code=worker.EXIT_UNFIT)

        async def go():
            return [await anim.relay_file(self.source(b"big"), "bot-big") for _ in range(5)]
        with patch.object(anim, "run_worker", fake):
            self.assertEqual(asyncio.run(go()), [None] * 5)
            self.assertEqual(fake.calls, 1)
            fail = os.path.join(self.cache, f"{anim.CACHE_VERSION}-bot-big.fail")
            old = time.time() - anim.FAIL_TTL - 1
            os.utime(fail, (old, old))
            asyncio.run(go())
        self.assertEqual(fake.calls, 2)

    def test_a_cancelled_pack_job_stops_its_conversions(self):
        fake = FakeWorker(delay=0.2)

        async def go():
            tasks = [asyncio.ensure_future(anim.convert("tgs", self.source(str(i).encode(), f"{i}.tgs"), f"ub-{i}")) for i in range(30)]
            await asyncio.sleep(0.05)
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await asyncio.sleep(0.3)
            return anim._state().inflight, anim._state().slots.free
        with patch.object(anim, "run_worker", fake):
            inflight, free = asyncio.run(go())
        self.assertLessEqual(fake.calls, anim.CONVERT_PARALLEL)
        self.assertEqual(inflight, {})
        self.assertEqual(free, anim.CONVERT_PARALLEL)

    def test_a_hung_converter_is_killed(self):
        async def go():
            with patch.object(anim, "TIMEOUT", 0.05):
                return await anim.relay_file(self.source(tgs()), "bot-hung")
        self.assertIsNone(asyncio.run(go()))

    def test_switched_off_by_the_environment(self):
        fake = FakeWorker()
        with patch.object(anim, "run_worker", fake), patch.dict(os.environ, {"STICKER_ANIMATION": "0"}):
            self.assertIsNone(asyncio.run(anim.relay_file(self.source(b"x"), "bot-x")))
        self.assertEqual(fake.calls, 0)

    def test_the_event_loop_keeps_running_during_a_real_conversion(self):
        async def go():
            ticks, last, worst = 0, time.monotonic(), 0.0
            task = asyncio.ensure_future(anim.relay_file(self.source(tgs()), "bot-real"))
            while not task.done():
                await asyncio.sleep(0.01)
                now = time.monotonic()
                worst, last, ticks = max(worst, now - last), now, ticks + 1
            return await task, ticks, worst
        out, ticks, worst = asyncio.run(go())
        self.assertIsNotNone(out)
        with open(out, "rb") as f:
            self.assertGreater(len(frames_of(f.read())), 20)
        os.unlink(out)
        self.assertGreater(ticks, 3)
        self.assertLess(worst, 0.5)

    # ---- finding 2: a sticker never holds up more than its own message -----------------------------------
    def test_somebody_queued_behind_means_no_waiting(self):
        fake = FakeWorker(delay=0.3)

        async def go():
            crowded = asyncio.Event()
            anim.waiting_room.set((7, crowded))
            asyncio.get_running_loop().call_later(0.05, crowded.set)      # the next message of the chat arrives
            started = time.monotonic()
            first = await anim.relay_file(self.source(b"a"), "bot-a")
            took_first = time.monotonic() - started
            started = time.monotonic()
            second = await anim.relay_file(self.source(b"b"), "bot-b")     # and it is still waiting
            took_second = time.monotonic() - started
            while anim._state().inflight:
                await asyncio.sleep(0.01)
            return first, took_first, second, took_second, (await anim.cached("bot-a"))[0], (await anim.cached("bot-b"))[0]
        with patch.object(anim, "run_worker", fake):
            first, t1, second, t2, a, b = asyncio.run(go())
        self.assertEqual((first, second), (None, None))
        self.assertLess(t1, 0.25)
        self.assertLess(t2, 0.1)
        self.assertTrue(a and b)                      # the cache is filled for the next time

    def test_after_running_out_of_patience_a_chat_does_not_wait_for_a_minute(self):
        fake = FakeWorker(delay=0.2)

        async def go():
            anim.waiting_room.set((8, asyncio.Event()))
            await anim.relay_file(self.source(b"a"), "bot-a")
            started = time.monotonic()
            await anim.relay_file(self.source(b"b"), "bot-b")
            same_chat = time.monotonic() - started
            anim.waiting_room.set((9, asyncio.Event()))
            started = time.monotonic()
            await anim.relay_file(self.source(b"c"), "bot-c")
            return same_chat, time.monotonic() - started
        anim._slow_chats.clear()
        self.addCleanup(anim._slow_chats.clear)
        with patch.object(anim, "run_worker", fake), patch.object(anim, "RELAY_WAIT", 0.1):
            same_chat, other_chat = asyncio.run(go())
        self.assertLess(same_chat, 0.05)
        self.assertGreaterEqual(other_chat, 0.09)       # another chat still gets its patience

    def test_a_relay_that_needs_a_queued_pack_sticker_moves_it_up(self):
        fake = FakeWorker(delay=0.02)

        async def go():
            pack = [asyncio.ensure_future(anim.convert("tgs", self.source(f"pack{i}".encode(), f"p{i}.tgs"), f"ub-{i}")) for i in range(20)]
            while fake.calls < anim.CONVERT_PARALLEL:
                await asyncio.sleep(0.001)
            out = await anim.relay_file(self.source(b"pack19", "r.tgs"), "ub-19")        # the last one in the queue
            os.unlink(out)
            done_at = fake.order.index(b"pack19")
            await asyncio.gather(*pack)
            return done_at, fake.calls
        with patch.object(anim, "run_worker", fake):
            done_at, calls = asyncio.run(go())
        self.assertLessEqual(done_at, 2 * anim.CONVERT_PARALLEL)
        self.assertEqual(calls, 20)

    # ---- finding 8: a fault of the moment is not remembered like a bad file -----------------------------
    def test_a_timeout_is_forgotten_after_ten_minutes_a_bad_file_after_a_day(self):
        for code, ttl in ((-1, anim.FAIL_TTL_TRANSIENT), (worker.EXIT_IO, anim.FAIL_TTL_TRANSIENT), (-9, anim.FAIL_TTL_TRANSIENT),
                          (worker.EXIT_BAD, anim.FAIL_TTL), (worker.EXIT_UNFIT, anim.FAIL_TTL)):
            with self.subTest(code=code):
                key = f"bot-{code + 100}"
                fake = FakeWorker(delay=0, code=code)
                with patch.object(anim, "run_worker", fake):
                    asyncio.run(anim.relay_file(self.source(b"x"), key))
                    marker = os.path.join(self.cache, f"{anim.CACHE_VERSION}-{key}.fail")
                    for age, expected in ((ttl - 5, 1), (ttl + 5, 2)):
                        old = time.time() - age
                        os.utime(marker, (old, old))
                        asyncio.run(anim.relay_file(self.source(b"x"), key))
                        self.assertEqual(fake.calls, expected, age)

    # ---- finding 1: the converter's output is not trusted --------------------------------------------
    def test_only_a_plain_webp_file_is_taken_from_the_converter(self):
        secret = self.source(b"RIFF\x00\x00\x00\x00WEBPthe database", "bridge.db")

        def link(dst):
            os.symlink(secret, dst)

        def hard(dst):
            os.link(secret, dst)

        def junk(dst):
            with open(dst, "wb") as f:
                f.write(b"SQLite format 3")

        def fifo(dst):
            os.mkfifo(dst)
        for n, plant in enumerate((link, hard, junk, fifo)):
            with self.subTest(plant.__name__):
                async def convert(kind, src, dst, max_bytes=anim.MAX_BYTES):
                    plant(dst)
                    return 0
                with patch.object(anim, "run_worker", convert):
                    self.assertIsNone(asyncio.run(anim.relay_file(self.source(b"x"), f"bot-planted{n}")))

    # ---- finding 6: back to Telegram as what it was ------------------------------------------------------
    def test_a_converted_sticker_goes_back_to_telegram_as_the_original(self):
        import relay
        blob = moving_webp(64, 3)
        fake = FakeWorker(delay=0, blob=blob)
        source = tgs()
        with patch.object(anim, "run_worker", fake):
            out = asyncio.run(anim.relay_file(self.source(source), "bot-back"))
        self.addCleanup(os.unlink, out)
        tg = MagicMock()
        sent = []

        async def send_sticker(chat_id, sticker, **kw):
            sent.append((sticker.name, sticker.read()))
            return MagicMock(message_id=5)
        tg.bot.send_sticker = send_sticker
        tg.bot.send_message = AsyncMock(return_value=MagicMock(message_id=6))
        with patch.object(bot, "tg_app", tg), patch.object(bot, "_get_tg_chat_desc", str), patch("relay.database.save_message_map"):
            asyncio.run(relay._send_sticker_to_tg(-100, 1, 10, out, "Ann", None))
        self.assertTrue(sent[0][0].endswith(".tgs"), sent[0][0])
        self.assertEqual(sent[0][1], source)
        # a picture of Delta Chat's own stays what it is
        self.assertIsNone(anim.original_of(self.source(moving_webp(32, 2), "own.webp")))
        # a pack's smaller version of it still knows where it came from
        smaller = moving_webp(48, 2)
        anim._remember_smaller(blob, smaller)
        self.assertTrue(anim.original_of(self.source(smaller, "small.webp")).endswith(".tgs"))

    def test_the_sweep_drops_the_unused_and_the_excess(self):
        os.makedirs(self.cache)
        for name, age in (("1-old.webp", anim.CACHE_TTL + 5), ("1-a.webp", 300), ("1-b.webp", 200), ("1-c.webp", 100)):
            path = os.path.join(self.cache, name)
            with open(path, "wb") as f:
                f.write(b"x" * 100)
            os.utime(path, (time.time() - age,) * 2)
        with patch.object(anim, "CACHE_MAX_BYTES", 250):
            anim.sweep(force=True)
        self.assertEqual(sorted(os.listdir(self.cache)), ["1-b.webp", "1-c.webp"])


# ---- the relay paths, with the real library types --------------------------------------------------------
def tl_sticker_document(doc_id: int, mime: str, size: int = 1000) -> tl.Document:
    return tl.Document(id=doc_id, access_hash=1, file_reference=b"", date=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
                       mime_type=mime, size=size, dc_id=2,
                       attributes=[tl.DocumentAttributeSticker(alt="😀", stickerset=tl.InputStickerSetEmpty()), tl.DocumentAttributeImageSize(w=512, h=512)])


class TestRelayedStickers(AnimBase):
    def setUp(self):
        super().setUp()
        self.db = os.path.join(self.tmp.name, "bot.db")
        p = patch.object(database, "DB_PATH", self.db)
        p.start()
        self.addCleanup(p.stop)
        database.init_db()
        security._processed_tg_msgs.clear()
        security._rate_limits.clear()
        self.sent = []

    def send(self, bot_, accid, chat, msg_data):
        with open(msg_data.file, "rb") as f:
            self.sent.append((chat, msg_data.viewtype, msg_data.filename, msg_data.file, f.read()))
        return 500 + len(self.sent)

    def group_update(self, data: bytes, animated: bool, video: bool, chats=(132,)):
        from telegram import Sticker, Update
        update = Update.de_json({"update_id": 1, "message": {
            "message_id": 7, "date": int(time.time()), "chat": {"id": -100, "type": "supergroup", "title": "g"},
            "from": {"id": 5, "is_bot": False, "first_name": "Ann"},
            "sticker": {"file_id": "f", "file_unique_id": "AgADuniq", "width": 512, "height": 512, "is_animated": animated,
                        "is_video": video, "type": "regular", "file_size": len(data)}}}, MagicMock(defaults=None))

        async def download(custom_path=None, **kw):
            with open(custom_path, "wb") as f:
                f.write(data)
        tg_file = MagicMock()
        tg_file.download_to_drive = download
        with patch.object(Sticker, "get_file", AsyncMock(return_value=tg_file)), \
             patch("database.get_dc_chats", return_value=list(chats)), \
             patch.object(bot, "dc_bot_instance", MagicMock()), patch.object(bot, "dc_accid", 1), \
             patch.object(bot, "_dc_send_msg_with_stats", self.send), \
             patch("tg_events._wait_for_global_dc_rate_limit", AsyncMock()), patch("tg_events.track_dc_outgoing"):
            asyncio.run(tg_events.handle_tg_message(update, MagicMock()))

    def test_a_group_tgs_sticker_arrives_as_a_moving_sticker_in_every_chat(self):
        self.group_update(tgs(), animated=True, video=False, chats=(132, 133))
        self.assertEqual([s[:3] for s in self.sent], [(132, "Sticker", "sticker.webp"), (133, "Sticker", "sticker.webp")])
        self.assertGreater(len(frames_of(self.sent[0][4])), 20)
        self.assertFalse(os.path.exists(self.sent[0][3]))              # the temp file is gone
        self.assertTrue(os.path.isfile(os.path.join(self.cache, f"{anim.CACHE_VERSION}-bot-AgADuniq.webp")))

    def test_a_group_video_sticker_becomes_a_sticker_not_a_video(self):
        self.group_update(webm(), animated=False, video=True)
        self.assertEqual(self.sent[0][1:3], ("Sticker", "sticker.webp"))

    def test_what_cannot_be_converted_goes_out_as_before(self):
        self.group_update(b"not a tgs", animated=True, video=False)
        self.assertEqual(self.sent[0][1:3], ("Sticker", "sticker.tgs"))
        self.assertEqual(self.sent[0][4], b"not a tgs")
        security._processed_tg_msgs.clear()
        self.sent.clear()
        anim_fail = FakeWorker(code=worker.EXIT_UNFIT)
        with patch.object(anim, "run_worker", anim_fail), patch.object(anim, "cached", AsyncMock(return_value=(None, False))):
            self.group_update(webm(), animated=False, video=True)
        self.assertEqual(self.sent[0][1:3], ("Video", "sticker.webm"))

    def test_a_slow_sticker_in_one_chat_does_not_fill_the_update_pool(self):
        from telegram import Sticker, Update

        def update(n, chat, sticker):
            message = {"message_id": n, "date": int(time.time()), "chat": {"id": chat, "type": "supergroup", "title": "g"},
                       "from": {"id": 5, "is_bot": False, "first_name": "Ann"}}
            if sticker:
                message["sticker"] = {"file_id": f"f{n}", "file_unique_id": f"AgAD{n}", "width": 512, "height": 512,
                                      "is_animated": True, "is_video": False, "type": "regular", "file_size": 3}
            else:
                message["text"] = f"text {n}"
            return Update.de_json({"update_id": n, "message": message}, MagicMock(defaults=None))

        async def download(custom_path=None, **kw):
            with open(custom_path, "wb") as f:
                f.write(b"tgs")
        tg_file = MagicMock()
        tg_file.download_to_drive = download
        order = []

        def send(bot_, accid, chat, md):
            order.append(md.text or md.viewtype)
            return 500 + len(order)

        async def go():
            started = time.monotonic()
            jobs = [tg_events.handle_tg_message(update(n, -100, True), MagicMock()) for n in range(1, 13)]
            await asyncio.gather(*jobs)
            return time.monotonic() - started
        anim._slow_chats.clear()
        self.addCleanup(anim._slow_chats.clear)
        with patch.object(Sticker, "get_file", AsyncMock(return_value=tg_file)), patch("database.get_dc_chats", return_value=[132]), \
             patch.object(bot, "dc_bot_instance", MagicMock()), patch.object(bot, "dc_accid", 1), \
             patch.object(bot, "_dc_send_msg_with_stats", send), patch("tg_events._wait_for_global_dc_rate_limit", AsyncMock()), \
             patch("tg_events.track_dc_outgoing"), patch("tg_events._is_rate_limited", return_value=False), \
             patch.object(anim, "run_worker", FakeWorker(delay=2.0)), patch.object(anim, "RELAY_WAIT", 1.0):
            took = asyncio.run(go())
        self.assertEqual(len(order), 12)
        self.assertLess(took, 1.0)           # before: 12 stickers x the wait, holding the chat lock and 12 update slots

    def test_a_static_sticker_is_not_touched(self):
        fake = FakeWorker()
        with patch.object(anim, "run_worker", fake):
            self.group_update(b"RIFF....WEBP", animated=False, video=False)
        self.assertEqual(self.sent[0][1:3], ("Sticker", "sticker.webp"))
        self.assertEqual(fake.calls, 0)

    def test_a_userbot_sticker(self):
        import relay
        msg = tl.Message(id=9, peer_id=tl.PeerChannel(42), date=datetime.datetime.now(datetime.timezone.utc), message="",
                         media=tl.MessageMediaDocument(document=tl_sticker_document(77001, "application/x-tgsticker")))

        async def download_media(media, file=None, **kw):
            with open(file, "wb") as f:
                f.write(tgs())
            return file
        client = MagicMock()
        client.is_connected.return_value = True
        client.download_media = download_media
        rpc_bot = MagicMock()

        def send_msg(accid, chat, msg_data):
            return self.send(None, accid, chat, msg_data)
        rpc_bot.rpc.send_msg.side_effect = send_msg
        with patch.object(bot, "userbot_client", client), patch.object(bot, "dc_bot_instance", rpc_bot), patch.object(bot, "dc_accid", 1), \
             patch("relay._wait_for_global_dc_rate_limit", AsyncMock()), patch("relay.track_dc_outgoing"):
            asyncio.run(relay._relay_userbot_message(123, msg, display_author="Ann"))
        self.assertEqual(self.sent[0][1:3], ("Sticker", "sticker.webp"))
        self.assertGreater(len(frames_of(self.sent[0][4])), 20)
        self.assertTrue(os.path.isfile(os.path.join(self.cache, f"{anim.CACHE_VERSION}-ub-77001.webp")))


class TestShrink(unittest.TestCase):
    def test_the_share_leaves_small_stickers_alone(self):
        self.assertIsNone(sp._share([10, 20, 30], 60))
        self.assertEqual(sp._share([10, 200, 300], 110), 50)
        self.assertEqual(sp._share([300, 300, 300], 300), 100)
        self.assertEqual(sp._share([5], 0), 0)

    def test_a_pause_stays_a_pause(self):
        imgs = [Image.new("RGBA", (384, 384), (i * 20, 0, 0, 255)) for i in range(11)]
        source = worker.encode_webp(imgs, [1000] + [100] * 10, 75, 100)        # 2 s, half of it standing still
        code, blob = run_converter("webp", source, max_bytes=len(source) * 2)
        self.assertEqual(code, 0)
        durations = []
        with Image.open(io.BytesIO(blob)) as im:
            for i in range(im.n_frames):
                im.seek(i)
                im.load()
                durations.append(im.info["duration"])
        self.assertAlmostEqual(sum(durations), 2000, delta=20)
        self.assertGreaterEqual(durations[0], 900)           # sampling by frame number would give it 1/11 of the time

    def test_the_target_size_is_honoured_or_the_smallest_result_returned(self):
        source = moving_webp(160, 12, noise=True)
        code, blob = run_converter("webp", source, max_bytes=len(source) * 3 // 4)
        self.assertEqual(code, 0)
        self.assertLessEqual(len(blob), len(source) * 3 // 4)
        code, floor = run_converter("webp", source, max_bytes=100)          # not reachable
        self.assertEqual(code, 0)
        self.assertLess(len(floor), len(blob))
        self.assertGreater(len(frames_of(floor)), 1)


class TestPackLimitSetting(unittest.TestCase):
    def limit(self, **env):
        code = "import bot; print(bot.MAX_STICKER_PACK_SIZE // 1024 // 1024, bot.MAX_ATTACHMENT_SIZE // 1024 // 1024)"
        clean = {k: v for k, v in os.environ.items() if k not in ("MAX_STICKER_PACK_SIZE_MB", "MAX_ATTACHMENT_SIZE_MB")}
        out = subprocess.run([sys.executable, "-c", code], cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             env={**clean, "DB_PATH": ":memory:", **env}, capture_output=True, text=True, check=True)
        return tuple(int(v) for v in out.stdout.split()[-2:])

    def test_default_20_and_the_smaller_of_the_two_limits(self):
        self.assertEqual(self.limit(), (20, 50))
        self.assertEqual(self.limit(MAX_STICKER_PACK_SIZE_MB="100"), (50, 50))
        self.assertEqual(self.limit(MAX_STICKER_PACK_SIZE_MB="30"), (30, 50))
        self.assertEqual(self.limit(MAX_ATTACHMENT_SIZE_MB="10"), (10, 10))
        self.assertEqual(self.limit(MAX_STICKER_PACK_SIZE_MB=""), (20, 50))


# ---- sticker packs ---------------------------------------------------------------------------------------
class PackClient:
    """The userbot for a set of animated and video stickers, with real Telethon documents."""

    def __init__(self, n=150, video_every=10, bad=()):
        self.n, self.video_every, self.bad = n, video_every, set(bad)
        self.set_calls, self.downloads = 0, []

    def is_connected(self):
        return True

    async def __call__(self, req):
        self.set_calls += 1
        docs = [tl_sticker_document(9000 + i, "video/webm" if i % self.video_every == 0 else "application/x-tgsticker") for i in range(self.n)]
        sset = tl.StickerSet(id=1, access_hash=1, title="Moving", short_name="moving", count=self.n, hash=5)
        return tl.messages.StickerSet(set=sset, packs=[], keywords=[], documents=docs)

    async def download_media(self, doc, file=None, thumb=None):
        self.downloads.append((doc.id, thumb))
        with open(file, "wb") as f:
            if thumb is None:
                f.write(b"bad" if doc.id in self.bad else b"sticker %d" % doc.id)
            else:
                buf = io.BytesIO()
                Image.new("RGBA", (64, 64), (1, 2, 3, 255)).save(buf, format="WEBP")
                f.write(buf.getvalue())
        return file


def moving_webp(size=256, frames=8, noise=False) -> bytes:
    imgs = [Image.frombytes("RGBA", (size, size), os.urandom(size * size * 4)) if noise else Image.new("RGBA", (size, size), (i * 30, 0, 0, 255))
            for i in range(frames)]
    return worker.encode_webp(imgs, [100] * frames, 75, 100)


class TestAnimatedPack(Base, AnimBase):
    def setUp(self):
        AnimBase.setUp(self)
        anim_tmp = self.tmp
        Base.setUp(self)
        self.addCleanup(anim_tmp.cleanup)

    def build(self, client, **kw):
        return self.run_job(client, "moving", **kw)

    def test_150_animated_stickers_cost_150_conversions_once(self):
        fake = FakeWorker(blob=moving_webp(64, 3))
        client = PackClient(150)
        with patch.object(anim, "run_worker", fake):
            res = self.build(client)
            self.assertEqual((res.count, fake.calls), (150, 150))
            self.assertLessEqual(fake.peak, anim.CONVERT_PARALLEL)
            self.assertEqual(sorted(d for d, _ in client.downloads), [9000 + i for i in range(150)])   # no preview downloads
            self.assertEqual(client.set_calls, 1)
            self.assertNotIn("previews", dict(res.notes))
            with zipfile.ZipFile(res.path) as zf:
                self.assertEqual(len(frames_of(zf.read("s/150.webp"))), 3)        # still animated inside the app
                self.assertEqual(Image.open(io.BytesIO(zf.read("icon.png"))).size, (128, 128))
            # the same stickers in a rebuilt pack: nothing is downloaded or converted again
            import shutil
            shutil.rmtree(self.root)
            sp._inflight.clear(); sp._verified.clear()
            again = PackClient(150)
            self.build(again)
        self.assertEqual((fake.calls, again.downloads), (150, []))

    def test_what_fails_is_shown_as_the_still_preview(self):
        fake = FakeWorker(delay=0, blob=moving_webp(64, 3))

        async def picky(kind, src, dst, max_bytes=anim.MAX_BYTES):
            with open(src, "rb") as f:
                bad = f.read() == b"bad"
            return worker.EXIT_UNFIT if bad else await fake(kind, src, dst, max_bytes)
        client = PackClient(10, bad={9003, 9004})
        with patch.object(anim, "run_worker", picky):
            res = self.build(client)
        self.assertEqual(res.count, 10)
        self.assertEqual(dict(res.notes), {"previews": 2})
        self.assertIn("could not be converted", sp.describe_notes(res)[0])
        self.assertEqual(sorted(d for d, t in client.downloads if t == -1), [9003, 9004])
        with zipfile.ZipFile(res.path) as zf:
            self.assertEqual(len(frames_of(zf.read("s/4.webp"))), 1)
            self.assertEqual(len(frames_of(zf.read("s/1.webp"))), 3)

    def test_over_the_limit_the_big_animations_are_reduced_and_none_is_dropped(self):
        big, small = moving_webp(160, 12, noise=True), moving_webp(64, 3)
        self.assertGreater(len(big), 200 * 1024)
        client = PackClient(6, video_every=1000)

        async def convert(kind, src, dst, max_bytes=anim.MAX_BYTES):
            if kind == "webp":
                return await real(kind, src, dst, max_bytes)          # the real re-encoder
            with open(src, "rb") as f:
                i = int(f.read().split()[1]) - 9000
            with open(dst, "wb") as f:
                f.write(big if i < 4 else small)
            return 0
        real = anim.run_worker
        limit = sp.XDC_OVERHEAD + 4 * 320 * 1024 + 2 * len(small)      # noise cannot go below ~250 KB
        with patch.object(anim, "run_worker", convert):
            res = self.build(client, max_bytes=limit)
        self.assertEqual(res.count, 6)
        self.assertEqual(dict(res.notes), {"reduced": 4})
        self.assertIn("4 animations were reduced in quality", sp.describe_notes(res)[0])
        self.assertLessEqual(os.path.getsize(res.path), limit)
        with zipfile.ZipFile(res.path) as zf:
            for n in range(1, 5):
                blob = zf.read(f"s/{n}.webp")
                self.assertLess(len(blob), len(big))
                self.assertGreater(len(frames_of(blob)), 1)
            self.assertEqual(zf.read("s/5.webp"), small)          # the small ones are not touched

    def test_150_over_the_limit_are_reduced_two_at_a_time(self):
        head = b"RIFF\x00\x00\x00\x00WEBP"
        fake = FakeWorker()
        sizes = []

        async def convert(kind, src, dst, max_bytes=anim.MAX_BYTES):
            if kind == "webp":
                sizes.append(max_bytes)
                fake.blob = head + b"r" * (min(max_bytes, 3999) - len(head))
            else:
                fake.blob = moving_webp(64, 3) + b"\0" * 4000
            return await fake(kind, src, dst, max_bytes)
        limit = sp.XDC_OVERHEAD + 150 * 3000
        with patch.object(anim, "run_worker", convert), patch.object(sp, "_icon", lambda item: None):
            res = self.build(PackClient(150), max_bytes=limit)
        self.assertEqual(res.count, 150)
        self.assertEqual(len(sizes), 150)                       # one more pass each, never a loop
        self.assertEqual(set(sizes), {3000})
        self.assertLessEqual(fake.peak, anim.CONVERT_PARALLEL)
        self.assertEqual(dict(res.notes), {"reduced": 150})

    def test_stickers_are_dropped_only_when_reducing_is_not_enough(self):
        blob = moving_webp(64, 3)

        async def convert(kind, src, dst, max_bytes=anim.MAX_BYTES):
            if kind == "webp":
                return worker.EXIT_UNFIT                  # nothing gets smaller
            with open(dst, "wb") as f:
                f.write(blob + b"\0" * 100_000)
            return 0
        with patch.object(anim, "run_worker", convert):
            res = self.build(PackClient(6), max_bytes=sp.XDC_OVERHEAD + 3 * 100_500)
        self.assertEqual(dict(res.notes), {"dropped": 3})

    def test_previews_for_a_passing_fault_do_not_make_a_complete_pack(self):
        def meta():
            with open(os.path.join(self.root, "moving", "meta.json")) as f:
                return json.load(f)
        for code, expected_hash in ((-1, 0), (worker.EXIT_BAD, 5)):          # a timeout, a bad file
            with self.subTest(code=code):
                import shutil
                shutil.rmtree(self.root, ignore_errors=True)
                shutil.rmtree(anim.cache_root(), ignore_errors=True)
                sp._inflight.clear(); sp._verified.clear()
                with patch.object(anim, "run_worker", FakeWorker(delay=0, code=code)):
                    res = self.build(PackClient(3))
                self.assertEqual(dict(res.notes), {"previews": 3})
                self.assertEqual(meta()["hash"], expected_hash)               # 0: Telegram never says "not modified"

    def test_an_app_built_under_another_limit_is_not_served(self):
        fake = FakeWorker(delay=0, blob=moving_webp(64, 3))
        client = PackClient(3)
        with patch.object(anim, "run_worker", fake):
            big = self.build(client, max_bytes=50 * 1024 * 1024)
            self.assertTrue(self.build(client, max_bytes=50 * 1024 * 1024).from_cache)
            self.assertEqual(client.set_calls, 1)
            smaller = self.build(client, max_bytes=20 * 1024 * 1024)       # fresh in the cache, but built under 50 MB
            self.assertEqual((smaller.from_cache, client.set_calls), (False, 2))
            self.assertNotEqual(smaller.build, big.build)
            self.assertTrue(self.build(client, max_bytes=20 * 1024 * 1024).from_cache)
            # a tap on the app that was sent does not depend on the limit
            with tempfile.TemporaryDirectory() as d:
                self.assertTrue(sp.extract_sticker(self.root, "moving", smaller.build, 0, d))
            # an entry of a release that did not record the limit
            meta_path = os.path.join(self.root, "moving", "meta.json")
            with open(meta_path) as f:
                meta = json.load(f)
            del meta["limit"]
            with open(meta_path, "w") as f:
                json.dump(meta, f)
            sp._verified.clear()
            self.assertFalse(self.build(client, max_bytes=20 * 1024 * 1024).from_cache)

    def test_switched_off_packs_hold_previews_as_before(self):
        fake = FakeWorker()
        client = PackClient(5)
        with patch.object(anim, "run_worker", fake), patch.dict(os.environ, {"STICKER_ANIMATION": "0"}):
            res = self.build(client)
        self.assertEqual((fake.calls, dict(res.notes)), (0, {"previews": 5}))
        self.assertEqual({t for _, t in client.downloads}, {-1})

    def test_a_tap_sends_the_moving_sticker(self):
        with patch.object(anim, "run_worker", FakeWorker(delay=0, blob=moving_webp(64, 3))):
            res = self.build(PackClient(3))
        with tempfile.TemporaryDirectory() as d:
            path = sp.extract_sticker(self.root, "moving", res.build, 1, d)
            self.assertTrue(path.endswith(".webp"))
            with open(path, "rb") as f:
                self.assertEqual(len(frames_of(f.read())), 3)


if __name__ == "__main__":
    unittest.main()
