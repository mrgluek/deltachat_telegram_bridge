"""2.40.2: one parser for channel/chat references, and plain quotes in Delta Chat replies.

`/channeladd https://t.me/retra/` (trailing slash) looked up "" and answered with
`Cannot find any entity corresponding to &quot;&quot;`.
"""
import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot
import tg_events
import userbot
from formatting import parse_tg_target, to_dc_markdown, TgTarget


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


U = lambda v: TgTarget("username", v)
I = lambda v: TgTarget("id", v)
V = lambda v: TgTarget("invite", v)


class TestParseTgTarget(unittest.TestCase):
    CASES = [
        # plain names
        ("@retra", U("retra")), ("retra", U("retra")), ("  @retra  ", U("retra")),
        ("@Retra_News", U("Retra_News")),
        # short names that exist (official bots, 4-character Fragment names)
        ("gif", U("gif")), ("@wiki", U("wiki")), ("t.me/bing", U("bing")), ("@imdb", U("imdb")),
        ("@abcd", U("abcd")), ("t.me/abcd/", U("abcd")),
        # t.me forms
        ("https://t.me/retra", U("retra")), ("http://t.me/retra", U("retra")),
        ("t.me/retra", U("retra")), ("t.me/retra/", U("retra")),
        ("https://t.me/retra/", U("retra")), ("https://t.me/retra//", U("retra")),
        ("https://www.t.me/retra", U("retra")), ("HTTPS://T.ME/retra", U("retra")),
        ("t.me/retra?x=y", U("retra")), ("t.me/retra/?x=y", U("retra")),
        ("t.me/retra#x", U("retra")), ("t.me/retra/#x", U("retra")),
        ("t.me/s/retra", U("retra")), ("https://t.me/s/retra/", U("retra")),
        ("t.me/s/retra/123", U("retra")), ("t.me/s/retra?before=5", U("retra")),
        ("t.me/retra/123", U("retra")), ("https://t.me/retra/123?single", U("retra")),
        # telegram.me
        ("telegram.me/retra", U("retra")), ("https://telegram.me/retra/", U("retra")),
        ("http://telegram.me/s/retra", U("retra")), ("telegram.me/retra/123", U("retra")),
        ("telegram.me/retra?x=y", U("retra")),
        # numeric IDs, as before
        ("123456", I(123456)), ("-1001234567890", I(-1001234567890)),
        ("@123456", I(123456)), ("+5", I(5)),
        # invite links keep going to the invite path
        ("https://t.me/+AbCdEfGhIjK", V("AbCdEfGhIjK")), ("t.me/+AbC-d_E", V("AbC-d_E")),
        ("t.me/joinchat/AbCdEfGh", V("AbCdEfGh")), ("https://t.me/joinchat/AbC/", V("AbC")),
        ("telegram.me/+AbCdEfGh", V("AbCdEfGh")), ("t.me/+AbCdEfGh?x=y", V("AbCdEfGh")),
    ]
    INVALID = [
        "", "   ", "\t\n", None, 123, "@", "@@retra", "t.me", "t.me/", "https://t.me/", "https://t.me//",
        "t.me/s", "t.me/s/", "t.me/joinchat", "t.me/joinchat/", "t.me/+", "t.me/?x=y", "t.me/#x",
        "a", "ab", "@a", "@ab", "t.me/a", "t.me/ab",     # shorter than 3 characters
        "1abcde", "_abcde", "t.me/1retra", "abcde_",      # must start with a letter, not end with _
        "a" * 33, "re tra", "retra foo", "t.me/re tra",
        "re-tra", "retra.", "ретра_новости", "retra​",
        'retra"', "<b>retra</b>", "retra/", "retra/123", "https://example.com/retra",
        "https://t.me.evil.com/retra", "evilt.me/retra", "t.me/+ab c", "t.me/+ab$",
        "t.me/c/123/45",
    ]

    def test_table(self):
        for raw, want in self.CASES:
            with self.subTest(raw=raw):
                self.assertEqual(parse_tg_target(raw), want)

    def test_invalid(self):
        for raw in self.INVALID:
            with self.subTest(raw=raw):
                self.assertIsNone(parse_tg_target(raw))

    def test_length_limits(self):
        self.assertEqual(parse_tg_target("a" * 5), U("a" * 5))
        self.assertEqual(parse_tg_target("a" * 32), U("a" * 32))
        self.assertEqual(parse_tg_target("a" * 3), U("a" * 3))
        self.assertIsNone(parse_tg_target("a" * 2))
        self.assertIsNone(parse_tg_target("a" * 33))


