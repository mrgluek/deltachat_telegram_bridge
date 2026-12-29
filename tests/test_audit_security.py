"""Security findings of the 2.40.0 audit (M1-M4, M8, L1, L2, L3). Where a test can run against
v2.39.0 it was run there to confirm it fails on the old code."""
import asyncio
import io
import os
import socket
import stat
import sys
import tempfile
import threading
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import bot
import database
import dc_commands
import dc_events
import dc_helpers
import media
import relay
import security
import tg_events
from PIL import Image

from dc_snapshot import snapshot


class TempDb(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.orig_db = database.DB_PATH
        database.close_db()
        database.DB_PATH = os.path.join(self.temp.name, "sec.db")
        database.init_db()
        self.env = patch.dict(os.environ, {"ADMIN_DC_FINGERPRINT": "", "ADMIN_DC_EMAIL": ""})
        self.env.start()
        security._command_hits.clear() if hasattr(security, "_command_hits") else None

    def tearDown(self):
        database.close_db()
        database.DB_PATH = self.orig_db
        self.env.stop()
        self.temp.cleanup()


# ---- M1: a scraped string is never a local path ---------------------------------------------

class TestScrapedStringsAreNotPaths(TempDb):
    def test_a_file_outside_the_input_directory_is_not_read_as_an_image(self):
        foreign = os.path.join(self.temp.name, "userbot_session.session")
        with open(foreign, "wb") as f:
            f.write(b"SQLite format 3\x00 foreign auth key")
        out = os.path.join(self.temp.name, "out.webp")
        with patch.object(bot, "_is_safe_telegram_url", return_value=False):
            ok = asyncio.run(media._download_image_to_file(foreign, out))
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(out))   # v2.39.0 copied the file to `out` and packed it into the .xdc

    def test_a_file_outside_the_input_directory_is_not_copied_as_a_video(self):
        foreign = os.path.join(self.temp.name, "bridge.db")
        with open(foreign, "wb") as f:
            f.write(b"x" * 100)
        out = os.path.join(self.temp.name, "v.mp4")
        with patch.object(bot, "_is_safe_telegram_url", return_value=False):
            ok = asyncio.run(media._download_video_with_limit(foreign, out, 10_000))
        self.assertFalse(ok)
        self.assertFalse(os.path.exists(out))

    def test_download_image_url_does_not_return_a_foreign_path(self):
        foreign = os.path.join(self.temp.name, "bridge.db")
        open(foreign, "wb").write(b"x")
        with patch.object(bot, "_is_safe_telegram_url", return_value=False):
            self.assertIsNone(asyncio.run(media._download_image_url(foreign)))
        self.assertTrue(os.path.exists(foreign))   # and the caller does not delete it afterwards

    def test_symlink_and_dotdot_into_the_input_directory_do_not_escape(self):
        os.makedirs(media.RICH_POST_INTERMEDIATE_DIR, exist_ok=True)
        target = os.path.join(self.temp.name, "bridge.db")
        open(target, "wb").write(b"x")
        link = os.path.join(media.RICH_POST_INTERMEDIATE_DIR, "link_to_db.jpg")
        try:
            os.symlink(target, link)
            self.assertFalse(media._is_rich_intermediate_file(link))
            self.assertFalse(media._is_rich_intermediate_file(os.path.join(media.RICH_POST_INTERMEDIATE_DIR, "..", "x")))
        finally:
            if os.path.islink(link):
                os.unlink(link)

    def test_files_the_bridge_downloaded_itself_still_work(self):
        os.makedirs(media.RICH_POST_INTERMEDIATE_DIR, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=media.RICH_POST_INTERMEDIATE_DIR, suffix=".jpg", delete=False) as f:
            Image.new("RGB", (40, 30), "red").save(f, format="JPEG")
            src = f.name
        out = os.path.join(self.temp.name, "o.webp")
        try:
            self.assertTrue(media._is_rich_intermediate_file(src))
            self.assertTrue(asyncio.run(media._download_image_to_file(src, out)))
            self.assertGreater(os.path.getsize(out), 0)
        finally:
            os.unlink(src)

    def test_scraper_keeps_only_https_urls(self):
        for raw, kept in (("https://cdn4.telesco.pe/a.jpg", "https://cdn4.telesco.pe/a.jpg"), ("//cdn4.telesco.pe/a.jpg", "https://cdn4.telesco.pe/a.jpg"),
                          ("http://cdn4.telesco.pe/a.jpg", ""), ("/app/data/bridge.db", ""), ("file:///etc/passwd", ""), ("../../x", ""), ("", "")):
            self.assertEqual(media._https_only(raw), kept, raw)

    def test_embed_page_with_planted_paths_yields_no_local_paths(self):
        db_path = os.path.join(self.temp.name, "bridge.db")
        open(db_path, "wb").write(b"x")
        page = (f'<div class="tgme_widget_message_user_photo"><img src="{db_path}"></div>'
                f'<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'{db_path}\')"></a>'
                f'<a class="tgme_widget_message_photo_wrap" style="background-image:url(\'https://cdn4.telesco.pe/ok.jpg\')"></a>'
                f'<a class="tgme_widget_message_video_player" style="background-image:url(\'{db_path}\')"><video src="{db_path}"></video></a>'
                '<div class="tgme_widget_message_text js-message_text">hi</div><time datetime="2026-01-01">x</time>')

        class _Ctx:
            async def __aenter__(self_inner):
                return SimpleNamespace(text=page)

            async def __aexit__(self_inner, *a):
                return False

        with patch.object(media, "_fetch_telegram_bytes", lambda *a, **k: _Ctx()):
            post = asyncio.run(media._extract_public_tg_post_rich("durov", 1))
        urls = list(post.image_urls) + [v.video_url for v in post.videos] + [v.poster_url for v in post.videos] + [post.author_avatar_url]
        self.assertNotIn(db_path, urls)
        self.assertIn("https://cdn4.telesco.pe/ok.jpg", post.image_urls)
        self.assertTrue(all(u == "" or u.startswith("https://") for u in urls))


