"""2.44.1: what a link preview reads through the userbot, and the one-time reset of the preview cache.

The lookup tests use a real TelegramClient with a filled session cache; only the network is replaced."""
import asyncio
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import database
import bot
import dc_events
from telethon import TelegramClient, types
from telethon.sessions import MemorySession
from telethon.tl import functions

MARK = "preview_cache_generation"


def channel(channel_id, title, username=None, usernames=None):
    return types.Channel(id=channel_id, title=title, photo=types.ChatPhotoEmpty(), date=datetime(2026, 1, 1),
                         access_hash=channel_id * 7, broadcast=True, username=username, usernames=usernames)


def extra_name(name, active):
    return types.Username(username=name, editable=False, active=active)


class OfflineClient(TelegramClient):
    """Telethon's own entity resolution; requests are answered from `known`, `public` plays ResolveUsername."""

    def __init__(self, known, public=None):
        super().__init__(MemorySession(), 1, "0" * 32)
        self.known = {c.id: c for c in known}
        self.public = public or {}
        self.session.process_entities(list(known))
        self.get_messages = AsyncMock(return_value=None)

    def is_connected(self):
        return True

    async def __call__(self, request, ordered=False, flood_sleep_threshold=None):
        if isinstance(request, functions.channels.GetChannelsRequest):
            return types.messages.Chats([self.known[i.channel_id] for i in request.id])
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            found = self.public.get(request.username.lower())
            if found is None:
                raise ValueError("not occupied")
            return types.contacts.ResolvedPeer(types.PeerChannel(found.id), chats=[found], users=[])
        raise AssertionError(f"unexpected request {type(request).__name__}")


class TempData(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        old = database.DB_PATH
        database.DB_PATH = os.path.join(self.tmp.name, "bridge.db")
        self.addCleanup(setattr, database, "DB_PATH", old)
        self.addCleanup(database.close_db)
        database.init_db()
        self.cache = Path(self.tmp.name) / "cache" / "posts"


class TestPreviewLookup(TempData):
    def setUp(self):
        super().setUp()
        for state in (dc_events._preview_entities, dc_events._preview_resolve_times, dc_events._preview_work_times):
            state.clear()
            self.addCleanup(state.clear)

    def preview(self, name, known, public=None):
        """Run one preview; returns the ids of the channels whose messages were read."""
        async def go():
            client = OfflineClient(known, public)
            with patch.object(bot, "userbot_client", client), patch.object(dc_events, "_react"), \
                    patch.object(bot, "_extract_public_tg_post_rich", AsyncMock(return_value=None)) as web:
                await dc_events._async_handle_direct_tg_post(MagicMock(), 1, 2, name, 5)
            web.assert_awaited_once_with(name, 5)
            return [c.args[0].id for c in client.get_messages.await_args_list]
        dc_events._preview_entities.clear()
        return asyncio.run(go())

    def test_channel_with_the_requested_username_is_read(self):
        for name in ("example", "Example", "EXAMPLE"):
            with self.subTest(name=name):
                self.assertEqual(self.preview(name, [channel(11, "Some title", username="eXample")]), [11])

    def test_channel_with_an_active_additional_username_is_read(self):
        found = channel(12, "Some title", usernames=[extra_name("first", True), extra_name("Second", True)])
        self.assertEqual(self.preview("second", [found], public={"second": found}), [12])

    def test_lookup_cases_that_are_not_read(self):
        cases = {
            "no username": channel(21, "Example"),
            "another username": channel(22, "Example", username="another"),
            "inactive additional username": channel(23, "Example", usernames=[extra_name("example", False)]),
            "other active usernames": channel(24, "Example", usernames=[extra_name("another", True)]),
        }
        for label, entry in cases.items():
            with self.subTest(label):
                self.assertEqual(self.preview("Example", [entry]), [])
                self.assertIsNone(dc_events._preview_entities["example"][0])


class TestPreviewCacheReset(TempData):
    def fill(self):
        self.cache.mkdir(parents=True, exist_ok=True)
        for name, post_type in (("a_1.jpg", "photo"), ("b_2.xdc", "webxdc")):
            (self.cache / name).write_bytes(b"x")
            database.add_cached_tg_post(name, post_type, "text", str(self.cache / name))
        database.add_cached_tg_post("c/3", "text", "text")
        (self.cache / "leftover.part").write_bytes(b"x")

    def rows(self):
        with database._lock:
            return database._connect().execute("SELECT COUNT(*) FROM telegram_post_cache").fetchone()[0]

    def test_empties_entries_and_files_once(self):
        self.fill()
        dc_events.reset_preview_cache_once()
        self.assertEqual(self.rows(), 0)
        self.assertEqual(list(self.cache.iterdir()), [])
        self.assertEqual(database.get_config(MARK), dc_events.PREVIEW_CACHE_GENERATION)

        self.fill()   # what is cached afterwards stays
        dc_events.reset_preview_cache_once()
        self.assertEqual(self.rows(), 3)
        self.assertEqual(len(list(self.cache.iterdir())), 3)

    def test_cost_does_not_grow_with_the_number_of_entries(self):
        self.cache.mkdir(parents=True)
        for i in range(2000):
            (self.cache / f"c_{i}.jpg").write_bytes(b"x")
            database.add_cached_tg_post(f"c/{i}", "photo", "text", str(self.cache / f"c_{i}.jpg"))
        with patch.object(database, "_connect", wraps=database._connect) as connect:
            started = time.process_time()
            dc_events.reset_preview_cache_once()
            first, cpu = connect.call_count, time.process_time() - started
            dc_events.reset_preview_cache_once()
        print(f"\n[2.44.1] 2000 entries: {cpu * 1000:.0f} ms CPU, {first} database calls; next start {connect.call_count - first}")
        self.assertEqual(self.rows(), 0)
        self.assertLessEqual(first, 3)                        # read the mark, one DELETE, write the mark
        self.assertEqual(connect.call_count - first, 1)       # later starts: the mark only

    def test_fresh_install(self):
        self.assertFalse(self.cache.exists())
        dc_events.reset_preview_cache_once()
        self.assertEqual(database.get_config(MARK), dc_events.PREVIEW_CACHE_GENERATION)
        self.assertFalse(self.cache.exists())

    def test_repeated_at_the_next_start_when_a_file_stays(self):
        self.fill()
        with patch.object(dc_events.os, "unlink", side_effect=PermissionError):
            dc_events.reset_preview_cache_once()
        self.assertEqual(self.rows(), 0)
        self.assertIsNone(database.get_config(MARK))
        dc_events.reset_preview_cache_once()
        self.assertEqual(list(self.cache.iterdir()), [])
        self.assertEqual(database.get_config(MARK), dc_events.PREVIEW_CACHE_GENERATION)

    def test_serve_resets_the_cache_at_start(self):
        self.fill()
        # no token: serve stops right after the reset, before anything is connected
        with patch.object(sys, "argv", ["bot.py", "serve"]), patch.dict(os.environ, {"TELEGRAM_TOKEN": ""}), \
                patch("builtins.print"), self.assertRaises(SystemExit):
            asyncio.run(bot.main())
        self.assertEqual(self.rows(), 0)
        self.assertEqual(list(self.cache.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