class TestToDcMarkdown(unittest.TestCase):
    def test_quotes_and_amp_are_plain(self):
        out = to_dc_markdown("❌ x: Cannot find &quot;a&quot; &amp; &#x27;b&#x27; &#39;c&#39;")
        self.assertEqual(out, "❌ x: Cannot find \"a\" & 'b' 'c'")

    def test_tags_still_converted(self):
        self.assertEqual(to_dc_markdown("<b>x</b> <i>y</i> <code>z</code>"), "**x** *y* `z`")

    def test_escaped_markup_does_not_become_live(self):
        # Text that came from a user or Telegram was escaped; after unescaping it is literal text.
        # The tags are converted before the entities, so "&lt;b&gt;" can never turn into "**".
        self.assertEqual(to_dc_markdown("&lt;b&gt;x&lt;/b&gt;"), "<b>x</b>")
        self.assertEqual(to_dc_markdown("&lt;code&gt;x&lt;/code&gt;"), "<code>x</code>")
        self.assertNotIn("**", to_dc_markdown("&lt;b&gt;x&lt;/b&gt;"))
        self.assertNotIn("`", to_dc_markdown("&lt;code&gt;x&lt;/code&gt;"))

    def test_no_double_decoding(self):
        self.assertEqual(to_dc_markdown("&amp;lt;b&amp;gt;"), "&lt;b&gt;")
        self.assertEqual(to_dc_markdown("&amp;quot;"), "&quot;")
        self.assertEqual(to_dc_markdown("&amp;amp;"), "&amp;")

    def test_other_entities_left_alone(self):
        self.assertEqual(to_dc_markdown("a?x=1&copy=2 &#96;"), "a?x=1&copy=2 &#96;")

    def test_empty(self):
        self.assertEqual(to_dc_markdown(""), "")


def _patched_bot(entity_exc):
    ub = MagicMock()
    ub.is_connected.return_value = True
    ub.get_entity = AsyncMock(side_effect=entity_exc)
    tg_bot = MagicMock()
    tg_bot.get_chat = AsyncMock(side_effect=Exception("Chat not found"))
    return ub, patch.multiple(bot, dc_bot_instance=MagicMock(), dc_accid=1, userbot_client=ub,
                              tg_app=MagicMock(bot=tg_bot))


class TestChanneladd(unittest.TestCase):
    def test_trailing_slash_looks_up_the_name(self):
        ub, ctx = _patched_bot(Exception('Cannot find any entity corresponding to "retra"'))
        with ctx:
            res = run(tg_events._add_channel_bridge("https://t.me/retra/"))
        ub.get_entity.assert_awaited_once()
        self.assertEqual(ub.get_entity.await_args.args[0], "retra")
        self.assertNotIn('""', res)

    def test_reply_in_delta_chat_has_no_entities(self):
        ub, ctx = _patched_bot(Exception('Cannot find any entity corresponding to "retra" & <more>'))
        with ctx:
            res = run(tg_events._add_channel_bridge("t.me/retra/"))
        self.assertIn("&quot;", res)            # the HTML reply is escaped (Telegram side)
        dc = to_dc_markdown(res)
        self.assertNotIn("&quot;", dc)
        self.assertNotIn("&amp;", dc)
        self.assertIn('corresponding to "retra" & <more>', dc)

    def test_invalid_targets_never_reach_a_lookup(self):
        for raw in ("", "   ", "t.me/", "https://t.me//", "t.me/s/", "ab", "t.me/a"):
            with self.subTest(raw=raw):
                ub, ctx = _patched_bot(Exception("must not be called"))
                with ctx:
                    res = run(tg_events._add_channel_bridge(raw))
                    bot.tg_app.bot.get_chat.assert_not_awaited()
                ub.get_entity.assert_not_awaited()
                self.assertIn("Usage", res)

    def test_invite_link_gets_a_clear_reply(self):
        ub, ctx = _patched_bot(Exception("must not be called"))
        with ctx:
            res = run(tg_events._add_channel_bridge("https://t.me/+AbCdEfGhIjK"))
        ub.get_entity.assert_not_awaited()
        self.assertIn("/userbotjoin", res)

    def test_numeric_id_as_before(self):
        ub, ctx = _patched_bot(Exception("nope"))
        with ctx:
            run(tg_events._add_channel_bridge("-1001234567890"))
        self.assertEqual(ub.get_entity.await_args.args[0], -1001234567890)


