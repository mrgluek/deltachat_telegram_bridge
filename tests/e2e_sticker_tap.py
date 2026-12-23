"""End-to-end check of the sticker tap path against a REAL core and a REAL chatmail relay (2.42.2).

Not part of the normal test run: CI and `unittest discover` skip it unless TGB_E2E_RELAY is set (it needs network and
creates two throwaway accounts on that relay). Run it by hand before a release that touches the tap path:

    TGB_E2E_RELAY=chatmail.uk PATH=<venv>/bin:$PATH <venv>/bin/python tests/e2e_sticker_tap.py

What it does, with no fakes between the bridge code and core:
  * one deltachat-rpc-server process, two accounts "bot" and "user" (dcaccount: on the relay), data in a mktemp -d
    that is deleted at the end; never the production bot account;
  * securejoin makes them contacts, "bot" sends the REAL sticker app built by sticker_packs (local fixture stickers,
    no Telegram) with the bridge's own send path (dc_events._send_preview_reply);
  * "user" sends the status update exactly as the app JS does ({payload:{k:'sticker',id,i,n}});
  * the bridge's real handler (dc_events.handle_dc_webxdc_update) runs on the bot side with the real rpc;
  * asserts: bot gets the event, user receives a Sticker message carrying the override sender name, and the ack
    update arrives; the foreign case ("user" sends the bot its own copy of the app and taps it) gets err/foreign.
  * 2.43.0: a .tgs converted by the real converter, sent as a relayed sticker is, arrives at "user" as a
    Sticker, byte for byte the animated WebP that was sent (core must not recode it to a still image).
Prints the real latencies. Run it with the bridge's Python (deltachat2, Pillow, telethon importable).
"""
import asyncio
import json
import os
import queue
import shutil
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))

RELAY = os.environ.get("TGB_E2E_RELAY", "").strip()