# ---- M2 / L2 / L1: owner checks ---------------------------------------------------------------

def dc_bot(chat_info=None, contacts=(7,)):
    rpc = MagicMock()
    rpc.get_basic_chat_info.return_value = chat_info or {"chat_type": "Group", "name": "g"}
    rpc.get_chat_contacts.return_value = list(contacts)
    rpc.get_contact.return_value = SimpleNamespace(address="x@example.org", display_name="X", id=7)
    return MagicMock(rpc=rpc)


def bridge_event(from_id=7, payload="-100123", chat_id=20):
    return SimpleNamespace(msg=SimpleNamespace(chat_id=chat_id, from_id=from_id, text="/bridge"), payload=payload, command="/bridge")


class TestBridgeNeedsTheOwner(TempDb):
    def run_bridge(self, from_id=7):
        sent = []
        with patch.object(bot, "_dc_send_msg_with_stats", side_effect=lambda b, a, c, d: sent.append(d.text)), \
                patch.object(bot, "_is_dc_admin", return_value=False), patch.object(bot, "_dc_subadmin_fp", return_value=None):
            dc_commands.bridge_command(dc_bot(contacts=[7, 8]), 1, bridge_event(from_id))
        return sent

    def test_telegram_owner_without_a_dc_admin_closes_the_first_contact_fallback(self):
        database.set_config("admin_tg_id", "555")
        sent = self.run_bridge(from_id=7)   # contact 7 is "the first contact of the chat"
        self.assertTrue(any("Only the configured bot administrator or a sub-admin" in t for t in sent), sent)
        self.assertEqual(database.get_tg_chats(20), [])

    def test_dc_fingerprint_only_owner_also_closes_it(self):
        database.set_config("admin_dc_fingerprint", "A" * 40)
        sent = self.run_bridge(from_id=7)
        self.assertTrue(any("Only the configured bot administrator" in t for t in sent), sent)
        self.assertEqual(database.get_tg_chats(20), [])

    def test_a_bot_without_any_owner_keeps_the_group_creator_fallback(self):
        sent = self.run_bridge(from_id=7)
        self.assertTrue(any("Bridged with Telegram group" in t for t in sent), sent)

    def test_unbridge_is_closed_the_same_way(self):
        database.add_bridge(20, -100123)
        database.set_config("admin_tg_id", "555")
        sent = []
        ev = SimpleNamespace(msg=SimpleNamespace(chat_id=20, from_id=7, text="/unbridge"), payload="", command="/unbridge")
        with patch.object(bot, "_dc_send_msg_with_stats", side_effect=lambda b, a, c, d: sent.append(d.text)), \
                patch.object(bot, "_is_dc_admin", return_value=False), patch.object(bot, "_dc_subadmin_fp", return_value=None):
            dc_commands.unbridge_command(dc_bot(contacts=[7, 8]), 1, ev)
        self.assertTrue(any("Only the configured bot administrator" in t for t in sent), sent)
        self.assertEqual(database.get_tg_chats(20), [-100123])

    def test_bridge_is_refused_in_a_one_to_one_chat_with_the_real_response_shape(self):
        sent = []
        with patch.object(bot, "_dc_send_msg_with_stats", side_effect=lambda b, a, c, d: sent.append(d.text)):
            dc_commands.bridge_command(dc_bot(chat_info={"chat_type": "Single", "name": "me"}), 1, bridge_event())
        self.assertTrue(any("must send that command in a Delta Chat group" in t for t in sent), sent)


