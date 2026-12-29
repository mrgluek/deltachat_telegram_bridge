"""2.45.0: a message snapshot names its type `view_type`. The relay read `viewtype` (the MsgData input field),
found nothing, and sent every Delta Chat sticker as a photo, every voice message as a file.

The first tests ask a real core (offline: device messages need no account on a relay) what a snapshot looks
like; the others run the relay on snapshots of that shape."""
import asyncio
import os
import shutil
import sys
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot
import database
import dc_events
import relay
import security
import tg_events
from deltachat2 import IOTransport, Rpc
from PIL import Image
from telegram.error import BadRequest, TimedOut

from dc_snapshot import snapshot

# next to the interpreter (a virtualenv that is not activated), else on PATH
_PATH = os.path.dirname(sys.executable) + os.pathsep + os.environ.get("PATH", "")


@unittest.skipUnless(shutil.which("deltachat-rpc-server", path=_PATH), "no deltachat-rpc-server")
class TestRealSnapshot(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.transport = IOTransport(accounts_dir=os.path.join(cls.tmp.name, "accounts"), env={**os.environ, "PATH": _PATH})
        cls.transport.start()
        cls.rpc = Rpc(cls.transport)
        cls.account = cls.rpc.add_account()
        cls.webp = os.path.join(cls.tmp.name, "sticker.webp")
        Image.new("RGBA", (512, 512), (255, 0, 0, 128)).save(cls.webp)

    @classmethod
    def tearDownClass(cls):
        cls.transport.close()
        cls.tmp.cleanup()

    def message(self, label, **data):
        msg_id = self.rpc.add_device_message(self.account, label, data)
        return self.rpc.get_message(self.account, msg_id)

    def test_the_names_of_a_real_snapshot(self):
        real = self.message("names", text="hi", file=self.webp, viewtype="Sticker")
        self.assertEqual(real.view_type, "Sticker")
        self.assertFalse(hasattr(real, "viewtype"))
        self.assertFalse(hasattr(real, "viewType"))
        self.assertEqual(set(snapshot()) - set(real), set(), "the fakes of the tests have keys the core does not")

    def test_a_real_sticker_message_reaches_telegram_as_a_sticker(self):
        real = self.message("relay", file=self.webp, viewtype="Sticker")
        tg = relayed(real)
        tg.bot.send_sticker.assert_awaited_once()
        tg.bot.send_photo.assert_not_called()


def telegram():
    tg = MagicMock()
    for n, kind in enumerate(("sticker", "photo", "video", "voice", "audio", "document", "message"), 1):
        setattr(tg.bot, f"send_{kind}", AsyncMock(return_value=MagicMock(message_id=100 + n)))
    return tg


def relayed(msg, tg=None, note=None, rpc_bot=None):
    """relay_dc_message_to_tg(msg) and everything it schedules; returns the fake Telegram."""
    tg = tg or telegram()
    rpc_bot = rpc_bot or MagicMock()
    rpc_bot.rpc.get_contact.return_value = MagicMock(display_name="Ann", address="ann@example.org")
    jobs = []
    relay._tg_send_locks.clear()
    with patch.object(bot, "tg_app", tg), patch.object(bot, "main_loop", MagicMock()), \
            patch.object(bot, "dc_bot_instance", rpc_bot), patch.object(bot, "dc_accid", 1), \
            patch.object(bot, "_get_tg_chat_desc", str), patch("relay.database.save_message_map"), \
            patch.object(asyncio, "run_coroutine_threadsafe", lambda coro, loop: jobs.append(coro)):
        dc_events.relay_dc_message_to_tg(rpc_bot, 1, msg, [-100], note=note)

        async def run():
            for job in jobs:
                await job
        asyncio.run(run())
    return tg


def sent(tg) -> list:
    return [name[len("send_"):] for name, _, _ in tg.bot.mock_calls if name.startswith("send_")]


class TestRelayByViewType(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def file(self, name, data=b"x"):
        path = os.path.join(self.tmp.name, name)
        if name.endswith((".png", ".webp", ".jpg")):
            Image.new("RGB", (512, 512), (0, 128, 0)).save(path)
        else:
            with open(path, "wb") as f:
                f.write(data)
        return path

    def test_each_type_goes_its_way(self):
        for view_type, name, expected in (
                ("Sticker", "s.webp", ["sticker", "message"]),
                ("Sticker", "s.png", ["sticker", "message"]),
                ("Image", "i.jpg", ["photo"]),
                ("Image", "i.bmp", ["photo"]),
                ("Gif", "g.gif", ["photo"]),
                ("Video", "v.mp4", ["video"]),
                ("Video", "v.webm", ["video"]),
                ("Voice", "voice.m4a", ["voice"]),
                ("Voice", "voice.aac", ["voice"]),
                ("Voice", "voice.mp4", ["voice"]),
                ("Audio", "song.mp3", ["audio"]),
                ("Audio", "song.flac", ["document"]),
                ("File", "paper.pdf", ["document"]),
                ("File", "clip.mp4", ["video"]),
                ("Webxdc", "app.xdc", ["document"])):
            with self.subTest(view_type=view_type, name=name):
                tg = relayed(snapshot(view_type=view_type, file=self.file(name), file_name=name))
                self.assertEqual(sent(tg), expected)

    def test_what_telegram_refuses_goes_as_a_document_at_once(self):
        for view_type, name, kind in (("Voice", "v.aac", "voice"), ("Video", "v.webm", "video"),
                                      ("Image", "i.bmp", "photo"), ("Audio", "a.mp3", "audio")):
            with self.subTest(view_type):
                tg = telegram()
                getattr(tg.bot, f"send_{kind}").side_effect = BadRequest("wrong file type")
                with patch("relay.asyncio.sleep", AsyncMock()) as sleep:
                    relayed(snapshot(view_type=view_type, file=self.file(name)), tg)
                self.assertEqual(sent(tg), [kind, "document"])
                sleep.assert_not_called()      # BadRequest is a NetworkError to python-telegram-bot: not retried

    def test_a_refused_sticker_goes_as_a_photo_or_a_document(self):
        for name, expected in (("s.webp", "photo"), ("s.tgs", "document")):
            with self.subTest(name):
                tg = telegram()
                tg.bot.send_sticker.side_effect = BadRequest("wrong file type")
                relayed(snapshot(view_type="Sticker", file=self.file(name)), tg)
                self.assertEqual(sent(tg), ["sticker", expected])

    def test_nothing_is_sent_twice_after_a_network_error(self):
        tg = telegram()
        # the upload may have arrived although the answer did not; then the retry finds the file read to its end
        tg.bot.send_voice.side_effect = [TimedOut(), BadRequest("file must be non-empty")]
        with patch("relay.asyncio.sleep", AsyncMock()), patch("security.asyncio.sleep", AsyncMock()):
            relayed(snapshot(view_type="Voice", file=self.file("v.ogg")), tg)
        self.assertNotIn("document", sent(tg))
        self.assertEqual(sent(tg)[-1], "message")          # as before: the text

    def test_a_failed_download_is_not_waited_for_again(self):
        with patch("relay.asyncio.sleep", AsyncMock()) as sleep:
            tg = relayed(snapshot(view_type="Video", text="look", download_state="Failure"),
                         note=dc_events.ATTACHMENT_FAILED_NOTE)
        sleep.assert_not_called()
        self.assertEqual(sent(tg), ["message"])
        self.assertEqual(tg.bot.send_message.call_args.kwargs["text"].count("could not"), 1)
        self.assertNotIn("Failed to relay media", tg.bot.send_message.call_args.kwargs["text"])

    def test_media_without_its_file_yet_is_waited_for(self):
        path = self.file("v.ogg")
        rpc_bot = MagicMock()
        rpc_bot.rpc.get_message.return_value = snapshot(view_type="Voice", file=path)
        with patch("relay.asyncio.sleep", AsyncMock()):
            tg = relayed(snapshot(view_type="Voice", download_state="InProgress"), rpc_bot=rpc_bot)
        self.assertEqual(sent(tg), ["voice"])


class TestTelegramEditOfACopy(unittest.TestCase):
    """The edit of a Telegram message looks at the bridge's copy in Delta Chat first (is_info, has_html,
    view_type, read as isInfo ... before: never found)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = patch.object(database, "DB_PATH", os.path.join(self.tmp.name, "bot.db"))
        p.start()
        self.addCleanup(p.stop)
        database.init_db()
        database.add_bridge(10, -1001234)
        database.save_message_map(777, 10, 5, -1001234, content_hash="old")

    def edit(self, copy):
        from telegram import Update
        import datetime
        update = Update.de_json({"update_id": 1, "edited_message": {
            "message_id": 5, "date": int(datetime.datetime.now(datetime.timezone.utc).timestamp()),
            "edit_date": int(datetime.datetime.now(datetime.timezone.utc).timestamp()),
            "chat": {"id": -1001234, "type": "supergroup", "title": "g"},
            "from": {"id": 5, "is_bot": False, "first_name": "Ann"}, "text": "new text"}}, MagicMock(defaults=None))
        dc = MagicMock()
        dc.rpc.get_message.return_value = copy
        dc.rpc.send_msg.return_value = 778
        security._processed_tg_msgs.clear()      # the same edit again in the next sub test
        with patch.object(bot, "dc_bot_instance", dc), patch.object(bot, "dc_accid", 1), \
                patch("tg_events._is_edit_debounced", return_value=False), \
                patch("tg_events._wait_for_global_dc_rate_limit", AsyncMock()), patch("tg_events._register_bot_initiated_delete"):
            asyncio.run(tg_events.handle_tg_edited_message(update, MagicMock()))
        return dc.rpc

    def test_a_plain_copy_is_edited_in_place(self):
        rpc = self.edit(snapshot(id=777, text="old text"))
        rpc.send_edit_request.assert_called_once()
        rpc.send_msg.assert_not_called()

    def test_a_copy_that_cannot_be_edited_is_replaced(self):
        for fields in ({"is_info": True}, {"has_html": True}, {"view_type": "Call"}):
            with self.subTest(**fields):
                database.delete_message_map_entry_by_dc(778, None)      # the replacement of the last round
                database.save_message_map(777, 10, 5, -1001234, content_hash="old")
                rpc = self.edit(snapshot(id=777, text="old text", **fields))
                rpc.send_edit_request.assert_not_called()
                rpc.delete_messages.assert_called_once_with(1, [777])
                rpc.send_msg.assert_called_once()


if __name__ == "__main__":
    unittest.main()