class TestBotsend(unittest.TestCase):
    def test_link_and_invalid(self):
        ub, ctx = _patched_bot(Exception("boom"))
        with ctx, patch("tg_events.database.get_channel_by_id", return_value=None):
            run(tg_events._send_bot_message("https://t.me/some_bot/", "hi"))
            self.assertEqual(ub.get_entity.await_args.args[0], "@some_bot")
            ub.get_entity.reset_mock()
            res = run(tg_events._send_bot_message("t.me/", "hi"))
        ub.get_entity.assert_not_awaited()
        self.assertIn("Usage", res)

    def test_db_channel_number_still_works(self):
        ub, ctx = _patched_bot(Exception("boom"))
        with ctx, patch("tg_events.database.get_channel_by_id", return_value={"tg_channel_username": "retra"}):
            run(tg_events._send_bot_message("5", "hi"))
        self.assertEqual(ub.get_entity.await_args.args[0], "retra")


class TestCatchupTarget(unittest.TestCase):
    CH = [{"id": 5, "tg_channel_id": -1001234567890, "tg_channel_username": "Retra"}]

    def _run(self, target):
        ub, ctx = _patched_bot(Exception("x"))
        with ctx, patch("userbot.database.get_all_channels", return_value=self.CH), \
                patch("userbot.reconcile_channel_detailed", new=AsyncMock(side_effect=Exception("stop"))):
            return run(userbot.run_channel_catchup(target, is_html=False))

    def test_forms_match_the_channel(self):
        for t in ("@retra", "https://t.me/retra/", "5", "-1001234567890", "1234567890"):
            with self.subTest(t=t):
                self.assertNotIn("not found", self._run(t))

    def test_unknown_and_invalid(self):
        self.assertIn("not found", self._run("@other_chan"))
        self.assertIn("Could not read", self._run("t.me/"))


class _Photo:
    """Stands in for a Bot API File: writes the avatar where it is told to."""
    def __init__(self, sink):
        self.sink = sink

    async def download_to_drive(self, custom_path=None):
        self.sink.append(custom_path)
        with open(custom_path, "wb") as f:
            f.write(b"jpg")