class TestInitadminNeedsAKey(TempDb):
    def run_initadmin(self, fp):
        sent = []
        b = dc_bot(chat_info={"chat_type": "Single"})
        with patch.object(bot, "_dc_send_msg_with_stats", side_effect=lambda b_, a, c, d: sent.append(d.text)), \
                patch.object(bot, "_get_contact_fingerprint", return_value=fp):
            dc_commands.initadmin_command(b, 1, SimpleNamespace(msg=SimpleNamespace(chat_id=3, from_id=7, text="/initadmin"), payload="", command="/initadmin"))
        return sent

    def test_without_a_known_key_nobody_becomes_owner(self):
        sent = self.run_initadmin(None)
        self.assertTrue(any("key is not known" in t for t in sent), sent)
        self.assertIsNone(database.get_admin_email())
        self.assertIsNone(database.get_admin_fingerprint())

    def test_with_a_key_both_are_bound(self):
        sent = self.run_initadmin("B" * 40)
        self.assertTrue(any("You are now the admin" in t for t in sent), sent)
        self.assertEqual(database.get_admin_fingerprint(), "B" * 40)
        self.assertEqual(database.get_admin_email(), "x@example.org")


class TestInitadminMigration(TempDb):
    """An existing deploy with admin_dc_email and no fingerprint."""

    def setUp(self):
        super().setUp()
        database.set_config("admin_dc_email", "owner@example.org")
        database.set_config("admin_dc_fingerprint", "")

    def initadmin(self, address, fp):
        sent = []
        b = dc_bot(chat_info={"chat_type": "Single"})
        b.rpc.get_contact.return_value = SimpleNamespace(address=address, display_name="X", id=7)
        with patch.object(bot, "_dc_send_msg_with_stats", side_effect=lambda b_, a, c, d: sent.append(d.text)), \
                patch.object(bot, "_get_contact_fingerprint", return_value=fp):
            dc_commands.initadmin_command(b, 1, SimpleNamespace(msg=SimpleNamespace(chat_id=3, from_id=7, text="/initadmin"), payload="", command="/initadmin"))
        return sent

    def test_the_address_alone_is_not_the_owner_any_more(self):
        b = dc_bot()
        b.rpc.get_contact.return_value = SimpleNamespace(address="owner@example.org", display_name="X", id=7)
        self.assertFalse(dc_helpers._is_dc_admin(b, 1, 7))

    def test_the_owner_binds_the_key_from_their_address(self):
        sent = self.initadmin("owner@example.org", "C" * 40)
        self.assertTrue(any("You are now the admin" in t for t in sent), sent)
        self.assertEqual(database.get_admin_fingerprint(), "C" * 40)
        b = dc_bot()
        with patch.object(dc_helpers, "_get_contact_fingerprint", return_value="C" * 40):
            self.assertTrue(dc_helpers._is_dc_admin(b, 1, 7))

    def test_an_address_only_owner_who_also_has_a_telegram_owner_can_still_bind_the_key(self):
        database.set_config("admin_tg_id", "555")
        sent = self.initadmin("owner@example.org", "E" * 40)
        self.assertTrue(any("You are now the admin" in t for t in sent), sent)
        self.assertEqual(database.get_admin_fingerprint(), "E" * 40)

    def test_a_stranger_is_still_refused_when_a_telegram_owner_is_set(self):
        database.set_config("admin_tg_id", "555")
        sent = self.initadmin("stranger@example.org", "F" * 40)
        self.assertTrue(any("already set" in t for t in sent), sent)
        self.assertIsNone(database.get_admin_fingerprint())

    def test_another_address_cannot_claim_it(self):
        sent = self.initadmin("stranger@example.org", "D" * 40)
        self.assertTrue(any("already set" in t for t in sent), sent)
        self.assertIsNone(database.get_admin_fingerprint())


