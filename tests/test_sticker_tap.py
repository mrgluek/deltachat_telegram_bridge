"""2.42.0: the sticker app asks the bot (a webxdc status update) to send a sticker as a real Sticker message, and falls
back to webxdc.sendToChat (a picture) when the bot does not answer.

Why: a webxdc cannot send a Sticker itself (desktop always asks core for a File, which core turns into an Image; only the
Sticker viewtype makes the receiving side show a sticker), so the bot, which can, does it.
The app side is run in node with a fake DOM when node is installed; the bot side with a fake RPC."""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot
import dc_events
import sticker_packs as sp
from deltachat2 import MessageViewtype
from deltachat2.types import Message
from test_sticker_packs import Base, FakeClient

RID = "abcdef0123456789"


class TapBase(Base):
    def setUp(self):
        super().setUp()
        sp._tap_chats.clear()
        sp._tap_all.clear()
        sp._tap_events.clear()
        sp._requests.clear()
        self.res = self.run_job(FakeClient(n=5))
        self.app = os.path.join(self.tmp.name, "blob-copy.xdc")      # the app message's own copy in the blob dir
        shutil.copy(self.res.path, self.app)
        self.sent, self.answers, self.sent_bytes = [], [], []
        self.updates = {}

    def tearDown(self):
        sp._tap_chats.clear()
        sp._tap_all.clear()
        sp._tap_events.clear()
        sp._requests.clear()
        super().tearDown()

    def tap(self, payload, serial=7, from_id=1, viewtype="Webxdc", file=None, chat_id=10, msg_id=55):
        """Run the handler for one update; returns the acks and errs the bot answered with."""
        rpc = MagicMock()
        rpc.get_webxdc_status_updates.return_value = json.dumps([{"payload": payload, "serial": serial, "max_serial": serial}])
        # The REAL shape: core's JSON (camelCase, `viewType`) wrapped by deltachat2's Message/AttrDict, which snake-cases
        # the keys to `view_type`. 2.42.1 used SimpleNamespace(viewtype=...), a name the real object does not have,
        # so every test passed while every real tap was rejected.
        rpc.get_message.return_value = Message({"id": msg_id, "fromId": from_id, "viewType": viewtype, "file": file or self.app, "chatId": chat_id})
        rpc.send_webxdc_status_update.side_effect = lambda acc, mid, upd, d: self.answers.append((mid, json.loads(upd)["payload"]))
        b = MagicMock()
        b.rpc = rpc

        def fake_send(bb, accid, chat, md):
            self.sent.append((chat, md))
            with open(md.file, "rb") as f:        # the temp file is deleted right after the send
                self.sent_bytes.append(f.read())
            return 99

        async def nowait():
            return None

        with patch.object(dc_events, "_sticker_cache_root", lambda: self.root), \
                patch.object(bot, "_dc_send_msg_with_stats", fake_send), \
                patch.object(dc_events, "_wait_for_global_dc_rate_limit", nowait):
            asyncio.run(dc_events._async_handle_sticker_tap(b, 1, msg_id, serial))
        return rpc

    def req(self, i=2, rid=RID):
        return {"k": "sticker", "id": rid, "i": i}