@unittest.skipUnless(RELAY, "set TGB_E2E_RELAY=<chatmail relay domain> to run the real-network sticker tap test")
class TestStickerTapReal(unittest.TestCase):
    TIMEOUT = 90

    @classmethod
    def setUpClass(cls):
        import bot as bot_module
        import dc_events
        import sticker_packs as sp
        from deltachat2 import Bot, MsgData, Rpc
        from deltachat2.events import RawEvent
        from deltachat2.transport import IOTransport
        from test_sticker_packs import FakeClient

        cls.bm, cls.dce, cls.sp, cls.MsgData = bot_module, dc_events, sp, MsgData
        cls.tmp = tempfile.mkdtemp(prefix="tgb-e2e-")
        cls.root = os.path.join(cls.tmp, "cache", "stickers")
        sp._inflight.clear(); sp._tap_chats.clear(); sp._tap_all.clear(); sp._tap_events.clear(); sp._requests.clear()
        # the real sticker app, built from local fixture stickers
        import rpc_proxy
        rpc_proxy._download_semaphore = None

        async def build():
            job, cached = sp.start_pack_job(FakeClient(n=3), "cats", cls.root)
            return cached if job is None else await job.task
        cls.res = asyncio.run(build())

        # the bridge's main loop, as in production: a loop in its own thread
        cls.loop = asyncio.new_event_loop()
        cls.loop_thread = threading.Thread(target=cls.loop.run_forever, daemon=True)
        cls.loop_thread.start()
        bot_module.main_loop = cls.loop

        cls.transport = IOTransport(accounts_dir=os.path.join(cls.tmp, "accounts"))
        cls.transport.__enter__()
        cls.rpc = Rpc(cls.transport)
        cls.events = queue.Queue()                       # (time, account, kind, event) of everything the test watches
        cls.bot_acc = cls.rpc.add_account()
        cls.user_acc = cls.rpc.add_account()
        for acc in (cls.bot_acc, cls.user_acc):
            cls.rpc.add_transport_from_qr(acc, "dcaccount:" + RELAY)
        cls.bot = Bot(cls.rpc)
        cls.bot.rpc = cls.rpc

        def on_raw(_client, accid, ev):
            cls.events.put((time.monotonic(), accid, ev.kind, ev))
            if accid == cls.bot_acc and ev.kind == "WebxdcStatusUpdate":
                dc_events.handle_dc_webxdc_update(cls.bot, accid, ev)       # the bridge's real handler

        cls.bot.add_hook(on_raw, RawEvent())
        cls._stop = threading.Event()
        cls._pump = threading.Thread(target=lambda: cls.bot.run_until(lambda e: cls._stop.is_set()), daemon=True)
        cls._pump.start()
        # the handler reads the cache from the db dir: point it at ours
        cls._patch = unittest.mock.patch.object(dc_events, "_sticker_cache_root", lambda: cls.root)
        cls._patch.start()

        # securejoin: user joins the bot
        qr = cls.rpc.get_chat_securejoin_qr_code(cls.bot_acc, None)
        cls.user_chat = cls.rpc.secure_join(cls.user_acc, qr)
        cls.wait(lambda e: e[1] == cls.user_acc and e[2] == "SecurejoinJoinerProgress" and e[3].progress == 1000, "securejoin")
        user_addr = cls.rpc.get_contact(cls.user_acc, 1).address      # contact 1 is the account itself
        cid = cls.rpc.lookup_contact_id_by_addr(cls.bot_acc, user_addr)
        cls.bot_chat = cls.rpc.create_chat_by_contact_id(cls.bot_acc, cid)

    @classmethod
    def tearDownClass(cls):
        cls._stop.set()
        try:
            cls._patch.stop()
            cls.transport.__exit__(None, None, None)
        except Exception:
            pass
        cls.loop.call_soon_threadsafe(cls.loop.stop)
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def wait(cls, pred, what, timeout=None):
        end = time.monotonic() + (timeout or cls.TIMEOUT)
        while time.monotonic() < end:
            try:
                e = cls.events.get(timeout=1)
            except queue.Empty:
                continue
            if pred(e):
                print(f"[e2e] {what}: ok after {time.monotonic() - end + (timeout or cls.TIMEOUT):.1f} s", file=sys.stderr, flush=True)
                return e
        raise AssertionError(f"timed out waiting for {what}")

    def send_app(self):
        async def go():
            return await self.dce._send_preview_reply(self.bot, self.bot_acc, self.bot_chat, self.MsgData(text="pack", file=self.res.path))
        app_id = asyncio.run_coroutine_threadsafe(go(), self.loop).result(30)
        e = self.wait(lambda e: e[1] == self.user_acc and e[2] == "IncomingMsg", "app arriving at user")
        return app_id, e[3].msg_id

    def tap(self, user_app_id, rid, i=1, name="Tester"):
        t0 = time.monotonic()
        self.rpc.send_webxdc_status_update(self.user_acc, user_app_id, json.dumps({"payload": {"k": "sticker", "id": rid, "i": i, "n": name}}), "")
        return t0

    def answer_for(self, user_app_id, rid):
        """Wait until an update with this request id's ack/err reaches the user's copy of the app."""
        def is_answer(e):
            if e[1] != self.user_acc or e[2] != "WebxdcStatusUpdate" or e[3].msg_id != user_app_id:
                return False
            for item in json.loads(self.rpc.get_webxdc_status_updates(self.user_acc, user_app_id, e[3].status_update_serial - 1)):
                p = item.get("payload") or {}
                if item.get("serial") == e[3].status_update_serial and p.get("id") == rid and p.get("k") in ("ack", "err"):
                    self._last = p
                    return True
            return False
        return self.wait(is_answer, f"answer to {rid}")

    def test_tap_delivers_a_sticker_and_acks(self):
        app_id, user_app_id = self.send_app()
        # the handler's own view of the message: the real shape, not a fake
        msg = self.rpc.get_message(self.bot_acc, app_id)
        self.assertEqual(msg.view_type, "Webxdc")
        self.assertEqual(msg.from_id, 1)
        self.assertTrue(os.path.isfile(msg.file))
        self.assertIsNotNone(self.sp.read_pack_identity(msg.file))
        t0 = self.tap(user_app_id, "e2e0000000000001", i=1, name="Tester")
        got = self.wait(lambda e: e[1] == self.user_acc and e[2] == "IncomingMsg" and self.rpc.get_message(self.user_acc, e[3].msg_id).view_type == "Sticker", "sticker at user")
        t_sticker = got[0] - t0
        m = self.rpc.get_message(self.user_acc, got[3].msg_id)
        self.assertEqual(m.override_sender_name, "Tester")
        ack = self.answer_for(user_app_id, "e2e0000000000001")
        self.assertEqual(self._last, {"k": "ack", "id": "e2e0000000000001"})
        print(f"\nE2E latency: tap -> sticker {t_sticker:.2f} s, tap -> ack {ack[0] - t0:.2f} s", file=sys.stderr)

    def test_an_animated_sticker_arrives_unchanged(self):
        from PIL import Image
        import media
        from test_sticker_anim import tgs
        path = os.path.join(self.tmp, "sticker.tgs")
        with open(path, "wb") as f:
            f.write(tgs())
        with unittest.mock.patch.object(self.sp.sticker_anim, "cache_root", lambda: os.path.join(self.tmp, "anim")):
            out, name, viewtype = asyncio.run(media._animate_sticker(path, "sticker.tgs", "Sticker", "bot-e2e"))
        self.assertEqual((name, viewtype), ("sticker.webp", "Sticker"))
        with open(out, "rb") as f:
            sent = f.read()
        t0 = time.monotonic()
        self.bm._dc_send_msg_with_stats(self.bot, self.bot_acc, self.bot_chat, self.MsgData(file=out, viewtype=viewtype))
        got = self.wait(lambda e: e[1] == self.user_acc and e[2] == "IncomingMsg" and self.rpc.get_message(self.user_acc, e[3].msg_id).view_type == "Sticker", "animated sticker at user")
        m = self.rpc.get_message(self.user_acc, got[3].msg_id)
        with open(m.file, "rb") as f:
            self.assertEqual(f.read(), sent)
        with Image.open(m.file) as im:
            self.assertEqual(im.format, "WEBP")
            self.assertGreater(im.n_frames, 20)
        print(f"\nE2E latency: animated sticker {got[0] - t0:.2f} s, {len(sent)} bytes", file=sys.stderr)

    def test_a_foreign_copy_is_answered_with_err_foreign(self):
        # the user sends the bot its own copy of the sticker app; the bot's copy was not sent by the bot
        user_msg = self.rpc.send_msg(self.user_acc, self.user_chat, self.MsgData(text="copy", file=self.res.path, viewtype="Webxdc"))
        self.wait(lambda e: e[1] == self.bot_acc and e[2] == "IncomingMsg", "copy at bot")
        t0 = self.tap(user_msg, "e2e0000000000002")
        ans = self.answer_for(user_msg, "e2e0000000000002")
        self.assertEqual(self._last, {"k": "err", "id": "e2e0000000000002", "r": "foreign"})
        print(f"\nE2E latency: foreign tap -> err {ans[0] - t0:.2f} s", file=sys.stderr)


if __name__ == "__main__":
    import unittest.mock  # noqa: F401  (used by the class above)
    unittest.main()
