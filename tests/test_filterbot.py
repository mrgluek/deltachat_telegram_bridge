"""2.39.0: /filterbot keeps chosen senders (by key fingerprint) out of Telegram."""
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import database
import security

TEST_DB = "test_filterbot.db"
FP1 = "A" * 40
FP2 = "B" * 40


class TestFilteredBots(unittest.TestCase):
    def setUp(self):
        self.orig = database.DB_PATH
        database.DB_PATH = TEST_DB
        database.init_db()
        security._reload_bot_filter_cache()

    def tearDown(self):
        database.DB_PATH = self.orig
        security._reload_bot_filter_cache()
        for f in (TEST_DB, TEST_DB + "-wal", TEST_DB + "-shm"):
            if os.path.exists(f):
                os.remove(f)

    def test_add_list_remove(self):
        self.assertTrue(database.add_filtered_bot(FP1, "Bot@Example.org", "WebPreview Bot"))
        self.assertFalse(database.add_filtered_bot(FP1, "x@example.org"))
        self.assertFalse(database.add_filtered_bot("short"))
        self.assertTrue(database.add_filtered_bot("b" * 2 + ":" + "B" * 38))
        self.assertEqual(database.get_filtered_bots()[0], ("bot@example.org", FP1, "WebPreview Bot"))
        self.assertEqual(database.remove_filtered_bot("webpreview BOT"), 1)
        self.assertEqual(database.remove_filtered_bot(FP2[-8:]), 1)
        self.assertEqual(database.remove_filtered_bot("nobody"), 0)
        self.assertEqual(database.get_filtered_bots(), [])

    def test_remove_by_email_and_fp_suffix(self):
        database.add_filtered_bot(FP1, "bot@example.org", "")
        self.assertEqual(database.remove_filtered_bot("BOT@example.org"), 1)
        database.add_filtered_bot(FP1)
        self.assertEqual(database.remove_filtered_bot(FP1[-8:]), 1)

    def test_update_info(self):
        database.add_filtered_bot(FP1)
        database.update_filtered_bot_info(FP1, "New@Example.org", "Bot")
        database.update_filtered_bot_info(FP1, "", "")
        self.assertEqual(database.get_filtered_bots(), [("new@example.org", FP1, "Bot")])


class TestFilteredSender(unittest.TestCase):
    def setUp(self):
        self.orig = database.DB_PATH
        database.DB_PATH = TEST_DB
        database.init_db()
        security._reload_bot_filter_cache()
        self.bot = MagicMock()

    def tearDown(self):
        database.DB_PATH = self.orig
        security._reload_bot_filter_cache()
        for f in (TEST_DB, TEST_DB + "-wal", TEST_DB + "-shm"):
            if os.path.exists(f):
                os.remove(f)

    def test_empty_list_costs_no_rpc(self):
        with patch("security.dc_fingerprint.get_contact_fingerprint") as gf:
            for _ in range(1000):
                self.assertIsNone(security.filtered_sender_fp(self.bot, 1, 50))
            gf.assert_not_called()

    def test_match_and_cache_bound(self):
        database.add_filtered_bot(FP1)
        security._reload_bot_filter_cache()
        with patch("security.dc_fingerprint.get_contact_fingerprint", return_value=FP1) as gf:
            for _ in range(1000):
                self.assertEqual(security.filtered_sender_fp(self.bot, 1, 50), FP1)
            self.assertEqual(gf.call_count, 1)  # one lookup, not one per message
        with patch("security.dc_fingerprint.get_contact_fingerprint", return_value=FP2) as gf:
            self.assertIsNone(security.filtered_sender_fp(self.bot, 1, 51))
            self.assertIsNone(security.filtered_sender_fp(self.bot, 1, 51))
            self.assertEqual(gf.call_count, 1)

    def test_no_key_and_system_contacts(self):
        database.add_filtered_bot(FP1)
        security._reload_bot_filter_cache()
        with patch("security.dc_fingerprint.get_contact_fingerprint", return_value=None) as gf:
            self.assertIsNone(security.filtered_sender_fp(self.bot, 1, 60))
            self.assertIsNone(security.filtered_sender_fp(self.bot, 1, 5))  # system contact: no lookup
            self.assertEqual(gf.call_count, 1)


class TestFilterbotCommand(unittest.TestCase):
    def setUp(self):
        self.orig = database.DB_PATH
        database.DB_PATH = TEST_DB
        database.init_db()
        security._reload_bot_filter_cache()
        import dc_commands
        self.dc = dc_commands
        self.bot = MagicMock()
        self.sent = []
        self.patches = [
            patch("bot._is_dc_admin", return_value=True),
            patch("bot._dc_send_msg_with_stats", side_effect=lambda b, a, c, m: self.sent.append(m.text)),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        database.DB_PATH = self.orig
        security._reload_bot_filter_cache()
        for f in (TEST_DB, TEST_DB + "-wal", TEST_DB + "-shm"):
            if os.path.exists(f):
                os.remove(f)

    def _event(self, payload):
        ev = MagicMock()
        ev.payload = payload
        ev.msg.file = None
        return ev

    def _contacts(self, rows):
        """rows: {cid: (address, name, fingerprint)}"""
        self.bot.rpc.get_contact_ids.return_value = list(rows)
        def get_contact(accid, cid):
            a, n, _f = rows[cid]
            return {"address": a, "display_name": n, "is_key_contact": True}
        self.bot.rpc.get_contact.side_effect = get_contact
        patcher = patch("bot._get_contact_fingerprint", side_effect=lambda b, a, cid, c=None: rows[cid][2])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_by_fingerprint_saves_it(self):
        self.dc.dc_filterbot_command(self.bot, 1, self._event(" ".join([FP1[i:i + 4] for i in range(0, 40, 4)])))
        self.assertEqual([f for _e, f, _n in database.get_filtered_bots()], [FP1])
        self.assertIn(FP1, security._filtered_bot_fps)

    def test_by_name_saves_the_fingerprint(self):
        self._contacts({10: ("wp@example.org", "WebPreview Bot", FP1)})
        self.dc.dc_filterbot_command(self.bot, 1, self._event("webpreview"))
        self.assertEqual(database.get_filtered_bots(), [("wp@example.org", FP1, "WebPreview Bot")])

    def test_ambiguous_name_is_refused(self):
        self._contacts({10: ("a@example.org", "Preview A", FP1), 11: ("b@example.org", "Preview B", FP2)})
        self.dc.dc_filterbot_command(self.bot, 1, self._event("preview"))
        self.assertEqual(database.get_filtered_bots(), [])
        self.assertIn("2 contacts match", self.sent[-1])

    def test_unknown_name(self):
        self.bot.rpc.get_contact_ids.return_value = []
        self.dc.dc_filterbot_command(self.bot, 1, self._event("ghost"))
        self.assertEqual(database.get_filtered_bots(), [])
        self.assertIn("No known key", self.sent[-1])

    def test_filters_lists_bots_and_del_removes(self):
        database.add_filtered_bot(FP1, "wp@example.org", "WebPreview Bot")
        self.dc.dc_filters_command(self.bot, 1, self._event(""))
        self.assertIn("WebPreview Bot", self.sent[-1])
        self.assertIn(FP1[-8:], self.sent[-1])
        self.dc.dc_filterbotdel_command(self.bot, 1, self._event("webpreview bot"))
        self.assertEqual(database.get_filtered_bots(), [])


if __name__ == "__main__":
    unittest.main()