class TestPrivateChatDetectionUsesTheRealShape(TempDb):
    def test_first_contact_greeting_fires_in_a_private_chat(self):
        if hasattr(dc_events, "_greeted_ids"):
            dc_events._greeted_ids = None
        b = dc_bot(chat_info={"chat_type": "Single", "name": "alice"})
        b.has_command.return_value = False
        sent = []
        msg = snapshot(id=1, chat_id=3, from_id=9, text="hello")
        with patch.object(bot, "_dc_send_msg_with_stats", side_effect=lambda b_, a, c, d: sent.append(d.text)), \
                patch.object(dc_events, "get_dc_help_text", return_value="HELP"), patch.object(bot, "tg_app", None):
            for _ in range(3):
                dc_events.handle_dc_message(b, 1, SimpleNamespace(msg=msg, command="", payload=""))
        self.assertEqual(sent, ["HELP"])   # once, not three times (v2.39.0: never, the check was dead)
        self.assertIsNone(database.get_config("greeted_9"))   # no row per contact; one bounded list

    def test_greeted_list_is_bounded(self):
        dc_events._greeted_ids = None
        for i in range(dc_events._GREETED_MAX + 500):
            dc_events._mark_greeted(i)
        self.assertEqual(len(dc_events._load_greeted()), dc_events._GREETED_MAX)
        dc_events._greeted_ids = None
        self.assertEqual(len(dc_events._load_greeted()), dc_events._GREETED_MAX)   # persisted, still capped

    def test_stats_in_a_private_chat_lists_the_owners_bridges(self):
        database.add_bridge(20, -100123)
        sent = []
        ev = SimpleNamespace(msg=SimpleNamespace(chat_id=3, from_id=7, text="/stats"), payload="", command="/stats")
        b = dc_bot(chat_info={"chat_type": "Single", "name": "me"})
        with patch.object(bot, "_dc_send_msg_with_stats", side_effect=lambda b_, a, c, d: sent.append(d.text)), \
                patch.object(bot, "_is_dc_admin", return_value=True):
            dc_commands.stats_command(b, 1, ev)
        self.assertIn("Bridge Statistics (1 bridge", sent[0])


# ---- M3: image bombs and the event loop -------------------------------------------------------

def flat_png(path, side):
    Image.new("L", (side, side), 255).save(path, format="PNG", compress_level=1)