class TestBotSide(TapBase):
    def test_a_valid_tap_sends_the_cached_sticker_as_a_sticker_and_acks(self):
        rpc = self.tap(self.req(i=2))
        self.assertEqual(len(self.sent), 1)
        chat, md = self.sent[0]
        self.assertEqual(chat, 10)
        self.assertEqual(md.viewtype, MessageViewtype.STICKER)
        self.assertTrue(md.file.endswith("sticker.webp"))
        zf = zipfile.ZipFile(self.res.path)
        self.assertEqual(self.sent_bytes[0], zf.read("s/3.webp"))      # index 2 is the third sticker
        self.assertEqual(self.answers, [(55, {"k": "ack", "id": RID})])
        self.assertFalse(os.path.exists(os.path.dirname(md.file)))      # temp dir removed
        self.assertEqual(rpc.send_webxdc_status_update.call_count, 1)

    def test_the_sticker_carries_the_tappers_name_cleaned_and_cut(self):
        self.tap(dict(self.req(), n="  Alice\u202e\n Bob\x00  "))
        self.assertEqual(self.sent[0][1].override_sender_name, "Alice Bob")
        self.tap(dict(self.req(rid="abcdef0123456780"), n="x" * 500), serial=8)
        self.assertEqual(self.sent[1][1].override_sender_name, "x" * sp.TAP_NAME_LIMIT)
        for n, rid in ((None, "abcdef0123456781"), ("   ", "abcdef0123456782"), (12345, "abcdef0123456783"), ("\u202e\u200b", "abcdef0123456784")):
            self.tap(dict(self.req(rid=rid), n=n), serial=9)
            self.assertIsNone(self.sent[-1][1].override_sender_name)        # no name: the bot's own name, never an invented one
        self.assertEqual(len(self.sent), 6)

    def test_one_update_and_one_message_per_tap(self):
        rpc = self.tap(self.req())
        self.assertEqual(rpc.get_webxdc_status_updates.call_count, 1)
        self.assertEqual(rpc.get_message.call_count, 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.answers), 1)

    def test_a_forwarded_copy_of_a_sticker_app_is_never_served_but_answered_at_once(self):
        with self.assertLogs(dc_events.logger, "INFO") as cm:
            self.tap(self.req(), from_id=12)             # a forwarded copy, or a user's own copy of the app
        self.assertEqual(self.sent, [])                  # security rule unchanged: only the bot's own app is served
        self.assertEqual(self.answers, [(55, {"k": "err", "id": RID, "r": "foreign"})])   # 2.42.1: the app need not wait
        self.assertTrue(any("not sent by the bot" in m and "err/foreign" in m for m in cm.output))

    def test_the_foreign_answer_is_given_once_per_request(self):
        self.tap(self.req(), from_id=12)
        self.tap(self.req(), from_id=12)
        self.assertEqual(len(self.answers), 1)

    def test_a_foreign_app_that_is_not_a_sticker_app_gets_no_answer(self):
        other = os.path.join(self.tmp.name, "post.xdc")
        with zipfile.ZipFile(other, "w") as zf:
            zf.writestr("index.html", "<html>")
        self.tap(self.req(), file=other, from_id=12)
        self.assertEqual((self.sent, self.answers), ([], []))

    def test_every_step_of_a_tap_is_logged_with_ids_only(self):
        with self.assertLogs(dc_events.logger, "INFO") as cm:
            self.tap(dict(self.req(), n="SecretName"))
        out = "\n".join(cm.output)
        for part in ("Sticker tap: msg 55 serial 7 request " + RID, "sent to chat 10", "ack sent on msg 55"):
            self.assertIn(part, out)
        self.assertNotIn("SecretName", out)
        self.assertNotIn(self.tmp.name, out)

    def test_a_rejection_is_logged(self):
        with self.assertLogs(dc_events.logger, "INFO") as cm:
            self.tap(self.req(), viewtype="Text")
        self.assertTrue(any("not a webxdc message" in m for m in cm.output))

    def test_the_message_snapshot_has_view_type_and_no_viewtype(self):
        m = Message({"fromId": 1, "viewType": "Webxdc", "file": "x", "chatId": 3})
        self.assertEqual(m.view_type, MessageViewtype.WEBXDC)
        self.assertFalse(hasattr(m, "viewtype"))          # the MsgData input name; reading it on a snapshot finds nothing
        self.assertEqual((m.from_id, m.chat_id), (1, 3))

    def test_a_message_that_is_not_an_app_is_ignored(self):
        self.tap(self.req(), viewtype="Text")
        self.assertEqual((self.sent, self.answers), ([], []))

    def test_an_app_that_is_not_a_sticker_app_is_ignored(self):
        other = os.path.join(self.tmp.name, "post.xdc")
        with zipfile.ZipFile(other, "w") as zf:
            zf.writestr("index.html", "<html>")
        self.tap(self.req(), file=other)
        self.assertEqual((self.sent, self.answers), ([], []))

    def test_the_update_cannot_name_a_pack_or_a_path(self):
        p = dict(self.req(), pack="cats", name="../../etc", path="/etc/passwd", file="/etc/passwd", build="x")
        self.tap(p)
        self.assertEqual(len(self.sent), 1)              # the extra keys are never read: the pack comes from the app message
        self.assertEqual(self.sent_bytes[0], zipfile.ZipFile(self.res.path).read("s/3.webp"))

    def test_a_pack_identity_that_is_not_in_the_cache_is_an_error(self):
        evil = os.path.join(self.tmp.name, "evil.xdc")
        with zipfile.ZipFile(evil, "w") as zf:
            zf.writestr("pack.json", json.dumps({"name": "../../x", "build": "0" * 16}))
        self.tap(self.req(), file=evil)
        self.assertEqual((self.sent, self.answers), ([], []))
        with zipfile.ZipFile(evil, "w") as zf:
            zf.writestr("pack.json", json.dumps({"name": "dogs", "build": "0" * 16}))
        self.tap(self.req(rid="abcdef0123456780"), file=evil)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.answers[0][1]["k"], "err")

    def test_bad_requests_are_dropped_without_a_message(self):
        for bad in ({"k": "sticker", "id": RID, "i": -1}, {"k": "sticker", "id": RID, "i": "1"}, {"k": "sticker", "id": RID, "i": True},
                    {"k": "sticker", "id": RID, "i": 1.5}, {"k": "sticker", "id": RID, "i": 10 ** 9}, {"k": "sticker", "id": "x", "i": 1},
                    {"k": "sticker", "id": "../../../../etc/passwd", "i": 1}, {"k": "sticker", "id": 12345678, "i": 1},
                    {"k": "other", "id": RID, "i": 1}, {"k": "ack", "id": RID}, "sticker", None, [1]):
            self.tap(bad)
        self.assertEqual((self.sent, self.answers), ([], []))

    def test_an_index_past_the_pack_is_an_error_the_app_falls_back_on(self):
        self.tap(self.req(i=5))                           # the pack has 5 stickers: 0..4
        self.assertEqual(self.sent, [])
        self.assertEqual(self.answers, [(55, {"k": "err", "id": RID, "r": "index"})])

    def test_a_duplicate_request_id_sends_once(self):
        self.tap(self.req())
        self.tap(self.req())                              # the same update delivered twice
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.answers), 1)
        self.tap(self.req(rid="abcdef0123456780"), serial=8)
        self.assertEqual(len(self.sent), 2)               # a new id is a new request

    def test_the_same_id_in_another_app_message_is_another_request(self):
        self.tap(self.req())
        self.tap(self.req(), msg_id=56)
        self.assertEqual(len(self.sent), 2)

    def test_the_request_id_memory_is_bounded(self):
        for i in range(sp.REQUEST_LRU + 50):
            self.assertTrue(sp.first_request(1, f"r{i:010d}"))
        self.assertLessEqual(len(sp._requests), sp.REQUEST_LRU)

    def test_a_burst_in_one_chat_is_capped_then_answered_with_an_error(self):
        for n in range(sp.TAP_PER_CHAT + 3):
            self.tap(self.req(rid=f"req{n:013d}"), serial=n + 1)
        self.assertEqual(len(self.sent), sp.TAP_PER_CHAT)
        errs = [a for _, a in self.answers if a["k"] == "err"]
        self.assertEqual([e["r"] for e in errs], ["rate"] * 3)
        self.tap(self.req(rid="otherchat0000000"), chat_id=11, msg_id=60)    # another chat is not affected
        self.assertEqual(len(self.sent), sp.TAP_PER_CHAT + 1)

    def test_all_chats_share_a_global_cap(self):
        with patch.object(sp, "TAP_GLOBAL", 3):
            for n in range(5):
                self.tap(self.req(rid=f"req{n:013d}"), chat_id=100 + n, serial=n + 1)
        self.assertEqual(len(self.sent), 3)

    def test_an_evicted_pack_is_an_error(self):
        shutil.rmtree(self.root)
        self.tap(self.req())
        self.assertEqual(self.sent, [])
        self.assertEqual(self.answers, [(55, {"k": "err", "id": RID, "r": "gone"})])

    def test_a_pack_rebuilt_since_the_app_was_sent_is_an_error(self):
        shutil.rmtree(self.root)
        self.run_job(FakeClient(n=5))                     # the same set again: a new build, the stickers may have moved
        self.tap(self.req())
        self.assertEqual(self.sent, [])
        self.assertEqual(self.answers[0][1]["r"], "gone")

    def test_a_failed_send_is_an_error_and_the_temp_dir_is_removed(self):
        seen = []

        def boom(bb, accid, chat, md):
            seen.append(md.file)
            raise RuntimeError("no")
        rpc = MagicMock()
        rpc.get_webxdc_status_updates.return_value = json.dumps([{"payload": self.req(), "serial": 3}])
        rpc.get_message.return_value = Message({"fromId": 1, "viewType": "Webxdc", "file": self.app, "chatId": 10})
        rpc.send_webxdc_status_update.side_effect = lambda acc, mid, upd, d: self.answers.append(json.loads(upd)["payload"])
        b = MagicMock()
        b.rpc = rpc

        async def nowait():
            return None
        with patch.object(dc_events, "_sticker_cache_root", lambda: self.root), patch.object(bot, "_dc_send_msg_with_stats", boom), \
                patch.object(dc_events, "_wait_for_global_dc_rate_limit", nowait):
            asyncio.run(dc_events._async_handle_sticker_tap(b, 1, 55, 3))
        self.assertEqual(self.answers, [{"k": "err", "id": RID, "r": "send"}])
        self.assertFalse(os.path.exists(os.path.dirname(seen[0])))

    def test_acks_and_other_updates_cost_one_rpc_and_nothing_else(self):
        rpc = self.tap({"k": "ack", "id": RID})
        self.assertEqual(rpc.get_message.call_count, 0)
        self.assertEqual((self.sent, self.answers), ([], []))

    def test_the_update_is_found_by_its_serial_not_by_position(self):
        rpc = MagicMock()
        rpc.get_webxdc_status_updates.return_value = json.dumps([{"payload": self.req(i=0), "serial": 4}, {"payload": self.req(i=1, rid="zzzzzzzzzzzz"), "serial": 5}])
        rpc.get_message.return_value = Message({"fromId": 1, "viewType": "Webxdc", "file": self.app, "chatId": 10})
        b = MagicMock()
        b.rpc = rpc

        async def nowait():
            return None
        with patch.object(dc_events, "_sticker_cache_root", lambda: self.root), \
                patch.object(bot, "_dc_send_msg_with_stats", lambda *a: self.sent.append(a[3]) or 1), patch.object(dc_events, "_wait_for_global_dc_rate_limit", nowait):
            asyncio.run(dc_events._async_handle_sticker_tap(b, 1, 55, 5))
        rpc.get_webxdc_status_updates.assert_called_once_with(1, 55, 4)
        self.assertEqual(len(self.sent), 1)


