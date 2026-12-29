"""2.45.0: an animated WebP sent as a sticker in Delta Chat becomes a Telegram video sticker (.webm, VP9 with
alpha). Any member of a bridged group can send such a file, so the bounds are checked here: too large is refused
from the chunk headers before anything is decoded, one conversion per file however often it is sent, and a
message never waits longer than a relayed sticker does.

The converter runs for real where its result is looked at; the queue tests replace only the child process."""
import asyncio
import io
import os
import random
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot
import relay
import sticker_anim as anim
import sticker_worker as worker
from PIL import Image
from telegram.error import BadRequest

from test_sticker_anim import AnimBase, FakeWorker, run_converter

WEBM = b"\x1aE\xdf\xa3fake"


def animation(frames, ms=100, **save) -> bytes:
    out = io.BytesIO()
    frames[0].save(out, "WEBP", save_all=True, append_images=frames[1:], duration=ms, loop=0, **save)
    return out.getvalue()


def moving(width=400, height=300, count=20, ms=100) -> bytes:
    """An opaque red square moving right over a clear background; the last frame is blue."""
    frames = []
    for i in range(count):
        im = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        left = (width // 2) * i // count
        im.paste((0, 0, 230, 255) if i == count - 1 else (230, 0, 0, 255), (left, height // 4, left + width // 4, height // 2))
        frames.append(im)
    return animation(frames, ms, lossless=True)


def headers(width, height, durations, padding=0) -> bytes:
    """An animated WebP made of chunk headers only: there is nothing in it that could be decoded."""
    def chunk(tag, payload):
        return tag + struct.pack("<I", len(payload)) + payload + b"\0" * (len(payload) & 1)

    def number(value):
        return value.to_bytes(3, "little")
    body = chunk(b"VP8X", bytes([0x02, 0, 0, 0]) + number(width - 1) + number(height - 1))
    body += chunk(b"ANIM", bytes(6))
    for ms in durations:
        body += chunk(b"ANMF", number(0) + number(0) + number(width - 1) + number(height - 1) + number(ms) + b"\0")
    if padding:
        body += chunk(b"XMP ", bytes(padding))
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WEBP" + body


OVERSIZED = {
    "too many bytes": headers(512, 512, [100] * 10, padding=worker.WEBP_MAX_INPUT_BYTES),
    "too wide": headers(worker.WEBP_MAX_SIDE + 1, 16, [100] * 10),
    "too tall": headers(16, 16000, [100] * 10),
    "too many frames": headers(64, 64, [11] * (worker.WEBP_MAX_FRAMES + 1)),
    "too long": headers(64, 64, [2000] * 6),
    "too many pixels": headers(1024, 1024, [20] * 100),
}


def video(blob: bytes) -> tuple:
    """(what ffmpeg says about the file, the decoded frames with alpha)."""
    import imageio_ffmpeg
    exe = imageio_ffmpeg.get_ffmpeg_exe()
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "a.webm")
        with open(path, "wb") as f:
            f.write(blob)
        info = subprocess.run([exe, "-hide_banner", "-i", path], capture_output=True, text=True).stderr
        raw = subprocess.run([exe, "-loglevel", "error", "-c:v", "libvpx-vp9", "-i", path, "-fps_mode", "passthrough",
                              "-c:v", "pam", "-pix_fmt", "rgba", "-f", "image2pipe", "pipe:1"], capture_output=True, check=True).stdout
    return info, worker.read_pam(io.BytesIO(raw), 1000)


def seconds(info: str) -> float:
    h, m, s = info.split("Duration: ")[1].split(",")[0].split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


class TestVideoSticker(unittest.TestCase):
    def convert(self, data):
        code, blob = run_converter("vsticker", data)
        self.assertEqual(code, 0)
        return blob

    def test_what_telegram_asks_of_a_video_sticker(self):
        blob = self.convert(moving())                       # 400x300, 2 s
        self.assertLessEqual(len(blob), 256_000)
        info, frames = video(blob)
        self.assertIn("Video: vp9", info)
        self.assertNotIn("Audio:", info)
        self.assertIn("30 fps", info)
        self.assertAlmostEqual(seconds(info), 2.0, delta=0.05)
        self.assertEqual({f.size for f in frames}, {(512, 384)})             # one side exactly 512
        self.assertEqual(len(frames), 60)
        self.assertEqual(frames[0].getpixel((500, 20))[3], 0)                # the background stays clear
        self.assertGreater(frames[0].getpixel((60, 130))[3], 240)
        self.assertLess(frames[-1].getpixel((60, 130))[3], 16)               # it moved

    def test_a_tall_one_has_its_height_at_512(self):
        _, frames = video(self.convert(moving(100, 200, 5)))
        self.assertEqual(frames[0].size, (256, 512))

    def test_longer_than_three_seconds_is_sped_up_then_cut(self):
        for name, data, last_is_blue in (("5 s: all of it, faster", moving(64, 64, 50), True),
                                         ("9 s: twice as fast, the first 6 s", moving(64, 64, 90), False)):
            with self.subTest(name):
                info, frames = video(self.convert(data))
                self.assertLessEqual(seconds(info), 3.0)
                self.assertEqual(len(frames), 90)
                # the last source frame is the only blue one
                blue = any(p[2] > 150 and p[0] < 90 and p[3] > 200 for p in frames[-1].get_flattened_data())
                self.assertEqual(blue, last_is_blue)

    def test_the_worst_the_bounds_let_through_still_fits(self):
        rnd = random.Random(7)

        def noise():
            small = Image.frombytes("RGB", (43, 43), rnd.randbytes(43 * 43 * 3))
            return small.resize((512, 512), Image.Resampling.BICUBIC).convert("RGBA")
        data = animation([noise() for _ in range(90)], 33, quality=30, method=2)
        self.assertEqual(worker.webp_refusal(len(data), worker.webp_info(data)), "")
        started = time.monotonic()
        blob = self.convert(data)
        self.assertLess(time.monotonic() - started, anim.TIMEOUT)
        self.assertLessEqual(len(blob), anim.MAX_BYTES)
        self.assertLessEqual(seconds(video(blob)[0]), 3.0)

    def test_a_broken_file_is_refused(self):
        for name, data in (("headers only", headers(64, 64, [100] * 3)), ("not a WebP", b"RIFF....WEBPjunk" * 4),
                           ("cut in half", moving()[:len(moving()) // 2])):
            with self.subTest(name):
                self.assertEqual(run_converter("vsticker", data), (worker.EXIT_BAD, None))

    def test_the_header_reading(self):
        self.assertEqual(worker.webp_info(moving(40, 30, 5, ms=70)), (40, 30, True, 5, 350))
        self.assertEqual(worker.webp_info(headers(8, 8, [0, 10, 11])), (8, 8, True, 3, 211))     # as browsers play it
        for kwargs in ({"lossless": True}, {"quality": 50}):
            for mode in ("RGB", "RGBA"):
                with self.subTest(mode=mode, **kwargs):
                    out = io.BytesIO()
                    Image.new(mode, (123, 45), 200 if mode == "L" else (1, 2, 3, 128)[:len(mode)]).save(out, "WEBP", **kwargs)
                    self.assertEqual(worker.webp_info(out.getvalue()), (123, 45, False, 0, 0))
        for junk in (b"", b"RIFF", b"RIFF\0\0\0\0WEBPVP8X" + bytes(4), os.urandom(100)):
            self.assertIsNone(worker.webp_info(junk))


class TestBounds(AnimBase):
    def test_an_oversized_file_is_refused_before_anything_is_decoded(self):
        for name, data in OVERSIZED.items():
            with self.subTest(name):
                self.assertNotEqual(worker.webp_refusal(len(data), worker.webp_info(data)), "")
                path = self.source(data, "big.webp")
                fake = FakeWorker(blob=WEBM)
                # in the bot: no converter process, nothing opened as a picture
                with patch.object(anim, "run_worker", fake), patch.object(Image, "open", side_effect=AssertionError("decoded")):
                    self.assertIsNone(asyncio.run(anim.video_sticker(path)))
                self.assertEqual(fake.calls, 0)
                # and the converter refuses it on its own, also before Pillow sees it
                with patch.object(Image, "open", side_effect=AssertionError("decoded")), \
                        self.assertRaisesRegex(ValueError, "."):
                    worker.convert("vsticker", path, anim.MAX_BYTES, self.tmp.name)


class TestRelayedAnimatedWebp(AnimBase):
    def setUp(self):
        super().setUp()
        self.data = moving(64, 64, 4)
        anim._slow_chats.clear()
        self.addCleanup(anim._slow_chats.clear)

    def telegram(self):
        tg, self.sent = MagicMock(), []

        async def send_sticker(chat_id, sticker, **kw):
            self.sent.append(("sticker", chat_id, os.path.splitext(sticker.name)[1], sticker.read()))
            return MagicMock(message_id=5)

        async def send_photo(chat_id, photo, **kw):
            self.sent.append(("photo", chat_id, os.path.splitext(photo.name)[1], photo.read()))
            return MagicMock(message_id=6)
        tg.bot.send_sticker, tg.bot.send_photo = send_sticker, send_photo
        tg.bot.send_message = AsyncMock(return_value=MagicMock(message_id=7))
        return tg

    def relay(self, tg, *sends):
        """Each send is (tg chat, file), all scheduled at once, as messages from Delta Chat arrive."""
        relay._tg_send_locks.clear()

        async def go():
            await asyncio.gather(*[relay.async_relay_to_tg(chat, 1, 10 + n, path, "Ann", None, True, False, False, "Sticker")
                                   for n, (chat, path) in enumerate(sends)])
            while anim._state().inflight:
                await asyncio.sleep(0.01)
        with patch.object(bot, "tg_app", tg), patch.object(bot, "_get_tg_chat_desc", str), patch("relay.database.save_message_map"):
            asyncio.run(go())

    def test_it_arrives_as_a_video_sticker(self):
        tg = self.telegram()
        self.relay(tg, (-100, self.source(self.data, "s.webp")))
        self.assertEqual(self.sent[0][:3], ("sticker", -100, ".webm"))
        self.assertEqual(len(video(self.sent[0][3])[1]), 12)              # 4 frames of 100 ms at 30 fps
        tg.bot.send_message.assert_awaited_once()                           # the sender's name

    def test_one_conversion_however_often_it_is_sent(self):
        tg, fake = self.telegram(), FakeWorker(delay=0.05, blob=WEBM)
        with patch.object(anim, "run_worker", fake):
            self.relay(tg, *[(-100 - n, self.source(self.data, f"{n}.webp")) for n in range(10)])   # at once, 10 chats
            self.relay(tg, *[(-100, self.source(self.data, "again.webp"))] * 5)                     # and later
        self.assertEqual(fake.calls, 1)
        self.assertEqual([s[:3:2] for s in self.sent], [("sticker", ".webm")] * 15)

    def test_a_failure_is_cached_too_and_the_message_goes_as_before(self):
        tg, fake = self.telegram(), FakeWorker(code=worker.EXIT_BAD)
        with patch.object(anim, "run_worker", fake):
            for _ in range(3):
                self.relay(tg, (-100, self.source(self.data, "s.webp")))
        self.assertEqual(fake.calls, 1)
        self.assertEqual(self.sent, [("photo", -100, ".webp", self.data)] * 3)

    def test_an_oversized_one_goes_as_before(self):
        tg, fake = self.telegram(), FakeWorker()
        with patch.object(anim, "run_worker", fake):
            for name, data in OVERSIZED.items():
                with self.subTest(name):
                    self.relay(tg, (-100, self.source(data, "big.webp")))
                    self.assertEqual(self.sent[-1][0], "photo")
        self.assertEqual(fake.calls, 0)

    def test_telegram_refuses_it(self):
        tg, fake = self.telegram(), FakeWorker(blob=WEBM)
        tg.bot.send_sticker = AsyncMock(side_effect=BadRequest("wrong video"))
        with patch.object(anim, "run_worker", fake):
            self.relay(tg, (-100, self.source(self.data, "s.webp")))
        tg.bot.send_sticker.assert_awaited_once()
        self.assertEqual(self.sent, [("photo", -100, ".webp", self.data)])

    def test_switched_off(self):
        tg, fake = self.telegram(), FakeWorker()
        with patch.object(anim, "run_worker", fake), patch.dict(os.environ, {"STICKER_ANIMATION": "0"}):
            self.relay(tg, (-100, self.source(self.data, "s.webp")))
        self.assertEqual((fake.calls, self.sent[0][0]), (0, "photo"))

    def test_a_slow_conversion_does_not_hold_the_message_longer_than_a_relay_waits(self):
        tg, fake = self.telegram(), FakeWorker(delay=0.5, blob=WEBM)
        with patch.object(anim, "run_worker", fake), patch.object(anim, "RELAY_WAIT", 0.1):
            started = time.monotonic()
            relay._tg_send_locks.clear()
            took = []

            async def go():
                await relay.async_relay_to_tg(-100, 1, 10, self.source(self.data, "s.webp"), "Ann", None, True, False, False, "Sticker")
                took.append(time.monotonic() - started)
                while anim._state().inflight:
                    await asyncio.sleep(0.01)
            with patch.object(bot, "tg_app", tg), patch.object(bot, "_get_tg_chat_desc", str), patch("relay.database.save_message_map"):
                asyncio.run(go())
            self.assertLess(took[0], 0.4)
            self.assertEqual(self.sent[0][0], "photo")
            self.relay(tg, (-100, self.source(self.data, "s.webp")))         # the cache was filled
        self.assertEqual((self.sent[-1][0], fake.calls), ("sticker", 1))

    def test_a_burst_does_not_pile_up(self):
        tg, fake = self.telegram(), FakeWorker(delay=0.2, blob=WEBM)
        different = [moving(64, 64, 3, ms=50 + n) for n in range(30)]
        with patch.object(anim, "run_worker", fake):
            started = time.monotonic()
            self.relay(tg, *[(-100, self.source(data, f"{n}.webp")) for n, data in enumerate(different)])   # one chat
            took = time.monotonic() - started
        self.assertLessEqual(fake.calls, anim.MAX_RELAY_WAITING + 1)      # the rest are not queued at all
        self.assertLessEqual(fake.peak, anim.CONVERT_PARALLEL)
        self.assertEqual(len(self.sent), 30)                              # no message is lost
        # somebody waits behind every message but the last, so none waits; what is left is the converter's queue
        self.assertLess(took, 0.2 * (anim.MAX_RELAY_WAITING + 1) / anim.CONVERT_PARALLEL + 1.5)

    def test_the_event_loop_keeps_running(self):
        async def go():
            worst, last = 0.0, time.monotonic()
            task = asyncio.ensure_future(anim.video_sticker(self.source(moving(512, 512, 30), "s.webp")))
            while not task.done():
                await asyncio.sleep(0.01)
                now = time.monotonic()
                worst, last = max(worst, now - last), now
            return await task, worst
        out, worst = asyncio.run(go())
        self.assertIsNotNone(out)
        self.assertTrue(out.endswith(".webm"), out)
        self.assertLess(worst, 0.5)


class TestStaticWebp(unittest.TestCase):
    """A static sticker has one side of exactly 512 px; what Delta Chat sends need not."""

    def sent_size(self, size, fmt):
        tg, sizes = MagicMock(), []

        async def send_sticker(chat_id, sticker, **kw):
            with Image.open(io.BytesIO(sticker.read())) as im:
                sizes.append((im.format, im.size))
            return MagicMock(message_id=5)
        tg.bot.send_sticker = send_sticker
        tg.bot.send_message = AsyncMock(return_value=MagicMock(message_id=6))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s." + fmt)
            Image.new("RGBA", size, (1, 2, 3, 128)).save(path)
            with patch.object(bot, "tg_app", tg), patch.object(bot, "_get_tg_chat_desc", str), patch("relay.database.save_message_map"):
                asyncio.run(relay._send_sticker_to_tg(-100, 1, 10, path, "Ann", None))
        return sizes[0]

    def test_a_huge_canvas_is_not_opened(self):
        huge = b"RIFF" + struct.pack("<I", 22) + b"WEBPVP8L" + struct.pack("<I", 10) + b"\x2f" + struct.pack("<I", 0x3FFF | 0x3FFF << 14) + bytes(5)
        self.assertEqual(worker.webp_info(huge)[:3], (16384, 16384, False))
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "s.webp")
            with open(path, "wb") as f:
                f.write(huge)
            with patch.object(Image, "open", side_effect=AssertionError("opened")):
                self.assertEqual(asyncio.run(relay._sticker_file_for_tg(path)), (None, False))

    def test_the_sides(self):
        for size, expected in (((512, 512), (512, 512)), ((200, 512), (200, 512)), ((1024, 600), (512, 300)),
                               ((200, 100), (512, 256))):
            for fmt in ("webp", "png"):
                with self.subTest(size=size, fmt=fmt):
                    self.assertEqual(self.sent_size(size, fmt), ("WEBP", expected))


if __name__ == "__main__":
    unittest.main()