class TestImageBomb(TempDb):
    def test_the_pixel_limit_is_set_by_importing_the_module_not_by_the_first_rich_post(self):
        import imaging  # noqa: F401
        self.assertEqual(Image.MAX_IMAGE_PIXELS, 25_000_000)

    def test_an_oversized_sticker_is_refused_before_conversion(self):
        p = os.path.join(self.temp.name, "bomb.png")
        flat_png(p, 5200)   # 27 MP, a few KB on disk
        self.assertLess(os.path.getsize(p), 1_000_000)
        self.assertIsNone(relay._sticker_to_webp(p))   # v2.39.0 converted it (RGBA of 27 MP = 108 MB, a 13,000 px side is 676 MB)

    def test_a_normal_sticker_still_converts(self):
        p = os.path.join(self.temp.name, "ok.png")
        flat_png(p, 600)
        out = relay._sticker_to_webp(p)
        self.assertTrue(out and os.path.exists(out))
        os.unlink(out)

    def test_an_oversized_remote_image_is_refused_not_stored_raw(self):
        buf = io.BytesIO()
        Image.new("L", (5200, 5200), 0).save(buf, format="PNG", compress_level=1)

        class _Ctx:
            async def __aenter__(self_inner):
                return SimpleNamespace(content=buf.getvalue())

            async def __aexit__(self_inner, *a):
                return False

        out = os.path.join(self.temp.name, "o.webp")
        with patch.object(bot, "_is_safe_telegram_url", return_value=True), patch.object(media, "_fetch_telegram_bytes", lambda *a, **k: _Ctx()):
            self.assertFalse(asyncio.run(media._download_image_to_file("https://t.me/x.png", out)))
        self.assertFalse(os.path.exists(out))   # v2.39.0 fell back to writing the raw bytes


class TestImageBombAboveTwiceTheLimit(TempDb):
    """Pillow raises DecompressionBombError above 2 x MAX_IMAGE_PIXELS inside Image.open; that
    must not end in the generic fallback that stores the raw bytes."""

    def bomb_bytes(self):
        buf = io.BytesIO()
        Image.new("1", (8000, 8000), 0).save(buf, format="PNG")   # 64 MP, a few KB
        self.assertLess(len(buf.getvalue()), 100_000)
        return buf.getvalue()

    def test_remote_image_over_50_mp_is_refused_not_stored_raw(self):
        data = self.bomb_bytes()

        class _Ctx:
            async def __aenter__(self_inner):
                return SimpleNamespace(content=data)

            async def __aexit__(self_inner, *a):
                return False

        out = os.path.join(self.temp.name, "o.webp")
        with patch.object(bot, "_is_safe_telegram_url", return_value=True), patch.object(media, "_fetch_telegram_bytes", lambda *a, **k: _Ctx()):
            self.assertFalse(asyncio.run(media._download_image_to_file("https://t.me/x.png", out)))
        self.assertFalse(os.path.exists(out))

    def test_local_image_over_50_mp_is_refused_not_copied(self):
        os.makedirs(media.RICH_POST_INTERMEDIATE_DIR, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=media.RICH_POST_INTERMEDIATE_DIR, suffix=".png", delete=False) as f:
            f.write(self.bomb_bytes())
            src = f.name
        out = os.path.join(self.temp.name, "o.webp")
        try:
            self.assertFalse(asyncio.run(media._download_image_to_file(src, out)))
        finally:
            os.unlink(src)
        self.assertFalse(os.path.exists(out))

    def test_sticker_over_50_mp_is_refused(self):
        p = os.path.join(self.temp.name, "bomb.png")
        with open(p, "wb") as f:
            f.write(self.bomb_bytes())
        self.assertIsNone(relay._sticker_to_webp(p))


