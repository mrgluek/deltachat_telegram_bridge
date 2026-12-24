"""What the bridge syncs, to where, and how often (2.44.2)."""
import asyncio
import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

for dependency in ("deltachat2", "deltabot_cli"):
    try:
        __import__(dependency)
    except ImportError:
        sys.modules[dependency] = MagicMock()

from telegram.error import BadRequest, Forbidden, TimedOut
from telethon.tl import types as tl

import bot
import caching
import database
import dc_commands
import dc_events
import dc_helpers
import formatting
import relay
import security
import tg_albums
import tg_events
import userbot


def forget_state():
    """Module-level counters and caches that other tests (and these) fill."""
    for name in ("_rate_limits", "_sender_rate_limits", "_rate_notices", "_sync_last", "_sync_times", "_sync_held",
                 "_deletion_sync_times", "_processed_tg_msgs", "_edit_timestamps"):
        getattr(security, name, {}).clear()
    for name in ("_tg_channel_dc_id_cache", "_seen_channel_usernames", "_last_msg_id_cache"):
        getattr(caching, name, {}).clear()
    for name in ("_own_messages", "_not_pre_messages", "_seen_pre_messages"):
        getattr(dc_events, name).clear()
    userbot._bridged_chats_expires = 0.0


class DbTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        old = database.DB_PATH
        database.DB_PATH = os.path.join(temp.name, "test.db")
        database.init_db()
        self.addCleanup(setattr, database, "DB_PATH", old)
        forget_state()
        self.addCleanup(forget_state)

    def patched(self, target, name, *args, **kwargs):
        patcher = patch.object(target, name, *args, **kwargs)
        mock = patcher.start()
        self.addCleanup(patcher.stop)
        return mock

    def run_scheduled_now(self):
        """asyncio.run_coroutine_threadsafe runs the coroutine at once."""
        self.patched(asyncio, "run_coroutine_threadsafe", lambda coro, loop: asyncio.run(coro))

    def mapping(self, dc_msg_id):
        return database.get_tg_mappings_by_dc_msg_id(dc_msg_id)


class TestDeletionSync(DbTest):
    def setUp(self):
        super().setUp()
        self.patched(bot, "tg_app", MagicMock())
        self.patched(bot, "main_loop", MagicMock())
        self.patched(bot, "userbot_client", None)
        self.delete = self.patched(dc_events, "_delete_tg_message", new_callable=AsyncMock)
        self.run_scheduled_now()
        database.add_bridge(10, -1001)

    def deleted(self, msg_id):
        dc_events.handle_dc_msg_deleted(MagicMock(), 1, NS(msg_id=msg_id))

    def test_a_message_written_in_telegram_stays_there(self):
        database.save_message_map(100, 10, 200, -1001)
        self.deleted(100)
        self.delete.assert_not_called()
        self.assertEqual(self.mapping(100), [])

    def test_a_message_written_in_delta_chat_is_deleted_in_telegram(self):
        database.save_message_map(101, 10, 201, -1001, from_dc=True)
        self.deleted(101)
        self.delete.assert_called_once()
        self.assertEqual(self.delete.call_args.args[:2], (-1001, 201))

    def test_saving_an_edit_keeps_the_side(self):
        database.save_message_map(102, 10, 202, -1001, from_dc=True)
        database.save_message_map(102, 10, 202, -1001, content_hash="new")
        self.deleted(102)
        self.delete.assert_called_once()

    def test_an_album_of_telegram_messages_costs_one_delete_of_its_rows(self):
        for tg_msg_id in range(1000, 1500):
            database.save_message_map(103, 10, tg_msg_id, -1001)
        drop = self.patched(database, "delete_message_map_entry_by_dc", wraps=database.delete_message_map_entry_by_dc)
        chats = self.patched(database, "get_tg_chats", wraps=database.get_tg_chats)
        self.deleted(103)
        self.assertEqual(drop.call_count, 1)
        self.assertEqual(chats.call_count, 0)
        self.delete.assert_not_called()

    def test_the_relay_to_telegram_marks_its_copies(self):
        tg = MagicMock()
        tg.bot.send_message = AsyncMock(return_value=NS(message_id=301))
        with patch.object(bot, "tg_app", tg):
            asyncio.run(relay.async_relay_to_tg(-1001, 10, 104, None, "<b>A</b>: hi", None, False, False, False))
        self.assertEqual(self.mapping(104)[0][4], 1)