class TestAvatarTempDir(unittest.TestCase):
    """2.40.0 made the root file system read-only: the avatar must go to the temp dir, not the cwd."""

    def setUp(self):
        import tempfile
        self.tmp = tempfile.mkdtemp(prefix="avatar_test_")
        self.cwd = os.getcwd()
        self.ro = tempfile.mkdtemp(prefix="avatar_ro_")
        os.chmod(self.ro, 0o555)                 # a read-only working directory
        os.chdir(self.ro)
        self._tmpdir = patch("tempfile.tempdir", self.tmp)
        self._tmpdir.start()

    def tearDown(self):
        import shutil
        self._tmpdir.stop()
        os.chdir(self.cwd)
        os.chmod(self.ro, 0o755)
        shutil.rmtree(self.ro, ignore_errors=True)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _chat(self, sink):
        photo = MagicMock()
        photo.get_big_file = AsyncMock(return_value=_Photo(sink))
        return MagicMock(type="channel", title="Chan", id=-1001137657151, username="chan", photo=photo)

    def test_channeladd_avatar_goes_to_temp_dir_and_is_removed(self):
        if os.access(self.ro, os.W_OK):
            self.skipTest("cannot make a read-only directory (running as root)")
        written = []
        rpc = MagicMock()
        rpc.set_chat_profile_image.side_effect = lambda acc, chat, path: self.assertTrue(os.path.exists(path))
        rpc.create_broadcast.return_value = 7
        rpc.get_chat_securejoin_qr_code.return_value = "OPEN:x"
        dcb = MagicMock(rpc=rpc)
        tg_bot = MagicMock()
        tg_bot.get_chat = AsyncMock(return_value=self._chat(written))
        with patch.multiple(bot, dc_bot_instance=dcb, dc_accid=1, userbot_client=None, tg_app=MagicMock(bot=tg_bot)), \
                patch("tg_events.database.get_dc_channel_chat_id", return_value=None), \
                patch("tg_events.database.add_channel", create=True), \
                patch("tg_events.invalidate_channels_cache"):
            try:
                run(tg_events._add_channel_bridge("t.me/chanel/"))
            except Exception:
                pass                              # whatever follows the avatar step is not under test
        self.assertEqual(len(written), 1)
        self.assertEqual(os.path.dirname(written[0]), self.tmp)
        rpc.set_chat_profile_image.assert_called_once()
        self.assertFalse(os.path.exists(written[0]), "avatar temp file must be removed")
        self.assertEqual(os.listdir(self.ro), [], "nothing may be written to the working directory")

    def test_channeladd_avatar_removed_on_error(self):
        written = []
        rpc = MagicMock()
        rpc.set_chat_profile_image.side_effect = RuntimeError("boom")
        rpc.create_broadcast.return_value = 7
        dcb = MagicMock(rpc=rpc)
        tg_bot = MagicMock()
        tg_bot.get_chat = AsyncMock(return_value=self._chat(written))
        with patch.multiple(bot, dc_bot_instance=dcb, dc_accid=1, userbot_client=None, tg_app=MagicMock(bot=tg_bot)), \
                patch("tg_events.database.get_dc_channel_chat_id", return_value=None):
            try:
                run(tg_events._add_channel_bridge("@chanel"))
            except Exception:
                pass
        self.assertEqual(len(written), 1)
        self.assertFalse(os.path.exists(written[0]))
        self.assertEqual(os.listdir(self.tmp), [])

    def test_channelssync_avatar_goes_to_temp_dir_and_is_removed(self):
        import dc_helpers
        written = []
        rpc = MagicMock()
        rpc.get_full_chat_by_id.return_value = {"name": "Chan", "profile_image": None}
        rpc.send_edit_request = MagicMock()
        dcb = MagicMock(rpc=rpc)
        tg_bot = MagicMock()
        tg_bot.get_chat = AsyncMock(return_value=self._chat(written))
        tg_bot.get_chat_member_count = AsyncMock(return_value=5)
        ch = {"id": 3, "dc_chat_id": 7, "tg_channel_id": -1001137657151, "tg_channel_username": "chan"}
        with patch.multiple(bot, userbot_client=None, tg_app=MagicMock(bot=tg_bot)), \
                patch("dc_helpers.database.get_all_channels", return_value=[ch]), \
                patch("dc_helpers.database.update_channel_info"), \
                patch("dc_helpers._wait_for_global_dc_rate_limit", new=AsyncMock()), \
                patch("dc_helpers._dc_send_msg_with_stats", return_value=11):
            run(dc_helpers.async_update_channels_dc(dcb, 1, 5))
        self.assertEqual(len(written), 1)
        self.assertEqual(os.path.dirname(written[0]), self.tmp)
        rpc.set_chat_profile_image.assert_called_once()
        self.assertFalse(os.path.exists(written[0]))
        self.assertEqual(os.listdir(self.ro), [])

    def test_userbot_avatar_gets_a_temp_file_not_the_cwd(self):
        # Telethon saves into the working directory when no file= is given.
        ub = MagicMock()
        ub.is_connected.return_value = True
        entity = MagicMock(bot=False, left=False, title="Chan", username="chan", id=1137657151)
        ub.get_entity = AsyncMock(return_value=entity)
        seen = {}

        async def dl(target, file=None):
            seen["file"] = file
            return file
        ub.download_profile_photo = dl
        rpc = MagicMock()
        rpc.create_broadcast.return_value = 7
        tg_bot = MagicMock()
        tg_bot.get_chat = AsyncMock(side_effect=Exception("no"))
        with patch.multiple(bot, dc_bot_instance=MagicMock(rpc=rpc), dc_accid=1, userbot_client=ub, tg_app=MagicMock(bot=tg_bot)), \
                patch("tg_events.database.get_dc_channel_chat_id", return_value=None):
            try:
                run(tg_events._add_channel_bridge("@chanel"))
            except Exception:
                pass
        self.assertTrue(seen.get("file"), "download_profile_photo must be given a file path")
        self.assertEqual(os.path.dirname(seen["file"]), self.tmp)
        self.assertFalse(os.path.exists(seen["file"]))


if __name__ == "__main__":
    unittest.main()
