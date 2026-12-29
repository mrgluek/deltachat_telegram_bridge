"""2.45.0: what one member of a bridged group can cost. Everything here comes from Delta Chat, from anybody:
what is decoded inside the bot, how much converter time a chat gets, how long its other messages wait, what
happens when Telegram does not answer, and what stays on disk."""
import asyncio
import io
import os
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot
import dc_events
import httpx
import imaging
import relay
import sticker_anim as anim
import sticker_worker as worker
from PIL import Image
from telegram.error import BadRequest, NetworkError, TimedOut

from dc_snapshot import snapshot
from test_dc_snapshot import relayed, sent, telegram
from test_sticker_anim import AnimBase, FakeWorker, tgs
from test_video_sticker import WEBM, headers, moving


def picture(path, size, mode="RGB") -> str:
    Image.new(mode, size, 1).save(path)
    return path


class TestStaticStickerBounds(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def path(self, name):
        return os.path.join(self.tmp.name, name)

    def refused(self, path):
        """Not converted, and nothing of it decoded or resampled."""
        boom = MagicMock(side_effect=AssertionError("decoded"))
        with patch.object(Image.Image, "convert", boom), patch.object(Image.Image, "resize", boom):
            self.assertIsNone(relay._sticker_to_webp(path))
        boom.assert_not_called()

    def test_every_format_has_the_same_bounds(self):
        for fmt in ("png", "jpg", "webp", "gif"):
            # (webp cannot be wider than 16383)
            sides = {"too wide": (imaging.STICKER_MAX_SIDE + 1, 300), "too thin": (2000, 100),
                     "too tall": (100, 2000)}
            for name, size in sides.items():
                with self.subTest(fmt=fmt, name=name):
                    self.refused(picture(self.path(f"a.{fmt}"), size))

    def test_one_side_of_25_million_pixels(self):
        # 97 KB on disk; resampling it took a filter table of more than a gigabyte
        path = picture(self.path("line.png"), (25_000_000, 1), "RGBA")
        self.assertLess(os.path.getsize(path), 200_000)
        self.refused(path)

    def test_the_file_size(self):
        path = picture(self.path("big.png"), (64, 64))
        with open(path, "ab") as f:
            f.write(bytes(imaging.STICKER_MAX_BYTES))
        self.refused(path)

    def test_other_formats_are_not_opened(self):
        for fmt in ("bmp", "tiff"):
            with self.subTest(fmt):
                self.refused(picture(self.path(f"a.{fmt}"), (64, 64)))

    def test_a_webp_under_another_name_is_judged_from_its_header(self):
        huge = b"RIFF" + struct.pack("<I", 22) + b"WEBPVP8L" + struct.pack("<I", 10) + b"\x2f" + struct.pack("<I", 0x3FFF | 0x3FFF << 14) + bytes(5)
        path = self.path("s.png")
        with open(path, "wb") as f:
            f.write(huge)
        with patch.object(Image, "open", side_effect=AssertionError("opened")):
            self.assertIsNone(relay._sticker_to_webp(path))

    def test_what_is_within_them_still_converts(self):
        for size in ((2048, 2048), (2000, 200), (16, 16)):
            out = relay._sticker_to_webp(picture(self.path("ok.png"), size))
            with Image.open(out) as img:
                self.assertEqual(max(img.size), 512)
            os.unlink(out)

    def test_a_refused_one_goes_as_before(self):
        path = picture(self.path("wide.png"), (4000, 100))
        tg = relayed(snapshot(view_type="Sticker", file=path))
        self.assertEqual(sent(tg), ["photo"])

    def test_a_burst_over_many_chats_decodes_two_at_a_time(self):
        lock, running, peak = threading.Lock(), [0], [0]

        def slow(path):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            time.sleep(0.02)
            with lock:
                running[0] -= 1
            return None

        async def go(path):
            return await asyncio.gather(*[relay._sticker_file_for_tg(path) for _ in range(20)])
        with patch.object(relay, "_sticker_to_webp", slow):
            asyncio.run(go(picture(self.path("a.png"), (64, 64))))
        self.assertEqual(peak[0], relay.STATIC_STICKER_SLOTS)


class ConversionBase(AnimBase):
    def setUp(self):
        super().setUp()
        for state in (anim._slow_chats, anim._dc_starts):
            state.clear()
            self.addCleanup(state.clear)
        relay._tg_send_locks.clear()

    def webp(self, n) -> str:
        return self.source(moving(64, 64, 3, ms=50 + n), f"{n}.webp")

    def patched_telegram(self):
        tg = telegram()
        for patcher in (patch.object(bot, "tg_app", tg), patch.object(bot, "_get_tg_chat_desc", str),
                        patch("relay.database.save_message_map")):
            patcher.start()
            self.addCleanup(patcher.stop)
        return tg

    async def send(self, n, tg_chat=-100, dc_chat=1):
        await relay.async_relay_to_tg(tg_chat, dc_chat, n, self.webp(n), "Ann", None, True, False, False, "Sticker")

    async def settle(self):
        while anim._state().inflight:
            await asyncio.sleep(0.005)


class TestConverterShare(ConversionBase):
    def test_no_conversion_for_messages_that_others_wait_behind(self):
        tg, fake = self.patched_telegram(), FakeWorker(delay=0.02, blob=WEBM)

        async def go():
            await asyncio.gather(*[self.send(n) for n in range(8)])      # a burst in one chat
            await self.settle()
        with patch.object(anim, "run_worker", fake):
            asyncio.run(go())
        self.assertEqual(fake.calls, 1)                                  # the last one, which nobody waits behind
        self.assertEqual((tg.bot.send_photo.await_count, tg.bot.send_sticker.await_count), (7, 1))

    def test_no_conversion_for_a_chat_that_is_cooling_down(self):
        tg, fake = self.patched_telegram(), FakeWorker(delay=0.3, blob=WEBM)

        async def go():
            await self.send(1)                 # runs out of patience: the chat cools down
            await self.settle()
            for n in range(2, 8):
                await self.send(n)
            await self.settle()
        with patch.object(anim, "run_worker", fake), patch.object(anim, "RELAY_WAIT", 0.05):
            asyncio.run(go())
        self.assertEqual(fake.calls, 1)
        self.assertEqual(tg.bot.send_photo.await_count, 7)

    def test_a_chat_has_a_budget_and_other_chats_keep_theirs(self):
        tg, fake = self.patched_telegram(), FakeWorker(delay=0, blob=WEBM)

        async def go():
            for n in range(20):                      # one after the other, so the chat is never crowded
                await self.send(n)
            await self.send(100, tg_chat=-200, dc_chat=2)
            await self.settle()
        with patch.object(anim, "run_worker", fake):
            asyncio.run(go())
            self.assertEqual(fake.calls, anim.DC_CHAT_BUDGET + 1)
            self.assertEqual(tg.bot.send_sticker.await_count, anim.DC_CHAT_BUDGET + 1)
            # what was refused is not remembered as a failure, and converts once the window has passed
            self.assertEqual([n for n in os.listdir(self.cache) if n.endswith(".fail")], [])
            with patch.object(anim, "DC_CHAT_BUDGET_WINDOW", 0):
                asyncio.run(self.send(19))
        self.assertEqual(fake.calls, anim.DC_CHAT_BUDGET + 2)

    def test_many_chats_at_once_queue_a_few_and_run_one(self):
        self.patched_telegram()
        fake = FakeWorker(delay=0.02, blob=WEBM)

        async def go():
            await asyncio.gather(*[self.send(n, tg_chat=-100 - n, dc_chat=n) for n in range(12)])
            await self.settle()
        with patch.object(anim, "run_worker", fake):
            asyncio.run(go())
        self.assertEqual((fake.calls, fake.peak), (anim.MAX_DC_WAITING, 1))

    def test_telegram_stickers_and_packs_are_not_held_up(self):
        self.patched_telegram()
        for slots in (2, 1):
            with self.subTest(shared_slots=slots):
                anim._slow_chats.clear()
                anim._dc_starts.clear()
                relay._tg_send_locks.clear()
                done = []

                class Recording(FakeWorker):
                    async def __call__(self, kind, src, dst, max_bytes=anim.MAX_BYTES):
                        self.calls += 1
                        await asyncio.sleep(0.5 if kind == anim.VIDEO_KIND else 0.01)
                        done.append(kind)
                        with open(dst, "wb") as f:
                            f.write(WEBM if kind == anim.VIDEO_KIND else self.blob)
                        return 0

                async def go():
                    # other files for each round: a cached one would hold no slot
                    videos = [asyncio.ensure_future(self.send(10 * slots + n, tg_chat=-100 - n, dc_chat=n)) for n in range(4)]
                    await asyncio.sleep(0.1)
                    started = time.monotonic()
                    relayed_one = await anim.relay_file(self.source(tgs(), f"r{slots}.tgs"), f"bot-r{slots}")
                    pack_one = await anim.convert("tgs", self.source(b"p", f"p{slots}.tgs"), f"ub-p{slots}")
                    took = time.monotonic() - started
                    await asyncio.gather(*videos)
                    await self.settle()
                    os.unlink(relayed_one)
                    return took, pack_one
                with patch.object(anim, "run_worker", Recording()), patch.object(anim, "CONVERT_PARALLEL", slots), \
                        patch.object(anim, "RELAY_WAIT", 0.05):
                    took, pack_one = asyncio.run(go())
                self.assertLess(took, 0.3)              # while the first video conversion was still running
                self.assertEqual(done[:2], ["tgs", "tgs"])
                self.assertEqual(done.count(anim.VIDEO_KIND), 4)
                self.assertIsNotNone(pack_one)

    def test_one_conversion_for_a_sticker_fanned_out_to_several_chats(self):
        tg, fake = self.patched_telegram(), FakeWorker(delay=0.02, blob=WEBM)

        async def go():
            path = self.webp(1)
            await asyncio.gather(*[relay.async_relay_to_tg(-100 - n, 1, 1, path, "Ann", None, True, False, False, "Sticker")
                                   for n in range(5)])
        with patch.object(anim, "run_worker", fake):
            asyncio.run(go())
        self.assertEqual((fake.calls, tg.bot.send_sticker.await_count), (1, 5))


class TestMarkers(AnimBase):
    def markers(self):
        return sorted(n for n in os.listdir(self.cache) if n.endswith(".fail"))

    def test_failures_alone_are_swept(self):
        os.makedirs(self.cache)
        old = os.path.join(self.cache, f"{anim.CACHE_VERSION}-dcv-old.fail")
        with open(old, "w") as f:
            f.write("b")
        os.utime(old, (time.time() - anim.FAIL_TTL - 60,) * 2)

        async def go():
            for n in range(12):
                anim._dc_starts.clear()
                self.assertIsNone(await anim.video_sticker(self.source(moving(64, 64, 3, ms=50 + n), "s.webp")))
        with patch.object(anim, "run_worker", FakeWorker(code=worker.EXIT_BAD)), patch.object(anim, "SWEEP_INTERVAL", 0), \
                patch.object(anim, "FAIL_MAX_FILES", 5):
            asyncio.run(go())
        self.assertLessEqual(len(self.markers()), 5)
        self.assertNotIn(os.path.basename(old), self.markers())

    def test_a_file_of_tiny_chunks_is_not_walked_through(self):
        padded = headers(64, 64, [100] * 3, padding=0)
        padded += (b"JUNK" + bytes(4)) * 200_000
        padded = padded[:4] + struct.pack("<I", len(padded) - 8) + padded[8:]
        self.assertIsNone(worker.webp_info(padded))
        many = headers(64, 64, [11] * worker.WEBP_MAX_FRAMES)          # as many frames as are taken at all
        self.assertEqual(worker.webp_info(many)[3], worker.WEBP_MAX_FRAMES)


class TestWaitingForAFile(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def wait(self, updates, view_type="File"):
        rpc_bot = MagicMock()
        rpc_bot.rpc.get_message.side_effect = updates
        with patch("relay.asyncio.sleep", AsyncMock()) as sleep:
            tg = relayed(snapshot(view_type=view_type, text="look", download_state="InProgress"), rpc_bot=rpc_bot)
        return tg, rpc_bot.rpc.get_message.call_count, sum(c.args[0] for c in sleep.await_args_list)

    def test_a_download_that_is_over_is_not_waited_for(self):
        for state in ("Failure", "Undecipherable", "Done"):
            with self.subTest(state):
                tg, calls, slept = self.wait([snapshot(download_state=state)])
                self.assertEqual((calls, slept, sent(tg)), (1, 0, ["message"]))

    def test_one_that_hangs_holds_the_chat_for_seconds_not_a_minute(self):
        tg, calls, slept = self.wait([snapshot(download_state="InProgress")] * 100)
        self.assertEqual((calls, slept), (relay.MEDIA_WAIT_POLLS + 1, 2 * relay.MEDIA_WAIT_POLLS))
        self.assertLessEqual(slept, 10)
        self.assertEqual(sent(tg), ["message"])

    def test_a_file_that_arrives_late_goes_by_its_name(self):
        for view_type, name, expected in (("File", "clip.mp4", "video"), ("File", "p.jpg", "photo"), ("Gif", "g.gif", "photo")):
            with self.subTest(name):
                path = os.path.join(self.tmp.name, name)
                with open(path, "wb") as f:
                    f.write(b"x")
                tg, _, _ = self.wait([snapshot(view_type=view_type, file=path)], view_type)
                self.assertEqual(sent(tg), [expected])


def network_error(cause, wrapper=NetworkError):
    """As python-telegram-bot raises it: its own error from the httpx one."""
    error = wrapper("network")
    error.__cause__ = cause("x")
    return error


class TestUploads(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def file(self, name, data=b"payload"):
        path = os.path.join(self.tmp.name, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def relayed(self, tg, **message):
        with patch("relay.asyncio.sleep", AsyncMock()), patch("security.asyncio.sleep", AsyncMock()):
            return relayed(snapshot(**message), tg)

    def test_an_upload_without_an_answer_is_never_sent_twice(self):
        for view_type, name, kind in (("Sticker", "s.tgs", "sticker"), ("Voice", "v.ogg", "voice"),
                                      ("Image", "i.jpg", "photo"), ("File", "d.pdf", "document")):
            for error in (TimedOut(), network_error(httpx.ReadTimeout, TimedOut), network_error(httpx.ReadError)):
                with self.subTest(kind, error=repr(error.__cause__)):
                    tg = telegram()
                    getattr(tg.bot, f"send_{kind}").side_effect = [error, BadRequest("file must be non-empty")]
                    self.relayed(tg, view_type=view_type, file=self.file(name))
                    self.assertEqual(sent(tg), [kind, "message"])          # the text, and no copy of the file

    def test_an_upload_that_never_left_is_tried_again_with_the_whole_file(self):
        got = []

        async def send_voice(chat_id, voice, **kwargs):
            got.append(voice.read())
            if len(got) < 3:
                raise network_error(httpx.ConnectError) if len(got) == 1 else network_error(httpx.PoolTimeout, TimedOut)
            return MagicMock(message_id=5)
        tg = telegram()
        tg.bot.send_voice = send_voice
        self.relayed(tg, view_type="Voice", file=self.file("v.ogg"))
        self.assertEqual(got, [b"payload"] * 3)
        tg.bot.send_message.assert_not_called()

    def test_a_long_text_does_not_cost_the_picture(self):
        for text, long in (("x" * 1500, True), ("\U0001F600" * 600, True), ("&" * 1000, False), ("y" * 1000, False)):
            with self.subTest(text=text[:2], length=len(text)):
                tg = telegram()
                saved = MagicMock()

                def refuse_long(chat_id, photo, caption=None, **kwargs):
                    self.assertEqual(caption is None, long)
                    return MagicMock(message_id=102)
                tg.bot.send_photo.side_effect = refuse_long
                with patch("relay.database.save_message_map", saved):
                    self.relayed(tg, view_type="Image", text=text, file=self.file("i.jpg"))
                self.assertEqual(sent(tg), ["photo", "message"] if long else ["photo"])
                if long:
                    follow = tg.bot.send_message.call_args.kwargs
                    self.assertIn(text.replace("&", "&amp;"), follow["text"])
                    self.assertEqual(follow["reply_to_message_id"], 102)

    def test_a_sticker_is_mapped_once_per_message_it_became(self):
        tg = telegram()
        with patch.object(relay.database, "save_message_map") as saved, patch.object(bot, "tg_app", tg), \
                patch.object(bot, "_get_tg_chat_desc", str):
            relay._tg_send_locks.clear()
            asyncio.run(relay.async_relay_to_tg(-100, 1, 10, self.file("s.tgs"), "Ann", None, False, False, False, "Sticker"))
        self.assertEqual([c.args[2] for c in saved.call_args_list], [101, 107])


if __name__ == "__main__":
    unittest.main()