def channel_post(chat_id, username, message_id, text="hello"):
    chat = NS(id=chat_id, username=username, title="Chan", type="channel")
    post = NS(chat=chat, message_id=message_id, media_group_id=None, text=text, caption=None, entities=[],
              caption_entities=[], date=datetime.now(timezone.utc), location=None, author_signature=None, poll=None,
              reply_to_message=None, photo=None, video=None, document=None, audio=None, voice=None, sticker=None,
              animation=None, video_note=None, venue=None, contact=None, dice=None, story=None, paid_media=None,
              game=None, giveaway=None, invoice=None, rich_message=None, forward_origin=None, new_chat_title=None,
              new_chat_photo=None, pinned_message=None)
    return NS(channel_post=post, edited_channel_post=post)


def tl_channel(channel_id, username=None, usernames=None):
    return tl.Channel(id=channel_id, title="Chan", photo=tl.ChatPhotoEmpty(), date=None, username=username,
                      usernames=usernames)


class TestChannelsAreMatchedByID(DbTest):
    ID, OTHER = -1001111, -1002222

    def setUp(self):
        super().setUp()
        self.rpc = MagicMock()
        self.rpc.send_msg.return_value = 900
        self.patched(bot, "dc_bot_instance", MagicMock(rpc=self.rpc))
        self.patched(bot, "dc_accid", 1)
        self.patched(tg_events, "_wait_for_global_dc_rate_limit", new_callable=AsyncMock)
        database.add_channel_by_id(self.ID, 50, username="news")

    def row(self):
        return database.get_channel_by_dc_chat_id(50)

    def assert_nothing_sent(self):
        self.assertEqual(self.rpc.send_msg.call_count + self.rpc.send_edit_request.call_count, 0)
        self.assertEqual(self.row()["tg_channel_id"], self.ID)

    def test_post_of_another_channel_with_the_same_name(self):
        asyncio.run(tg_events.handle_tg_channel_post(channel_post(self.OTHER, "news", 5), MagicMock()))
        self.assert_nothing_sent()

    def test_edit_in_another_channel_with_the_same_name(self):
        asyncio.run(tg_events.handle_tg_edited_channel_post(channel_post(self.OTHER, "news", 5), MagicMock()))
        self.assert_nothing_sent()

    def test_userbot_post_of_another_channel_with_the_same_name(self):
        msg = NS(chat_id=self.OTHER, id=5, chat=NS(username="news"), out=False, sender_id=None, from_id=None,
                 text="hi", message="hi", media=None, grouped_id=None, date=None)
        with patch.object(bot, "userbot_client", MagicMock()):
            asyncio.run(userbot._process_userbot_event_internal(NS(message=msg)))
        self.assert_nothing_sent()
        self.assertFalse(userbot._is_bridged_userbot_chat(self.OTHER, NS(message=msg)))

    def test_a_row_without_an_id_is_still_found_by_name(self):
        database.add_channel("later", 51)
        asyncio.run(tg_events.handle_tg_channel_post(channel_post(-1003333, "later", 1), MagicMock()))
        self.assertEqual(database.get_channel_by_dc_chat_id(51)["tg_channel_id"], -1003333)

    def test_userbot_lookup_by_name_must_give_the_same_channel(self):
        client = MagicMock()

        async def get_entity(target):
            if target == self.ID:
                raise ValueError("unknown")
            return tl_channel(2222, "news")

        client.get_entity = get_entity
        with patch.object(bot, "userbot_client", client), patch.object(userbot.asyncio, "sleep", new_callable=AsyncMock):
            self.assertIsNone(asyncio.run(userbot._resolve_userbot_entity(self.ID, "news", None)))
            self.assertIsNotNone(asyncio.run(userbot._resolve_userbot_entity(-1002222, "news", None)))

    def test_dialog_list_is_searched_by_name_only_without_an_id(self):
        index = userbot.DialogIndex()
        index.by_id[self.OTHER] = ("other", 9)
        index.by_username["news"] = self.OTHER
        index.by_id[1111] = ("a user with the same digits", 3)
        self.assertIsNone(index.lookup(self.row()))
        self.assertEqual(index.lookup({"tg_channel_id": None, "tg_channel_username": "news"}), ("other", 9))

    def stats(self, entity):
        client = AsyncMock(return_value=NS(full_chat=NS(participants_count=3)))
        client.is_connected = MagicMock(return_value=True)
        with patch.object(bot, "userbot_client", client):
            asyncio.run(bot.update_tg_channel_stats(self.row()["id"], entity))

    def test_a_removed_name_is_forgotten(self):
        self.stats(tl_channel(1111))
        self.assertIsNone(self.row()["tg_channel_username"])

    def test_a_name_that_is_still_active_is_kept(self):
        names = [tl.Username(username="first", active=True), tl.Username(username="news", active=True)]
        self.stats(tl_channel(1111, usernames=names))
        self.assertEqual(self.row()["tg_channel_username"], "news")

    def test_posts_follow_a_rename_with_one_database_call_per_name(self):
        sync = self.patched(database, "sync_channel_username", wraps=database.sync_channel_username)

        async def scenario():
            for message_id in range(1, 201):
                security._rate_limits.clear()
                await tg_events.handle_tg_channel_post(channel_post(self.ID, "Renamed", message_id), MagicMock())

        asyncio.run(scenario())
        self.assertEqual(self.row()["tg_channel_username"], "renamed")
        self.assertEqual(sync.call_count, 1)

    def test_a_name_moves_with_its_channel(self):
        database.add_channel_by_id(self.OTHER, 52, username="second")
        self.assertTrue(database.sync_channel_username(self.OTHER, "news"))
        self.assertIsNone(self.row()["tg_channel_username"])
        self.assertEqual(database.get_channel_by_dc_chat_id(52)["tg_channel_username"], "news")

    def test_the_daily_refresh_asks_telegram_by_id(self):
        tg = MagicMock()
        tg.bot.get_chat = AsyncMock(return_value=NS(title="Chan", photo=None, username=None))
        tg.bot.get_chat_member_count = AsyncMock(return_value=1)
        with patch.object(bot, "tg_app", tg), patch.object(bot, "userbot_client", None), \
                patch.object(dc_helpers, "_wait_for_global_dc_rate_limit", new_callable=AsyncMock), \
                patch.object(dc_helpers, "_dc_send_msg_with_stats", return_value=1):
            asyncio.run(dc_helpers.async_update_channels_dc(MagicMock(), 1, 5))
        tg.bot.get_chat.assert_awaited_once_with(self.ID)
        self.assertIsNone(self.row()["tg_channel_username"])