class TestWorkRunsOffTheEventLoop(TempDb):
    """Pillow, zip and DNS must run on worker threads. The same harness ran against v2.39.0."""

    def test_image_resize_and_encode_run_in_a_worker_thread(self):
        threads = []
        orig_save = Image.Image.save

        def save(self_img, *a, **k):
            threads.append(threading.current_thread())
            return orig_save(self_img, *a, **k)

        os.makedirs(media.RICH_POST_INTERMEDIATE_DIR, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=media.RICH_POST_INTERMEDIATE_DIR, suffix=".jpg", delete=False) as f:
            Image.new("RGB", (2000, 1500), "blue").save(f, format="JPEG")
            src = f.name
        try:
            with patch.object(Image.Image, "save", save):
                asyncio.run(media._download_image_to_file(src, os.path.join(self.temp.name, "o.webp")))
        finally:
            os.unlink(src)
        self.assertTrue(threads)
        self.assertNotIn(threading.main_thread(), threads)

    def test_dns_lookup_runs_in_a_worker_thread(self):
        threads = []

        def getaddrinfo(host, *a, **k):
            threads.append(threading.current_thread())
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("149.154.167.99", 0))]

        class _Ctx:
            async def __aenter__(self_inner):
                return None

            async def __aexit__(self_inner, *a):
                return False

        with patch("socket.getaddrinfo", getaddrinfo), patch.object(media, "_fetch_telegram_bytes", lambda *a, **k: _Ctx()):
            asyncio.run(media._download_image_to_file("https://t.me/x.jpg", os.path.join(self.temp.name, "o.webp")))
        self.assertTrue(threads)
        self.assertNotIn(threading.main_thread(), threads)

    def test_zip_packaging_runs_in_a_worker_thread(self):
        threads = []
        orig_init = zipfile.ZipFile.__init__

        def init(self_zip, *a, **k):
            threads.append(threading.current_thread())
            return orig_init(self_zip, *a, **k)

        post = SimpleNamespace(text_markdown="hello", text_html="<p>hello</p>", image_urls=[], videos=[], username="durov", post_id=1,
                               author_name="Durov", author_avatar_url="", teaser="hello", published_date="", views="", is_rich=True, album_post_ids=[1])
        out = os.path.join(self.temp.name, "p.xdc")
        with patch.object(zipfile.ZipFile, "__init__", init):
            ok = asyncio.run(media._package_tg_post_webxdc(post, out))
        self.assertTrue(ok)
        self.assertTrue(threads)
        self.assertNotIn(threading.main_thread(), threads)


# ---- M4: updates are handled concurrently, one chat at a time ---------------------------------