class TestEventGate(unittest.TestCase):
    def test_an_update_event_is_logged_when_it_reaches_the_handler(self):
        sp._tap_events.clear()
        loop = MagicMock()
        loop.is_running.return_value = True

        def fake_run(coro, lp):
            coro.close()
        with patch.object(bot, "main_loop", loop), patch.object(asyncio, "run_coroutine_threadsafe", fake_run), \
                self.assertLogs(dc_events.logger, "INFO") as cm:
            dc_events.handle_dc_webxdc_update(MagicMock(), 1, SimpleNamespace(msg_id=5, status_update_serial=3))
            dc_events.handle_dc_webxdc_update(MagicMock(), 1, SimpleNamespace(msg_id="5", status_update_serial=3))
        self.assertTrue(any("Webxdc update event: msg 5 serial 3" in m for m in cm.output))
        self.assertTrue(any("no usable msg_id" in m for m in cm.output))

    def test_the_core_event_carries_the_fields_the_handler_reads(self):
        from deltachat2.types import CoreEvent
        ev = CoreEvent({"kind": "WebxdcStatusUpdate", "msgId": 5, "statusUpdateSerial": 3})   # core's JSON-RPC spelling
        self.assertEqual((ev.msg_id, ev.status_update_serial), (5, 3))

    def setUp(self):
        sp._tap_events.clear()

    def test_updates_of_any_app_are_examined_at_a_bounded_rate(self):
        loop = MagicMock()
        loop.is_running.return_value = True
        scheduled = []

        def fake_run(coro, lp):
            scheduled.append(coro)
            coro.close()
        with patch.object(bot, "main_loop", loop), patch.object(asyncio, "run_coroutine_threadsafe", fake_run):
            for n in range(sp.TAP_EVENTS_PER_MIN + 200):
                dc_events.handle_dc_webxdc_update(MagicMock(), 1, SimpleNamespace(msg_id=5, status_update_serial=n + 1))
        self.assertEqual(len(scheduled), sp.TAP_EVENTS_PER_MIN)

    def test_a_malformed_event_is_ignored(self):
        loop = MagicMock()
        loop.is_running.return_value = True
        with patch.object(bot, "main_loop", loop), patch.object(asyncio, "run_coroutine_threadsafe") as run:
            for ev in (SimpleNamespace(), SimpleNamespace(msg_id="5", status_update_serial=1), SimpleNamespace(msg_id=5, status_update_serial=0),
                       SimpleNamespace(msg_id=True, status_update_serial=1)):
                dc_events.handle_dc_webxdc_update(MagicMock(), 1, ev)
        run.assert_not_called()

    def test_the_handler_is_registered_for_status_updates(self):
        with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bot.py")) as f:
            src = f.read()
        self.assertIn("RawEvent(EventType.WEBXDC_STATUS_UPDATE))(handle_dc_webxdc_update)", src)