class TestUserAndChannelIDs(DbTest):
    def test_a_user_is_not_a_channel_with_the_same_digits(self):
        database.add_channel_by_id(-100777, 60)
        database.add_channel_by_id(888, 61, username="somebot")
        self.assertEqual(caching._get_cached_dc_channel_chat_id(-100777), 60)
        self.assertIsNone(caching._get_cached_dc_channel_chat_id(777))
        self.assertEqual(caching._get_cached_dc_channel_chat_id(888), 61)
        self.assertFalse(userbot._is_bridged_userbot_chat(777, NS(message=NS(chat=NS(username=None)))))
        self.assertTrue(userbot._is_bridged_userbot_chat(888, NS(message=NS(chat=NS(username=None)))))


class TestBridgeFromDeltaChat(DbTest):
    def setUp(self):
        super().setUp()
        database.set_config("admin_tg_id", "555")
        self.replies = []
        self.done = threading.Event()
        self.patched(bot, "_is_dc_admin", return_value=False)
        self.patched(bot, "_dc_subadmin_fp", return_value="A" * 40)
        self.patched(dc_commands, "_dc_reply_with_stats", self.reply)
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        self.addCleanup(loop.close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(loop.call_soon_threadsafe, loop.stop)
        self.patched(bot, "main_loop", loop)
        self.tg = self.patched(bot, "tg_app", MagicMock())

    def reply(self, bot_, accid, chat_id, msg_data, cleanup=None):
        self.replies.append(msg_data.text)
        self.done.set()

    def bridge(self, tg_chat_id, chat_type=None, error=None):
        self.tg.bot.get_chat = AsyncMock(return_value=NS(type=chat_type), side_effect=error)
        self.done.clear()
        rpc_bot = MagicMock()
        rpc_bot.rpc.get_basic_chat_info.return_value = {"chat_type": "Group"}
        event = NS(msg=NS(chat_id=20, from_id=7), payload=str(tg_chat_id))
        dc_commands.bridge_command(rpc_bot, 1, event)
        self.assertTrue(self.done.wait(5))
        return database.get_tg_chats(20)

    def test_a_bridged_channel_is_refused(self):
        database.add_channel_by_id(-1001111, 50)
        self.assertEqual(self.bridge(-1001111, "supergroup"), [])
        self.assertIn("groups only", self.replies[-1])

    def test_a_channel_or_a_private_chat_is_refused(self):
        self.assertEqual(self.bridge(-1002222, "channel"), [])
        self.assertEqual(self.bridge(3333, "private"), [])

    def test_no_answer_from_telegram_bridges_nothing(self):
        self.assertEqual(self.bridge(-1002222, error=TimedOut()), [])

    def test_a_group_is_bridged(self):
        self.assertEqual(self.bridge(-1004444, "supergroup"), [-1004444])

    def test_a_chat_the_bot_does_not_see_is_not_bridged(self):
        self.assertEqual(self.bridge(-1005555, error=BadRequest("Chat not found")), [])
        self.assertEqual(self.bridge(-1005555, error=Forbidden("bot was kicked")), [])
        self.assertIn("Add the bot", self.replies[-1])

    def test_a_positive_id_is_refused_without_asking_telegram(self):
        self.assertEqual(self.bridge(4444, "supergroup"), [])
        self.tg.bot.get_chat.assert_not_called()

    def test_the_owner_is_not_checked(self):
        database.add_channel_by_id(-1001111, 50)
        with patch.object(bot, "_is_dc_admin", return_value=True):
            self.assertEqual(self.bridge(-1001111, "channel"), [-1001111])
        self.tg.bot.get_chat.assert_not_called()


class TestRateShare(DbTest):
    def test_one_sender_leaves_room_for_others(self):
        sent = sum(not security._is_rate_limited(1, "loud") for _ in range(200))
        self.assertEqual(sent, security.SENDER_RATE_MAX)
        self.assertFalse(security._is_rate_limited(1, "quiet"))

    def test_the_chat_limit_still_holds(self):
        sent = sum(not security._is_rate_limited(1, sender) for sender in range(200))
        self.assertEqual(sent, security.RATE_LIMIT_MAX)

    def test_one_reaction_on_delta_chat_however_long_the_flood(self):
        database.add_bridge(10, -1001)
        self.patched(bot, "tg_app", MagicMock())
        react = self.patched(dc_events, "_react")
        relayed = self.patched(dc_events, "relay_dc_message_to_tg")
        rpc_bot = MagicMock()
        rpc_bot.has_command.return_value = False
        rpc_bot.rpc.get_basic_chat_info.return_value = {"chat_type": "Group"}
        rpc_bot.rpc.get_contact.return_value = NS(is_bot=False)
        self.patched(dc_events, "filtered_sender_fp", return_value=None)
        for msg_id in range(100):
            msg = NS(id=msg_id, chat_id=10, from_id=12, text="hi", file=None, is_info=False, is_bot=False,
                     download_state="Done")
            dc_events._handle_dc_message(rpc_bot, 1, NS(msg=msg, command="", payload=""))
        self.assertEqual(relayed.call_count, security.SENDER_RATE_MAX)
        self.assertEqual([c.args[3] for c in react.call_args_list], ["⛔"])

    def telegram_message(self, message_id, reply):
        message = NS(message_id=message_id, from_user=NS(id=12, is_bot=False), media_group_id=None, reply_text=reply,
                     text="hi", caption=None, photo=None, video=None, document=None, entities=[],
                     caption_entities=[], poll=None)
        return NS(message=message, effective_chat=NS(id=-1001, type="supergroup"))

    def test_one_notice_in_telegram_however_long_the_flood(self):
        database.add_bridge(10, -1001)
        self.patched(bot, "dc_bot_instance", MagicMock())
        self.patched(bot, "dc_accid", 1)
        self.patched(tg_events, "group_watch")
        self.patched(tg_events, "_group_sender_name", side_effect=RuntimeError("relayed"))
        reply = AsyncMock()

        async def scenario():
            relayed = 0
            for message_id in range(100):
                try:
                    await tg_events.handle_tg_message(self.telegram_message(message_id, reply), MagicMock())
                except RuntimeError:
                    relayed += 1
            return relayed

        self.assertEqual(asyncio.run(scenario()), security.SENDER_RATE_MAX)
        self.assertEqual(reply.await_count, 1)

    def test_the_handler_does_not_wait_for_the_notice(self):
        async def scenario():
            slow = asyncio.Event()
            message = NS(reply_text=lambda text: slow.wait())
            security.notify_rate_limited(message, 1, 2)
            self.assertEqual(len(security._notice_tasks), 1)
            slow.set()
            await asyncio.gather(*security._notice_tasks)

        asyncio.run(scenario())

    def test_counting_from_two_threads(self):
        errors = []

        def count(chat_id):
            try:
                for sender in range(6000):
                    security._is_rate_limited(chat_id + sender % 3000, sender)
            except Exception as e:
                errors.append(e)

        threads = [threading.Thread(target=count, args=(base,)) for base in (0, 10000)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

    def test_room_for_several_calls(self):
        for msg_id in range(security.SYNC_CHAT_MAX - 1):
            self.assertEqual(security.sync_delay("edit", 1, msg_id), 0)
        self.assertEqual(security.sync_room_in(1), 0)
        self.assertGreater(security.sync_room_in(1, 3), 0)


class TestBotsend(DbTest):
    def test_a_channel_number_is_addressed_by_its_id(self):
        row_id = database.add_channel_by_id(555001, 60, username="somebot")
        client = MagicMock()
        client.get_entity = AsyncMock()
        client.send_message = AsyncMock()
        entity = NS(first_name="Some", last_name=None)
        with patch.object(bot, "userbot_client", client), \
                patch.object(bot, "_resolve_userbot_entity", AsyncMock(return_value=entity)) as resolve:
            asyncio.run(tg_events._send_bot_message(str(row_id), "/start"))
        resolve.assert_awaited_once_with(555001, "somebot", None)
        client.get_entity.assert_not_called()
        client.send_message.assert_awaited_once_with(entity, "/start")


class TestEditAndReactionPace(DbTest):
    def setUp(self):
        super().setUp()
        database.add_bridge(10, -1001)
        self.tg = self.patched(bot, "tg_app", MagicMock())
        self.tg.bot.set_message_reaction = AsyncMock()
        self.patched(bot, "main_loop", MagicMock())
        self.patched(bot, "bot_contact_id", 1, create=True)
        self.edit = self.patched(bot, "async_edit_in_tg", new_callable=AsyncMock)
        self.timers = self.patched(dc_events._timeouts, "schedule")
        self.run_scheduled_now()
        self.message = NS(id=100, chat_id=10, from_id=12, text="one", is_edited=True, override_sender_name=None,
                          quote=None, file=None, view_type="Text", viewtype="Text", download_state="Done")
        self.bot = MagicMock()
        self.bot.rpc.get_message.return_value = self.message
        self.bot.rpc.get_contact.return_value = NS(display_name="Ann", address="ann@example.org")
        self.bot.rpc.get_message_reactions.return_value = NS(reactions=[NS(emoji="👍")])
        database.save_message_map(100, 10, 200, -1001, from_dc=True)

    def edit_to(self, text):
        self.message.text = text
        dc_events.handle_dc_message_changed(self.bot, 1, NS(msg_id=100, chat_id=10))

    def run_timer(self):
        (_delay, func, *args), _ = self.timers.call_args
        security._sync_last.clear()   # its turn has come
        func(*args)

    def test_repeated_edits_become_one_call_now_and_one_later(self):
        for i in range(100):
            self.edit_to(f"text {i}")
        self.assertEqual(self.edit.call_count, 1)
        self.assertEqual(self.timers.call_count, 1)
        self.assertLessEqual(self.bot.rpc.get_message.call_count, 3)
        self.run_timer()
        self.assertEqual(self.edit.call_count, 2)
        self.assertIn("text 99", self.edit.call_args.args[2])

    def test_many_edited_messages_share_the_chat_allowance(self):
        for msg_id in range(1000, 1100):
            database.save_message_map(msg_id, 10, msg_id, -1001, from_dc=True)
            dc_events.handle_dc_message_changed(self.bot, 1, NS(msg_id=msg_id, chat_id=10))
        self.assertEqual(self.edit.call_count, security.SYNC_CHAT_MAX)
        self.assertEqual(self.timers.call_count, 100 - security.SYNC_CHAT_MAX)
        # While the chat has no room, a held message costs neither a request to the core nor a query
        self.bot.rpc.get_message.reset_mock()
        lookups = self.patched(database, "get_tg_mappings_with_hash_by_dc_msg_id")
        for call in list(self.timers.call_args_list):
            (_delay, func, *args), _ = call
            func(*args)
        self.bot.rpc.get_message.assert_not_called()
        lookups.assert_not_called()

    def test_repeated_reactions_become_one_call_now_and_one_later(self):
        for _ in range(100):
            dc_events.handle_dc_reaction(self.bot, 1, NS(msg_id=100, contact_id=12))
        self.assertEqual(self.tg.bot.set_message_reaction.call_count, 1)
        self.assertEqual(self.timers.call_count, 1)
        self.assertEqual(self.bot.rpc.get_message_reactions.call_count, 2)
        self.run_timer()
        self.assertEqual(self.tg.bot.set_message_reaction.call_count, 2)

    def test_channel_reactions_are_all_counted(self):
        database.add_channel_by_id(-1002, 30)
        database.save_message_map(300, 30, 400, -1002)
        count = self.patched(database, "increment_channel_reaction_count")
        self.bot.rpc.get_message.return_value = NS(chat_id=30)
        for _ in range(50):
            dc_events.handle_dc_reaction(self.bot, 1, NS(msg_id=300, contact_id=12))
        self.assertEqual(count.call_count, 50)
        self.timers.assert_not_called()


class TestSenderName(unittest.TestCase):
    def test_one_line_of_bounded_length(self):
        label = formatting.dc_sender_label("Ann\n\nBob\u202e:\x00 " + "x" * 200)
        self.assertEqual(label.split()[:2], ["Ann", "Bob:"])
        self.assertLessEqual(len(label), formatting.DC_SENDER_NAME_MAX)
        self.assertNotIn("\n", label)
        self.assertEqual(formatting.dc_sender_label("  \n "), "Unknown")

    def test_a_name_set_on_the_message_is_marked(self):
        self.assertEqual(formatting.dc_sender_label("Ann", overridden=True), "~Ann")
        self.assertEqual(formatting.dc_sender_label("~Ann"), "Ann")

    def test_the_relay_uses_the_label(self):
        rpc_bot = MagicMock()
        rpc_bot.rpc.get_contact.return_value = NS(display_name="Real", address="r@example.org")
        msg = NS(id=1, chat_id=10, from_id=12, text="hi", override_sender_name="Ann\nAdmin", file=None,
                 viewtype="Text", quote=None)
        with patch.object(bot, "main_loop", MagicMock()), \
                patch.object(dc_events, "async_relay_to_tg", MagicMock()) as send, \
                patch.object(asyncio, "run_coroutine_threadsafe"):
            dc_events.relay_dc_message_to_tg(rpc_bot, 1, msg, [-1001])
        self.assertEqual(send.call_args.args[4], "<b>~Ann Admin</b>: hi")


class TestLoginCodeNeedsABoundKey(DbTest):
    def forward(self):
        msg = NS(sender_id=777000, text="Login code: 1", out=False, chat_id=777000)
        with patch.object(bot, "userbot_client", MagicMock()), patch.object(bot, "tg_app", None), \
                patch.object(bot, "dc_bot_instance", MagicMock()), patch.object(bot, "dc_accid", 1), \
                patch.object(userbot.threading, "Thread") as thread:
            asyncio.run(userbot._process_userbot_event_internal(NS(message=msg)))
        return thread.call_count

    def test_not_sent_to_an_address_alone(self):
        database.set_config("admin_dc_email", "owner@example.org")
        with patch.dict(os.environ, {"ADMIN_DC_FINGERPRINT": ""}):
            self.assertEqual(self.forward(), 0)

    def test_sent_once_the_key_is_bound(self):
        database.set_config("admin_dc_email", "owner@example.org")
        database.set_admin_fingerprint("AB" * 20)
        self.assertEqual(self.forward(), 1)


if __name__ == "__main__":
    unittest.main()