class TestConcurrentUpdates(unittest.TestCase):
    def test_a_slow_chat_does_not_hold_up_another_chat_but_keeps_its_own_order(self):
        log = []

        @tg_events._per_chat_serial
        async def handler(update, context):
            log.append(("start", update.effective_chat.id, update.n))
            await asyncio.sleep(update.delay)
            log.append(("end", update.effective_chat.id, update.n))

        def upd(chat, n, delay):
            return SimpleNamespace(effective_chat=SimpleNamespace(id=chat), n=n, delay=delay)

        async def scenario():
            await asyncio.gather(handler(upd(1, 1, 0.3), None), handler(upd(1, 2, 0), None), handler(upd(2, 3, 0), None))

        asyncio.run(scenario())
        self.assertLess(log.index(("end", 2, 3)), log.index(("end", 1, 1)))        # chat 2 did not wait for chat 1's slow update
        self.assertLess(log.index(("end", 1, 1)), log.index(("start", 1, 2)))      # inside chat 1 the order is kept

    def test_a_lock_with_a_waiter_is_not_evicted_so_one_chat_never_runs_twice_at_once(self):
        running = {"now": 0, "max": 0}
        gate = None

        @tg_events._per_chat_serial
        async def handler(update, context):
            if update.hold:
                running["now"] += 1
                running["max"] = max(running["max"], running["now"])
                await gate.wait() if update.n == 1 else await asyncio.sleep(0.05)
                running["now"] -= 1

        def upd(chat, n, hold=False):
            return SimpleNamespace(effective_chat=SimpleNamespace(id=chat), n=n, hold=hold)

        async def scenario():
            nonlocal gate
            gate = asyncio.Event()
            a = asyncio.create_task(handler(upd(1, 1, True), None))
            await asyncio.sleep(0)
            b = asyncio.create_task(handler(upd(1, 2, True), None))      # waits for the lock of chat 1
            await asyncio.sleep(0)
            gate.set()                                                    # A finishes, B is woken but has not run yet
            fillers = [asyncio.create_task(handler(upd(1000 + i, 0), None)) for i in range(2100)]   # many other chats: eviction
            c = asyncio.create_task(handler(upd(1, 3, True), None))      # a new update of chat 1
            await asyncio.gather(a, b, c, *fillers)

        asyncio.run(scenario())
        self.assertEqual(running["max"], 1, "two updates of one chat ran at the same time")

    def test_reactions_are_serialized_with_the_messages_of_their_chat(self):
        import inspect
        src = inspect.getsource(tg_events)
        self.assertRegex(src, r"@_per_chat_serial\nasync def handle_tg_reaction\(")

    def test_the_setting_is_read_and_clamped(self):
        with patch.dict(os.environ, {"TG_CONCURRENT_UPDATES": "9999"}):
            self.assertEqual(bot._env_int("TG_CONCURRENT_UPDATES", 16), 256)
        with patch.dict(os.environ, {"TG_CONCURRENT_UPDATES": "junk"}):
            self.assertEqual(bot._env_int("TG_CONCURRENT_UPDATES", 16), 16)
        with patch.dict(os.environ, {"TG_CONCURRENT_UPDATES": "0"}):
            self.assertEqual(bot._env_int("TG_CONCURRENT_UPDATES", 16), 1)

    def test_the_application_is_built_with_concurrent_updates(self):
        src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bot.py")).read()
        self.assertIn(".concurrent_updates(TG_CONCURRENT_UPDATES)", src)


# ---- M8: owner-only files ---------------------------------------------------------------------

class TestFileModes(unittest.TestCase):
    def test_existing_world_readable_session_and_account_files_are_fixed(self):
        import file_perms
        with tempfile.TemporaryDirectory() as d:
            data = os.path.join(d, "data")
            acc = os.path.join(data, "tgbridge", "accounts", "abc")
            os.makedirs(acc)
            files = [os.path.join(data, "userbot_session.session"), os.path.join(data, "bridge.db"), os.path.join(acc, "dc.db")]
            for f in files:
                open(f, "w").write("data")
                os.chmod(f, 0o644)
            os.chmod(data, 0o755)
            os.chmod(acc, 0o755)
            changed = file_perms.harden_data_dir(data, os.path.join(data, "userbot_session"))
            self.assertGreaterEqual(changed, 5)
            for f in files:
                self.assertEqual(stat.S_IMODE(os.stat(f).st_mode), 0o600, f)
            self.assertEqual(stat.S_IMODE(os.stat(data).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.stat(acc).st_mode), 0o700)
            self.assertEqual(file_perms.harden_data_dir(data, os.path.join(data, "userbot_session")), 0)   # idempotent

    def test_symlinks_are_not_followed(self):
        import file_perms
        with tempfile.TemporaryDirectory() as d:
            outside = os.path.join(d, "outside.txt")
            open(outside, "w").write("x")
            os.chmod(outside, 0o644)
            data = os.path.join(d, "data")
            os.makedirs(data)
            os.symlink(outside, os.path.join(data, "userbot_session.session"))
            file_perms.harden_session_files(os.path.join(data, "userbot_session"))
            self.assertEqual(stat.S_IMODE(os.stat(outside).st_mode), 0o644)

    def test_harden_data_dir_does_not_follow_symlinked_files_or_directories(self):
        import file_perms
        with tempfile.TemporaryDirectory() as d:
            outside_dir = os.path.join(d, "outside_dir")
            os.makedirs(outside_dir)
            os.chmod(outside_dir, 0o755)
            outside_file = os.path.join(d, "outside.txt")
            with open(outside_file, "w") as f:
                f.write("x")
            os.chmod(outside_file, 0o644)
            data = os.path.join(d, "data")
            os.makedirs(data)
            os.symlink(outside_dir, os.path.join(data, "linked_dir"))
            os.symlink(outside_file, os.path.join(data, "linked_file"))
            file_perms.harden_data_dir(data)
            self.assertEqual(stat.S_IMODE(os.stat(outside_dir).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.stat(outside_file).st_mode), 0o644)

    def test_run_cli_hardens_before_anything_else(self):
        src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bot.py")).read()
        body = src.split("def run_cli():", 1)[1]
        self.assertLess(body.index("_harden_runtime()"), body.index('if "init" in sys.argv'))
        self.assertIn("os.umask(0o077)", src)