class TestAppStructure(TapBase):
    def js(self):
        return zipfile.ZipFile(self.res.path).read("app.js").decode()

    def test_the_app_asks_the_bot_first_and_falls_back_on_timeout_or_error(self):
        js = self.js()
        self.assertIn("sendUpdate({payload:{k:'sticker',id:id,i:i,n:String(w.selfName||'').slice(0,64)}},'')", js)
        self.assertIn("setUpdateListener", js)
        self.assertIn("p.k==='ack'", js)
        self.assertIn("p.k==='err'", js)
        self.assertNotIn("@@", js)
        self.assertIn(f"ACK_MS={sp.ACK_TIMEOUT_MS}", js)
        self.assertEqual(js.count("viaChat(q.s,true)"), 2)        # the timeout and the err branch
        self.assertIn("sendToChat", js)
        self.assertEqual(sp.ACK_TIMEOUT_MS, 10000)

    def test_pack_json_names_the_cache_entry_and_build(self):
        d = json.loads(zipfile.ZipFile(self.res.path).read("pack.json"))
        self.assertEqual(d, {"name": "cats", "build": self.res.build})
        self.assertEqual(sp.read_pack_identity(self.app), ("cats", self.res.build))
        self.assertEqual(sp._read_cache(self.root, "cats").build, self.res.build)

    def test_an_app_of_the_old_format_is_rebuilt(self):
        self.assertEqual(sp.APP_FORMAT, 4)