# ---- L3: unbounded structures ----------------------------------------------------------------

class TestBounds(unittest.TestCase):
    def test_admin_alert_dicts_are_bounded(self):
        import logging_setup
        logging_setup._admin_alert_last_sent.clear()
        logging_setup._admin_alert_suppressed.clear()
        for i in range(5000):
            logging_setup._admin_alert_check(f"error text {i}")
        self.assertLessEqual(len(logging_setup._admin_alert_last_sent), logging_setup.ADMIN_ALERT_MAX_KEYS)

    def test_userbot_queue_drops_events_beyond_the_cap(self):
        import userbot

        async def scenario():
            userbot._channel_queues.clear()
            userbot._channel_workers.clear()
            userbot._channel_pending.clear()
            event = SimpleNamespace(message=SimpleNamespace(id=1), chat_id=-100555)
            with patch.object(userbot, "_is_bridged_userbot_chat", return_value=True), \
                    patch.object(userbot, "_channel_queue_worker", AsyncMock()):
                for i in range(userbot.USERBOT_QUEUE_MAX + 300):
                    await userbot._queue_userbot_event(-100555, "new", event)
            return userbot._channel_queues[-100555].qsize()

        try:
            self.assertEqual(asyncio.run(scenario()), userbot.USERBOT_QUEUE_MAX)
        finally:   # global state other tests (the send limiter's backlog count) read
            userbot._channel_queues.clear()
            userbot._channel_workers.clear()
            userbot._channel_pending.clear()
            userbot._channel_queued_max.clear()
            userbot._dropped_from.clear()

    def test_owner_notices_are_throttled(self):
        security._notice_times.clear()
        allowed = sum(security.owner_notice_allowed("channel_admin", key) for key in range(100))
        self.assertEqual(allowed, 6)
        self.assertFalse(security.owner_notice_allowed("channel_admin", 0))
        security._notice_times.clear()
        self.assertTrue(security.owner_notice_allowed("bulk", "c", per_key_seconds=900))
        self.assertFalse(security.owner_notice_allowed("bulk", "c", per_key_seconds=900))

    def test_downloads_are_not_requested_for_a_chat_over_its_rate_limit(self):
        security._rate_limits[77] = [__import__("time").time()] * security.RATE_LIMIT_MAX
        rpc = MagicMock()
        rpc.get_message.return_value = snapshot(id=5, chat_id=77, from_id=20, download_state="Available", view_type="File", text="big file")
        b = MagicMock(rpc=rpc)
        dc_events._seen_pre_messages.clear()
        with patch.object(database, "get_tg_chats", return_value=[-1001]), patch.object(dc_events, "request_attachment_download") as req, \
                patch.object(dc_events, "filtered_sender_fp", return_value=None):
            self.assertTrue(dc_events.handle_pre_message(b, 1, 5))
        req.assert_not_called()
        security._rate_limits.pop(77, None)


if __name__ == "__main__":
    unittest.main()