HARNESS = r"""
const [,, appjs, scenario, ack] = process.argv;
const fs = require('fs');
const out = {updates: [], chat: [], toasts: []};
function el(){const e={children:[],handlers:{},style:{},hidden:false,textContent:'',classList:{add(){},remove(){}},
 addEventListener(n,f){(e.handlers[n]=e.handlers[n]||[]).push(f)},appendChild(c){e.children.push(c)}};return e}
const ids={};
global.document={getElementById(i){return ids[i]=ids[i]||el()},createElement(){return el()},title:''};
global.navigator={language:'en'};
let listener=null;
const w={PACK:{title:'T',items:[{f:'s/1.webp',x:'webp',e:'a'},{f:'s/2.webp',x:'webp',e:'b'}]}};
if(scenario!=='nobot'){
 w.webxdc={selfName:'Alice',sendUpdate(u,d){out.updates.push([u,d])},setUpdateListener(f,s){listener=f},sendToChat(m){out.chat.push(m.file.name);return Promise.resolve()}};
}else{ w.webxdc={sendToChat(m){out.chat.push(m.file.name);return Promise.resolve()}}; }
global.window=w;
global.fetch=()=>Promise.resolve({blob:()=>Promise.resolve('B')});
global.FileReader=function(){this.readAsDataURL=()=>{this.result='data:;base64,QUJD';setTimeout(()=>this.onload(),0)}};
const src=fs.readFileSync(appjs,'utf8').replace(/ACK_MS=\d+/,'ACK_MS='+ack);
eval(src);
const cell=ids.grid.children[1];
const fire=(n)=>(cell.handlers[n]||[]).forEach(f=>f({clientX:0,clientY:0}));
fire('pointerdown');
setTimeout(()=>{
 const id=out.updates.length?out.updates[0][0].payload.id:null;
 if(scenario==='ack')listener({payload:{k:'ack',id}});
 if(scenario==='err')listener({payload:{k:'err',id,r:'gone'}});
 if(scenario==='echo')listener({payload:out.updates[0][0].payload});
 if(scenario==='stranger')listener({payload:{k:'ack',id:'someoneelse12345'}});
 setTimeout(()=>{out.toast=ids.toast.textContent;console.log(JSON.stringify(out));process.exit(0)},Number(ack)+150);
},600);
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class TestAppRunsInNode(TapBase):
    def run_app(self, scenario, ack=200):
        d = tempfile.mkdtemp()
        try:
            app = os.path.join(d, "app.js")
            with open(app, "wb") as f:
                f.write(zipfile.ZipFile(self.res.path).read("app.js"))
            h = os.path.join(d, "h.js")
            with open(h, "w") as f:
                f.write(HARNESS)
            r = subprocess.run(["node", h, app, scenario, str(ack)], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout.strip().splitlines()[-1])
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_an_ack_means_the_bot_sent_it_and_nothing_goes_to_sendToChat(self):
        o = self.run_app("ack")
        self.assertEqual(len(o["updates"]), 1)
        u, descr = o["updates"][0]
        self.assertEqual((u["payload"]["k"], u["payload"]["i"], descr), ("sticker", 1, ""))
        self.assertEqual(u["payload"]["n"], "Alice")                  # webxdc.selfName of the fake client
        self.assertRegex(u["payload"]["id"], r"^[A-Za-z0-9_-]{8,40}$")
        self.assertEqual(o["chat"], [])
        self.assertEqual(o["toast"], "Sent")

    def test_no_answer_falls_back_to_sendToChat_after_the_timeout(self):
        o = self.run_app("timeout")
        self.assertEqual(len(o["updates"]), 1)
        self.assertEqual(o["chat"], ["sticker.webp"])
        self.assertIn("did not answer", o["toast"])

    def test_the_own_update_echo_is_not_taken_for_an_answer(self):
        o = self.run_app("echo")
        self.assertEqual(o["chat"], ["sticker.webp"])      # the app's own request is echoed to its listener; only the timeout answers

    def test_an_error_answer_falls_back_at_once(self):
        o = self.run_app("err", ack=5000)
        self.assertEqual(o["chat"], ["sticker.webp"])
        self.assertIn("could not send", o["toast"])

    def test_an_ack_for_another_request_does_not_cancel_the_fallback(self):
        o = self.run_app("stranger")
        self.assertEqual(o["chat"], ["sticker.webp"])

    def test_a_client_without_sendUpdate_goes_straight_to_sendToChat(self):
        o = self.run_app("nobot")
        self.assertEqual(o["updates"], [])
        self.assertEqual(o["chat"], ["sticker.webp"])


if __name__ == "__main__":
    unittest.main()
