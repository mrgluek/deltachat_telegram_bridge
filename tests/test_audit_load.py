"""Load gate for the 2.40.0 audit fixes: each test drives a timer or handler path at production
scale or larger (200+ channels, 10,000+ message_map rows, 1,000 requests) and asserts a bound on
Telegram requests, RPC calls or database queries, not only the output. The same harness was run
against v2.39.0 to confirm that the tests fail on the old code (numbers in CHANGELOG.md)."""
import asyncio
import collections
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot
import caching
import database
import dc_commands
import dc_events
import dc_helpers
import security
import userbot

N_CHANNELS = 250
N_MESSAGES = 12000


def reset(module, *names):
    """Empty a module-level cache if this version of the code has it (the tests also run against
    v2.39.0, which lacks the new ones, to show that they fail there)."""
    for name in names:
        obj = getattr(module, name, None)
        if hasattr(obj, "clear"):
            obj.clear()


class cpu:
    """CPU seconds (this process) spent inside the with block; printed in the load numbers."""

    def __enter__(self):
        self.t = time.process_time()
        return self

    def __exit__(self, *a):
        self.ms = (time.process_time() - self.t) * 1000


class TempDb(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.orig_db = database.DB_PATH
        database.close_db()
        database.DB_PATH = os.path.join(self.temp.name, "load.db")
        database.init_db()

    def tearDown(self):
        database.close_db()
        database.DB_PATH = self.orig_db
        self.temp.cleanup()

    def fill_channels(self, n=N_CHANNELS, with_username=True):
        ids = []
        for i in range(n):
            cid = database.add_channel_by_id(-1001000000000 - i, 5000 + i, f"https://i.delta.chat/#x{i}",
                                             username=f"chan{i}" if with_username else None)
            ids.append(cid)
        return ids

    def fill_message_map(self, n=N_MESSAGES, channels=N_CHANNELS):
        conn = database._connect()
        conn.executemany(
            "INSERT OR IGNORE INTO message_map (dc_msg_id, dc_chat_id, tg_msg_id, tg_chat_id, created_at) VALUES (?,?,?,?,0)",
            [(i, 5000 + i % channels, i, -1001000000000 - i % channels) for i in range(n)])
        conn.commit()
        conn.close()


# --------------------------------------------------------------------------------------------
# H3: reconcile pass
# --------------------------------------------------------------------------------------------

class Channel:
    """Stands in for telethon.tl.types.Channel (the dialog index goes by the class name)."""

    def __init__(self, id, username):
        self.id, self.username, self.left, self.bot, self.title = id, username, False, False, f"c{id}"


class FakeTelegram:
    """A userbot client that counts every MTProto request the bridge would send."""

    def __init__(self, channels, newest, joined=None, broken=()):
        self.requests = collections.Counter()
        self.channels = channels            # tg id -> username
        self.newest = newest                # tg id -> newest message id
        self.joined = set(channels) if joined is None else set(joined)
        self.broken = set(broken)

    def is_connected(self):
        return True

    def _entity(self, tg_id):
        return Channel(abs(tg_id) - 1000000000000, self.channels[tg_id])

    async def get_dialogs(self, limit=None):
        pages = -(-min(len(self.joined), limit or 10**9) // 100) or 1
        self.requests["GetDialogs"] += pages
        out = []
        for tg_id in sorted(self.joined):
            ent = self._entity(tg_id)
            out.append(SimpleNamespace(
                id=tg_id, entity=ent, dialog=SimpleNamespace(top_message=self.newest[tg_id]),
                message=SimpleNamespace(id=self.newest[tg_id])))
        return out

    async def get_entity(self, target):
        self.requests["GetChannels/Resolve"] += 1
        if isinstance(target, int) and target in self.channels and target not in self.broken:
            return self._entity(target)
        if isinstance(target, str) and target.lstrip("@") in self.channels.values() and not self.broken:
            tg_id = next(k for k, v in self.channels.items() if v == target.lstrip("@"))
            return self._entity(tg_id)
        raise ValueError("Cannot find any entity")

    async def get_messages(self, entity, limit=None, min_id=0, reverse=False, **kw):
        self.requests["GetHistory"] += 1
        tg_id = next(k for k, v in self.channels.items() if v == entity.username)
        top = self.newest[tg_id]
        if limit == 1 and not reverse:
            return [SimpleNamespace(id=top, date=None)]
        return [SimpleNamespace(id=i, date=None, chat_id=tg_id) for i in range(min_id + 1, top + 1)][:limit]

    async def __call__(self, request):
        self.requests["Other"] += 1
        return SimpleNamespace()


class _Stop(Exception):
    pass


def run_one_reconcile_pass(client):
    """Run reconcile_channels_loop for exactly one pass: sleeps are skipped, the loop's pause
    between passes (180 s) ends the run."""
    real_sleep = asyncio.sleep

    async def fake_sleep(seconds, *a, **kw):
        if seconds == 180:
            raise asyncio.CancelledError()
        await real_sleep(0)

    async def go():
        with patch.object(bot, "userbot_client", client), \
                patch.object(userbot.asyncio, "sleep", fake_sleep), \
                patch.object(userbot, "_check_live_updates_stall", AsyncMock()), \
                patch.object(bot, "_queue_userbot_event", AsyncMock()) as queue, \
                patch.object(bot, "update_tg_channel_stats", AsyncMock()) as stats:
            try:
                await userbot.reconcile_channels_loop()
            except asyncio.CancelledError:
                pass
            return queue, stats

    return asyncio.run(go())


class TestReconcilePassScale(TempDb):
    def setUp(self):
        super().setUp()
        reset(userbot, "_reconcile_backoff", "_stats_refreshed_at")
        caching._last_msg_id_cache.clear()
        self.ids = self.fill_channels()
        self.tg_ids = [-1001000000000 - i for i in range(N_CHANNELS)]
        self.names = {tg: f"chan{i}" for i, tg in enumerate(self.tg_ids)}
        for tg in self.tg_ids:
            caching._update_cached_last_msg_id(tg, 100)

    def test_pass_over_250_channels_with_5_new_posts_costs_few_requests(self):
        newest = {tg: 100 for tg in self.tg_ids}
        for tg in self.tg_ids[:5]:
            newest[tg] = 103
        client = FakeTelegram(self.names, newest)
        with cpu() as c:
            queue, _stats = run_one_reconcile_pass(client)
        total = sum(client.requests.values())
        print(f"\n[H3] 250 channels, 5 with new posts: {total} MTProto requests {dict(client.requests)}, {c.ms:.0f} ms CPU")
        # 3 dialog pages (250 dialogs) + 1 history fetch for each of the 5 channels with new posts
        # (+ a few rolling stats refreshes, which are mocked here). v2.39.0: 2 per channel = 500.
        self.assertLessEqual(total, 3 + 5 + 2)
        self.assertEqual(queue.await_count, 15)   # 5 channels x 3 missed posts

    def test_quiet_pass_costs_only_the_dialog_list(self):
        client = FakeTelegram(self.names, {tg: 100 for tg in self.tg_ids})
        with cpu() as c:
            run_one_reconcile_pass(client)
        total = sum(client.requests.values())
        print(f"\n[H3] 250 quiet channels: {total} MTProto requests, {c.ms:.0f} ms CPU")
        self.assertLessEqual(total, 3)

    def test_dead_channels_back_off_instead_of_being_resolved_every_pass(self):
        dead = set(self.tg_ids[:20])
        client = FakeTelegram(self.names, {tg: 100 for tg in self.tg_ids}, joined=set(self.tg_ids) - dead, broken=dead)
        run_one_reconcile_pass(client)
        first = client.requests["GetChannels/Resolve"]
        client.requests.clear()
        run_one_reconcile_pass(client)   # the next pass, a few minutes later
        second = client.requests["GetChannels/Resolve"]
        print(f"\n[H3] 20 dead channels: lookups in pass 1 = {first}, in pass 2 = {second}")
        self.assertGreater(first, 0)
        self.assertEqual(second, 0)

    def test_stats_refresh_is_spread_not_a_burst(self):
        index = userbot.DialogIndex()
        for tg in self.tg_ids:
            index.by_id[tg] = (SimpleNamespace(), 100)
        channels = database.get_all_channels()
        calls = []

        async def go():
            with patch.object(bot, "update_tg_channel_stats", AsyncMock(side_effect=lambda *a: calls.append(a))), \
                    patch.object(userbot.asyncio, "sleep", AsyncMock()):
                return await userbot._refresh_due_channel_stats(channels, index)

        done = asyncio.run(go())
        # 250 channels, 20 passes an hour: at most 13 per pass, and every channel is due again only after an hour
        self.assertEqual(done, len(calls))
        self.assertLessEqual(done, -(-N_CHANNELS // 20))
        again = asyncio.run(go())
        self.assertLessEqual(done + again, 2 * -(-N_CHANNELS // 20))


class TestDroppedPostsAreRecovered(TempDb):
    """S6: a full userbot queue drops posts; a newer live post must not hide the gap."""

    def test_600_events_against_the_cap_then_a_live_post_then_reconcile(self):
        tg_id = -1001000000000
        username = "chan0"
        reset(userbot, "_dropped_from", "_channel_queues", "_channel_workers", "_channel_pending", "_channel_queued_max", "_reconcile_backoff")
        caching._last_msg_id_cache.clear()
        database.add_channel_by_id(tg_id, 5000, "https://i.delta.chat/#x", username=username)
        caching._update_cached_last_msg_id(tg_id, 0)

        def event(i):
            return SimpleNamespace(message=SimpleNamespace(id=i), chat_id=tg_id)

        async def scenario():
            queued = []
            with patch.object(userbot, "_is_bridged_userbot_chat", return_value=True), \
                    patch.object(userbot, "_channel_queue_worker", AsyncMock()):
                results = [await userbot._queue_userbot_event(tg_id, "new", event(i)) for i in range(1, 601)]
                # the worker relays what was queued (1-500) and the queue drains
                q = userbot._channel_queues[tg_id]
                while not q.empty():
                    q.get_nowait()
                userbot._channel_pending.clear()
                userbot._channel_queued_max.clear()
                caching._update_cached_last_msg_id(tg_id, 500)
                # a live post arrives, is queued and relayed: the watermark passes the dropped ones
                self.assertTrue(await userbot._queue_userbot_event(tg_id, "new", event(601)))
                q.get_nowait()
                userbot._channel_pending.clear()
                caching._update_cached_last_msg_id(tg_id, 601)
            return results

        self.addCleanup(reset, userbot, "_dropped_from", "_channel_queues", "_channel_workers", "_channel_pending", "_channel_queued_max")
        results = asyncio.run(scenario())
        self.assertEqual(results.count(True), 500)      # the 100 dropped ones are not counted as queued
        newest = {tg_id: 601}
        client = FakeTelegram({tg_id: username}, newest)
        queue, _stats = run_one_reconcile_pass(client)
        ids = sorted(c.args[2].message.id for c in queue.await_args_list)
        print(f"\n[S6] 600 events, cap 500, then a live post: reconcile re-queued {len(ids)} posts, {ids[0]}..{ids[-1]}")
        for missing in range(501, 601):
            self.assertIn(missing, ids)
        run_one_reconcile_pass(client)                    # the gap was longer than one fetch (100): the next pass finishes it
        self.assertNotIn(tg_id, userbot._dropped_from)  # the gap is closed

    def test_a_post_dropped_while_the_recovery_fetch_runs_keeps_the_gap_open(self):
        tg_id = -1001000000000
        reset(userbot, "_dropped_from", "_drop_generation", "_channel_queues", "_channel_workers", "_channel_pending", "_channel_queued_max", "_reconcile_backoff")
        self.addCleanup(reset, userbot, "_dropped_from", "_drop_generation")
        caching._last_msg_id_cache.clear()
        database.add_channel_by_id(tg_id, 5000, "https://i.delta.chat/#x", username="chan0")
        caching._update_cached_last_msg_id(tg_id, 520)
        userbot._dropped_from[userbot._chan_key(tg_id)] = 500        # a gap from an earlier overflow (shorter than one fetch)
        client = FakeTelegram({tg_id: "chan0"}, {tg_id: 520})
        real = client.get_messages

        async def get_messages(entity, limit=None, min_id=0, reverse=False, **kw):
            if reverse:   # during the recovery fetch the queue overflows again with a higher id
                userbot._note_dropped_post(tg_id, SimpleNamespace(message=SimpleNamespace(id=700)))
            return await real(entity, limit=limit, min_id=min_id, reverse=reverse, **kw)

        client.get_messages = get_messages
        run_one_reconcile_pass(client)
        self.assertIn(userbot._chan_key(tg_id), userbot._dropped_from)   # the new drop is not forgotten

    def test_without_drops_reconcile_floor_is_unchanged(self):
        reset(userbot, "_dropped_from")
        self.assertIsNone(userbot._recovery_floor(-1001000000001))


# --------------------------------------------------------------------------------------------
# M5: outbox check
# --------------------------------------------------------------------------------------------

class TestOutboxCheck(unittest.TestCase):
    def setUp(self):
        security._core_outbox.clear()

    def test_check_with_hundreds_of_pending_messages_costs_a_few_rpcs(self):
        for i in range(300):
            security.track_dc_outgoing(10000 + i)
        dc = MagicMock()
        dc.rpc.get_message.side_effect = lambda accid, mid: SimpleNamespace(state=security._DC_STATE_OUT_PENDING)
        with patch.object(bot, "dc_bot_instance", dc):
            for _ in range(5):   # five 2-second checks while the core's queue stays full
                pending = security._core_outbox_pending_count()
        calls = dc.rpc.get_message.call_count
        print(f"\n[M5] 300 tracked messages, 5 checks: {calls} get_message RPCs ({calls // 5} per check)")
        self.assertGreaterEqual(pending, security.CORE_OUTBOX_MAX_PENDING)
        self.assertLessEqual(calls, 5 * 8)   # CORE_OUTBOX_MAX_PENDING per check

    def test_tracking_list_is_capped(self):
        for i in range(5000):
            security.track_dc_outgoing(i + 1)
        self.assertLessEqual(len(security._core_outbox), 200)

    def test_finished_messages_are_dropped_and_not_asked_again(self):
        for i in range(40):
            security.track_dc_outgoing(100 + i)
        states = {100 + i: (26 if i < 30 else security._DC_STATE_OUT_PENDING) for i in range(40)}
        dc = MagicMock()
        dc.rpc.get_message.side_effect = lambda accid, mid: SimpleNamespace(state=states[mid])
        with patch.object(bot, "dc_bot_instance", dc):
            self.assertEqual(security._core_outbox_pending_count(), 10)
            first = dc.rpc.get_message.call_count
            security._core_outbox_pending_count()
        self.assertLessEqual(dc.rpc.get_message.call_count - first, security.CORE_OUTBOX_MAX_PENDING)


# --------------------------------------------------------------------------------------------
# M6: channel posts are not starved by groups
# --------------------------------------------------------------------------------------------

class TestChannelShare(unittest.TestCase):
    def tearDown(self):
        reset_limiter()

    def setUp(self):
        security._dc_send_tokens = 0.0
        security._dc_send_tokens_ts = time.monotonic()
        security._dc_send_dispatcher = None
        security._group_streak = 0
        for q in security._dc_send_waiters.values():
            q.clear()
        security._core_outbox.clear()

    def test_a_channel_post_goes_out_among_a_stream_of_group_messages(self):
        order = []

        async def send(tag, prio):
            await security._wait_for_global_dc_rate_limit(prio)
            order.append(tag)

        async def scenario():
            with patch.object(security, "GLOBAL_DC_RATE_LIMIT", 6000), patch.object(security, "_notify_owner_about_backlog", lambda: None):
                tasks = [asyncio.create_task(send("channel", security.PRIORITY_CHANNEL))]
                await asyncio.sleep(0)
                tasks += [asyncio.create_task(send(f"g{i}", security.PRIORITY_GROUP)) for i in range(40)]
                await asyncio.gather(*tasks)

        asyncio.run(scenario())
        position = order.index("channel")
        print(f"\n[M6] 1 channel post queued first behind 40 group messages: sent as number {position + 1} of 41")
        self.assertLessEqual(position, 4)   # one channel post in every five sends at the latest


# --------------------------------------------------------------------------------------------
# H1: command replies and /channels
# --------------------------------------------------------------------------------------------

class TestCommandLimits(unittest.TestCase):
    def setUp(self):
        security._command_hits.clear()

    def test_sender_limit(self):
        got = [security.allow_command(("a", 7)) for _ in range(20)]
        self.assertEqual(got.count(True), security.COMMAND_RATE_MAX)
        self.assertTrue(security.allow_command(("a", 8)))   # another sender is not affected

    def test_window_expires(self):
        with patch.object(security.time, "monotonic", return_value=1000.0):
            for _ in range(security.COMMAND_RATE_MAX):
                security.allow_command(("a", 7))
            self.assertFalse(security.allow_command(("a", 7)))
        with patch.object(security.time, "monotonic", return_value=1000.0 + security.COMMAND_RATE_WINDOW + 1):
            self.assertTrue(security.allow_command(("a", 7)))

    def test_memory_is_bounded(self):
        for i in range(10000):
            security.allow_command(("a", i))
        self.assertLessEqual(len(security._command_hits), security._COMMAND_RATE_MAX_SENDERS + 1)

    def test_every_command_hook_is_gated(self):
        from deltachat2 import events
        registered = []

        class FakeCli:
            def on(self, event):
                def deco(func):
                    registered.append((event, func))
                    return func
                return deco

        cli = FakeCli()
        dc_commands._install_command_rate_limit(cli)
        calls = []

        @cli.on(events.NewMessage(command="/help"))
        def help_cmd(bot_, accid, ev):
            calls.append(ev.msg.from_id)
            return "answer"

        @cli.on(events.NewMessage(is_info=False))
        def plain(bot_, accid, ev):
            calls.append("plain")

        self.assertIs(help_cmd.__name__, "help_cmd")   # the decorated function is returned unchanged
        gated = registered[0][1]
        ev = SimpleNamespace(msg=SimpleNamespace(from_id=77), command="/help")
        looked_up = []
        dc_helpers._privilege_cache.clear()
        with patch.object(dc_commands, "is_privileged_sender", side_effect=lambda *a: looked_up.append(a) or False):
            for _ in range(100):
                gated(None, 1, ev)
        self.assertEqual(len(calls), security.COMMAND_RATE_MAX)   # 100 commands from one stranger: 6 answered
        # a command dropped by the limit costs no lookup (no RPC); only the one allowed command near the limit primes it
        self.assertLessEqual(len(looked_up), 2)   # only the allowed commands next to the limit look it up (real code caches it)
        before = len(calls)
        with patch.object(dc_commands, "cached_privilege", return_value=True):
            for _ in range(50):                                    # the owner or a sub-admin is never limited
                gated(None, 1, ev)
        self.assertEqual(len(calls), before + 50)
        registered[1][1](None, 1, ev)                              # non-command hooks are not gated
        self.assertEqual(calls[-1], "plain")


def reset_limiter():
    """The send limiter is global; a test that uses it must not leave state for the next one."""
    security._dc_send_dispatcher = None
    security._group_streak = 0
    security._dc_send_tokens = float(security.DC_SEND_BURST)
    security._dc_send_tokens_ts = time.monotonic()
    for q in security._dc_send_waiters.values():
        q.clear()
    security._core_outbox.clear()
    security._command_hits.clear() if hasattr(security, "_command_hits") else None
    if hasattr(security, "_reply_tokens"):
        security._reply_tokens = float(security.COMMAND_REPLY_PER_MINUTE)
        security._reply_tokens_ts = time.monotonic()
    if hasattr(dc_helpers, "_reply_pending"):
        dc_helpers._reply_pending = 0
    if hasattr(dc_helpers, "_privilege_cache"):
        dc_helpers._privilege_cache.clear()
    if hasattr(dc_helpers, "_chat_reply_queues"):
        dc_helpers._chat_reply_queues.clear()


class TestDispatcherSurvivesCancelledWaiter(unittest.TestCase):
    """S1: a group waiter cancelled while the dispatcher awaits the outbox check."""

    def setUp(self):
        reset_limiter()
        security._dc_send_tokens = float(security.DC_SEND_BURST)

    def tearDown(self):
        reset_limiter()

    def test_cancel_during_the_outbox_check_does_not_kill_the_dispatcher(self):
        async def scenario():
            security._group_streak = 4          # the channel is due: the outbox gets checked

            cancelled = []

            async def has_room():
                # the group waiter is cancelled while the dispatcher awaits, and the outbox is full
                if not cancelled:
                    for fut in list(security._dc_send_waiters[security.PRIORITY_GROUP]):
                        fut.cancel()
                        cancelled.append(fut)
                return False

            with patch.object(security, "_core_outbox_has_room", has_room), \
                    patch.object(security, "_notify_owner_about_backlog", lambda: None):
                g1 = asyncio.create_task(security._wait_for_global_dc_rate_limit(security.PRIORITY_GROUP))
                c = asyncio.create_task(security._wait_for_global_dc_rate_limit(security.PRIORITY_CHANNEL))
                await asyncio.sleep(0)
                dispatcher = security._dc_send_dispatcher
                await asyncio.sleep(0.05)
                g2 = asyncio.create_task(security._wait_for_global_dc_rate_limit(security.PRIORITY_GROUP))
                await asyncio.wait_for(g2, 3)
                crashed = dispatcher.done() and dispatcher.exception() is not None
                c.cancel()
                g1.cancel()
                await asyncio.sleep(0)
                return crashed, dispatcher

        crashed, dispatcher = asyncio.run(scenario())
        self.assertFalse(crashed, "the dispatcher died with an exception")


class TestReplyDoesNotBlockTheDcThread(unittest.TestCase):
    """S2: command replies are handed to the main loop; the single DC event thread never waits."""

    def setUp(self):
        reset_limiter()
        self.loop = asyncio.new_event_loop()
        self.t = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.t.start()

    def tearDown(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.t.join(2)
        reset_limiter()

    def gated_donate(self):
        from deltachat2 import events
        registered = []

        class FakeCli:
            def on(self, event):
                def deco(func):
                    registered.append(func)
                    return func
                return deco

        cli = FakeCli()
        dc_commands._install_command_rate_limit(cli)
        cli.on(events.NewMessage(command="/donate"))(dc_commands.dc_donate_command)
        return registered[0]

    def event(self, contact):
        return SimpleNamespace(msg=SimpleNamespace(chat_id=100 + contact, from_id=contact, text="/donate"), payload="", command="/donate")

    def test_40_contacts_on_the_one_handler_thread_cost_it_no_waiting(self):
        gated = self.gated_donate()
        rpc = MagicMock()
        sent = []
        rpc.send_msg.side_effect = lambda *a: sent.append(time.monotonic()) or 1
        b = MagicMock(rpc=rpc)
        with patch.object(bot, "main_loop", self.loop), patch.object(security, "_notify_owner_about_backlog", lambda: None), \
                patch.object(bot, "_is_dc_admin", return_value=False), patch.object(bot, "_dc_subadmin_fp", return_value=None):
            start = time.monotonic()
            for contact in range(40):          # what the real handler thread does: one command after the other
                gated(b, 1, self.event(contact))
            handler_thread_busy = time.monotonic() - start
            time.sleep(0.5)
        within = [x for x in sent if x - start < 1.0]
        print(f"\n[S2] 40 /donate from 40 contacts on one handler thread: thread busy {handler_thread_busy * 1000:.0f} ms "
              f"(v2.40.0 first cut: about 42 s), {len(within)} replies sent in the first second")
        self.assertLess(handler_thread_busy, 1.0)
        self.assertLessEqual(len(within), security.DC_SEND_BURST + 2)

    def test_many_accounts_share_one_global_reply_budget_but_the_owner_does_not(self):
        gated = self.gated_donate()
        scheduled = []

        async def record(bot_, accid, chat_id, data, privileged, cleanup=None):
            scheduled.append((chat_id, privileged))
            dc_helpers._reply_pending -= 1

        b = MagicMock(rpc=MagicMock())
        with patch.object(bot, "main_loop", self.loop), patch.object(dc_helpers, "_scheduled_reply", record), \
                patch.object(bot, "_is_dc_admin", side_effect=lambda b_, a, cid: cid == 7), patch.object(bot, "_dc_subadmin_fp", return_value=None):
            for contact in range(100, 160):                 # 60 strangers
                gated(b, 1, self.event(contact))
            time.sleep(0.2)
            strangers = len(scheduled)
            for _ in range(30):                             # the owner, far above the per-sender limit
                gated(b, 1, self.event(7))
            time.sleep(0.2)
        owner = len(scheduled) - strangers
        print(f"\n[S2] 60 strangers: {strangers} replies scheduled; owner 30 commands: {owner} scheduled")
        self.assertLessEqual(strangers, security.COMMAND_REPLY_PER_MINUTE)
        self.assertEqual(owner, 30)

    def test_a_dropped_command_costs_no_rpc(self):
        gated = self.gated_donate()
        rpc = MagicMock()
        b = MagicMock(rpc=rpc)
        dc_helpers._privilege_cache.clear()
        with patch.object(bot, "main_loop", self.loop), patch.object(dc_helpers, "_enqueue_reply", AsyncMock()):
            for _ in range(security.COMMAND_RATE_MAX):
                gated(b, 1, self.event(900))
            rpc.reset_mock()
            for _ in range(200):
                gated(b, 1, self.event(900))
        self.assertEqual(len(rpc.method_calls), 0)   # v2.40.0 first cut: 3-4 RPCs on the DC thread for each of the 200

    def test_the_owner_is_never_dropped_for_the_reply_budget_the_timeout_or_the_pending_cap(self):
        async def never(priority=0):
            await asyncio.sleep(60)

        b = MagicMock(rpc=MagicMock())
        with patch.object(bot, "main_loop", self.loop), patch.object(dc_helpers, "_wait_for_global_dc_rate_limit", never), \
                patch.object(dc_helpers, "DC_REPLY_SLOT_TIMEOUT", 0.1), patch.object(dc_helpers, "DC_REPLY_MAX_PENDING", 1), \
                patch.object(dc_helpers, "is_privileged_sender", return_value=True), patch.object(bot, "_dc_send_msg_with_stats") as send:
            with dc_helpers.reply_context(b, 1, 7):
                for _ in range(5):
                    dc_helpers._dc_reply_with_stats(b, 1, 9, "m")
            time.sleep(0.5)                  # far past the stranger timeout
            self.assertEqual(dc_helpers._reply_pending, 5)   # all five still waiting for their slot, none dropped
        security._reply_tokens = 0.0          # the global command-reply budget is empty
        with patch.object(bot, "main_loop", self.loop), patch.object(dc_helpers, "is_privileged_sender", return_value=False):
            with dc_helpers.reply_context(b, 1, 8):
                dc_helpers._dc_reply_with_stats(b, 1, 9, "m")      # a stranger with an empty budget: dropped
        self.assertEqual(dc_helpers._reply_pending, 5)
        send.assert_not_called()

    def test_replies_to_one_chat_keep_their_order(self):
        order = []

        def slow_send(bot_, accid, chat_id, data):
            time.sleep(0.05 - 0.004 * data)       # the first reply is the slowest to send
            order.append(data)
            return 1

        b = MagicMock(rpc=MagicMock())
        with patch.object(bot, "main_loop", self.loop), patch.object(bot, "_dc_send_msg_with_stats", slow_send), \
                patch.object(dc_helpers, "allow_command_reply", lambda: True), patch.object(security, "GLOBAL_DC_RATE_LIMIT", 6000):
            security._dc_send_tokens = 50.0
            with patch.object(security, "DC_SEND_BURST", 50):
                for i in range(10):
                    dc_helpers._dc_reply_with_stats(b, 1, 9, i)
                time.sleep(1.0)
        self.assertEqual(order, list(range(10)))

    def test_pending_replies_are_bounded(self):
        async def never(priority=0):
            await asyncio.sleep(60)

        b = MagicMock(rpc=MagicMock())
        with patch.object(bot, "main_loop", self.loop), patch.object(dc_helpers, "_wait_for_global_dc_rate_limit", never), \
                patch.object(dc_helpers, "DC_REPLY_MAX_PENDING", 3), patch.object(dc_helpers, "allow_command_reply", lambda: True):
            for i in range(10):
                dc_helpers._dc_reply_with_stats(b, 1, 9, "m")
            time.sleep(0.1)
            self.assertEqual(dc_helpers._reply_pending, 3)

    def test_a_reply_that_gets_no_slot_is_dropped_later_without_blocking(self):
        async def never(priority=0):
            await asyncio.sleep(60)

        b = MagicMock(rpc=MagicMock())
        with patch.object(bot, "main_loop", self.loop), patch.object(dc_helpers, "_wait_for_global_dc_rate_limit", never), \
                patch.object(dc_helpers, "DC_REPLY_SLOT_TIMEOUT", 0.2), patch.object(bot, "_dc_send_msg_with_stats") as send:
            start = time.monotonic()
            dc_helpers._dc_reply_with_stats(b, 1, 9, "m")
            self.assertLess(time.monotonic() - start, 0.1)
            time.sleep(0.6)
        send.assert_not_called()
        self.assertEqual(dc_helpers._reply_pending, 0)


class TestQueuedReplyKeepsItsFile(TempDb):
    """B-1: a reply that carries a temporary file is sent later; the file must exist then and be
    removed afterwards, whatever happens to the reply."""

    def setUp(self):
        super().setUp()
        reset_limiter()
        self.loop = asyncio.new_event_loop()
        self.t = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.t.start()
        fd, self.path = tempfile.mkstemp(suffix=".png", dir=self.temp.name)
        os.write(fd, b"png")
        os.close(fd)

    def tearDown(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.t.join(2)
        reset_limiter()
        super().tearDown()

    def wait_gone(self, timeout=3.0):
        end = time.time() + timeout
        while os.path.exists(self.path) and time.time() < end:
            time.sleep(0.02)
        return not os.path.exists(self.path)

    def test_the_file_exists_when_the_reply_is_sent_and_is_gone_afterwards(self):
        seen = []
        b = MagicMock(rpc=MagicMock())
        with patch.object(bot, "main_loop", self.loop), patch.object(bot, "_dc_send_msg_with_stats",
                                                                       lambda b_, a, c, d: seen.append(os.path.exists(d.file)) or 1):
            dc_helpers._dc_reply_with_stats(b, 1, 9, SimpleNamespace(file=self.path), cleanup=self.path)
            self.assertTrue(self.wait_gone())
        self.assertEqual(seen, [True])

    def test_the_file_is_removed_when_the_reply_is_dropped_times_out_or_fails(self):
        b = MagicMock(rpc=MagicMock())
        for case in ("budget", "timeout", "send_error", "pending_cap"):
            with self.subTest(case=case):
                with open(self.path, "wb") as f:
                    f.write(b"png")

                async def never(priority=0):
                    await asyncio.sleep(60)

                patches = [patch.object(bot, "main_loop", self.loop)]
                if case == "budget":
                    patches.append(patch.object(dc_helpers, "allow_command_reply", lambda: False))
                if case == "timeout":
                    patches += [patch.object(dc_helpers, "_wait_for_global_dc_rate_limit", never), patch.object(dc_helpers, "DC_REPLY_SLOT_TIMEOUT", 0.1)]
                if case == "send_error":
                    patches.append(patch.object(bot, "_dc_send_msg_with_stats", side_effect=RuntimeError("boom")))
                if case == "pending_cap":
                    patches.append(patch.object(dc_helpers, "DC_REPLY_MAX_PENDING", 0))
                for p in patches:
                    p.start()
                try:
                    dc_helpers._dc_reply_with_stats(b, 1, 9, SimpleNamespace(file=self.path), cleanup=self.path)
                    self.assertTrue(self.wait_gone(), f"{case}: the temporary file was left behind")
                finally:
                    for p in patches:
                        p.stop()
                    security._reply_tokens = float(security.COMMAND_REPLY_PER_MINUTE)

    def test_channel_qr_command_delivers_the_qr_file_through_the_real_handler(self):
        database.add_channel_by_id(-1001000000000, 5000, "https://i.delta.chat/#invite", username="chan0")
        sent = []

        def fake_send(b_, accid, chat_id, data):
            sent.append((os.path.exists(data.file) if getattr(data, "file", None) else None, data.file))
            return 1

        rpc = MagicMock()
        rpc.get_basic_chat_info.return_value = {"chat_type": "Group", "name": "g"}
        b = MagicMock(rpc=rpc)
        b.has_command.return_value = False
        msg = SimpleNamespace(id=1, chat_id=9, from_id=33, text="/channel1qr", file=None, viewtype="Text", quote=None,
                              override_sender_name=None, is_info=False, is_bot=False)
        with patch.object(bot, "main_loop", self.loop), patch.object(bot, "tg_app", None), patch.object(bot, "_dc_send_msg_with_stats", fake_send), \
                patch.object(bot, "_is_dc_admin", return_value=False), patch.object(bot, "_dc_subadmin_fp", return_value=None):
            dc_events.handle_dc_message(b, 1, SimpleNamespace(msg=msg, command="", payload=""))
            end = time.time() + 3
            while not sent and time.time() < end:
                time.sleep(0.02)
        self.assertTrue(sent, "no reply was sent")
        existed, path = sent[0]
        self.assertTrue(existed, "the QR file did not exist when the reply was sent")
        end = time.time() + 3
        while os.path.exists(path) and time.time() < end:
            time.sleep(0.02)
        self.assertFalse(os.path.exists(path))


class TestChannelsCommandScale(TempDb):
    def setUp(self):
        super().setUp()
        stats = getattr(dc_commands, "_channel_dc_stats", None)
        if stats is not None:
            stats.update({"at": 0.0, "by_dc_chat": {}})
        caching._channels_cache.clear()
        self.fill_channels()
        self.fill_message_map()

    def run_requests(self, payload_user, n=1000, is_private=False, admin_fp=None):
        """n /channels requests through the real admin and sub-admin checks; returns RPC and query counts."""
        if admin_fp:
            database.set_config("admin_dc_fingerprint", admin_fp)
        rpc = MagicMock()
        rpc.get_basic_chat_info.side_effect = lambda accid, cid: {"name": f"Chan {cid}", "chat_type": "Single" if is_private else "Group"}
        rpc.get_chat_contacts.return_value = [1, 2, 3]
        rpc.get_contact.return_value = SimpleNamespace(id=1, address="someone@example.org")
        rpc.get_contact_encryption_info.return_value = "No encryption."
        b = MagicMock(rpc=rpc)
        queries = collections.Counter()
        for name in ("get_bridge_message_count", "get_bridge_message_counts", "get_all_channels", "get_channel_dc_creator"):
            orig = getattr(database, name, None)
            if orig is None:
                continue   # v2.39.0 has no batched count

            def counting(*a, _orig=orig, _name=name, **k):
                queries[_name] += 1
                return _orig(*a, **k)
            patch.object(database, name, counting).start()
        self.addCleanup(patch.stopall)
        sent = []
        reply = "_dc_reply_with_stats" if hasattr(dc_commands, "_dc_reply_with_stats") else None
        send_patch = patch.object(dc_commands, reply, side_effect=lambda *a: sent.append(a)) if reply else \
            patch.object(bot, "_dc_send_msg_with_stats", side_effect=lambda *a: sent.append(a))
        with send_patch:
            ev = SimpleNamespace(msg=SimpleNamespace(chat_id=9, from_id=payload_user), payload="", command="/channels")
            with cpu() as c:
                for _ in range(n):
                    dc_commands.channels_command_dc(b, 1, ev)
        total = len(rpc.method_calls)
        return total, queries, sent, c.ms, rpc

    def test_1000_requests_for_250_channels_cost_one_pass(self):
        # the real owner / sub-admin checks run (an owner key is configured), so every request pays its
        # own few RPCs; the channel list itself is built once
        total, queries, sent, ms, rpc = self.run_requests(33, admin_fp="A" * 40)
        per_request = (total - 2 * N_CHANNELS - 1) / 1000
        print(f"\n[H1] /channels x1000 over {N_CHANNELS} channels: {total} RPCs in all "
              f"({2 * N_CHANNELS + 1} for the one list pass, about {per_request:.1f} per request for the admin, "
              f"sub-admin and chat-type checks), {dict(queries)}, {ms:.0f} ms CPU")
        self.assertEqual(len(sent), 1000)
        self.assertLessEqual(rpc.get_chat_contacts.call_count, N_CHANNELS)    # one pass, shared by all requests
        self.assertLessEqual(total, 2 * N_CHANNELS + 1 + 6 * 1000)           # plus at most 6 RPCs per request
        self.assertEqual(queries["get_bridge_message_count"], 0)
        self.assertLessEqual(queries["get_bridge_message_counts"], 1)
        text = sent[0][3].text
        self.assertIn("/channel1 ", text)
        self.assertIn("— 💬 48", text)   # 12000 rows / 250 channels = 48 per channel

    def test_sub_admin_view_needs_no_query_per_channel(self):
        sub_fp = "B" * 40
        database.add_dc_subadmin(sub_fp, "sub@example.org") if hasattr(database, "add_dc_subadmin") else None
        conn = database._connect()
        conn.execute("UPDATE channels SET tg_channel_username = NULL, created_by_dc_fp = ? WHERE id <= 100", (sub_fp,))
        conn.commit()
        conn.close()
        rpc = MagicMock()
        rpc.get_basic_chat_info.return_value = {"name": "x", "chat_type": "Single"}
        rpc.get_chat_contacts.return_value = [1, 2]
        rpc.get_contact.return_value = SimpleNamespace(id=1)
        queries = collections.Counter()
        orig = database.get_channel_dc_creator
        patch.object(database, "get_channel_dc_creator", lambda *a: (queries.update(["creator"]), orig(*a))[1]).start()
        self.addCleanup(patch.stopall)
        sent = []
        with patch.object(bot, "_dc_send_msg_with_stats", side_effect=lambda *a: sent.append(a)), \
                patch.object(bot, "_is_dc_admin", return_value=False), patch.object(bot, "_dc_subadmin_fp", return_value=sub_fp):
            dc_commands.channels_command_dc(MagicMock(rpc=rpc), 1, SimpleNamespace(msg=SimpleNamespace(chat_id=9, from_id=33), payload="", command="/channels"))
        self.assertEqual(queries["creator"], 0)   # v2.40.0 first cut: one query per channel
        self.assertIn("ID: -100", sent[0][3].text)   # the private channels of this sub-admin are listed


# --------------------------------------------------------------------------------------------
# H2: link previews
# --------------------------------------------------------------------------------------------

def named_channel_lookup():
    """get_input_entity and get_entity stubs: every name is a channel with that username."""
    from telethon.tl.types import Channel
    return (AsyncMock(side_effect=lambda name: name),
            AsyncMock(side_effect=lambda peer: MagicMock(spec=Channel, username=peer)))


class TestPreviewLimits(TempDb):
    def setUp(self):
        super().setUp()
        reset(dc_events, "_preview_entities", "_preview_resolve_times", "_preview_work_times", "_preview_bytes")

    def tearDown(self):
        reset(dc_events, "_preview_entities", "_preview_resolve_times", "_preview_work_times", "_preview_bytes")
        super().tearDown()

    def run_previews(self, n, username_for, **handler_kwargs):
        from telethon.tl.types import Channel
        client = MagicMock()
        client.is_connected.return_value = True
        client.get_input_entity, client.get_entity = named_channel_lookup()
        client.get_messages = AsyncMock(return_value=None)

        async def go():
            with patch.object(bot, "userbot_client", client), \
                    patch.object(bot, "_extract_public_tg_post_rich", AsyncMock(return_value=None)), \
                    patch.object(bot, "_async_handle_direct_tg_post", dc_events._async_handle_direct_tg_post), \
                    patch.object(dc_events, "_react"):
                for i in range(n):
                    await dc_events._async_handle_direct_tg_post(MagicMock(), 1, 2, username_for(i), 1000 + i, **handler_kwargs)
        asyncio.run(go())
        return client

    def test_500_previews_of_one_channel_resolve_the_name_once(self):
        client = self.run_previews(500, lambda i: "durov")
        print(f"\n[H2] 500 previews, one channel: {client.get_entity.await_count} username lookups, "
              f"{client.get_messages.await_count} message fetches")
        self.assertLessEqual(client.get_entity.await_count, 1)

    def test_global_budget_caps_work_across_many_senders(self):
        client = self.run_previews(500, lambda i: "durov")
        self.assertLessEqual(client.get_messages.await_count, 30)   # the hourly global budget

    def test_username_lookups_are_capped_per_day(self):
        with patch.object(dc_events, "PREVIEW_GLOBAL_PER_HOUR", 10 ** 6, create=True), patch.object(dc_events, "PREVIEW_GLOBAL_PER_DAY", 10 ** 6, create=True):
            client = self.run_previews(400, lambda i: f"channel{i}")
        self.assertLessEqual(client.get_entity.await_count, 100)   # lookups per day

    def test_owner_and_sub_admin_previews_skip_the_global_budget(self):
        client = self.run_previews(100, lambda i: "durov", privileged=True)
        self.assertGreater(client.get_messages.await_count, 30)
        dc_events._preview_work_times.clear() if hasattr(dc_events, "_preview_work_times") else None

    def test_daily_byte_budget_stops_strangers_but_not_the_owner(self):
        from telethon.tl.types import Channel
        sent = []

        async def fake_send(bot_, accid, chat_id, msg_data):
            if msg_data.file and not dc_events._preview_privileged.get():
                dc_events._count_preview_bytes(msg_data.file)
            sent.append(msg_data.file)

        fetched = []

        async def fake_pkg(post, path, dc_chat_id=None):
            fetched.append(path)
            with open(path, "wb") as f:
                f.write(b"x" * (10 * 1024 * 1024))   # a 10 MB package
            return True

        post = SimpleNamespace(author_name="A", text_markdown="hi", image_urls=["u", "v"], videos=[], is_rich=True, teaser="t", album_post_ids=[1])
        client = MagicMock()
        client.is_connected.return_value = True
        client.get_input_entity, client.get_entity = named_channel_lookup()
        client.get_messages = AsyncMock(return_value=None)

        async def go(privileged, n):
            with patch.object(bot, "userbot_client", client), patch.object(bot, "_extract_public_tg_post_rich", AsyncMock(return_value=post)), \
                    patch.object(bot, "_package_tg_post_webxdc", fake_pkg), patch.object(dc_events, "_send_preview_reply", fake_send), \
                    patch.object(dc_events, "_react"), patch.object(dc_events, "PREVIEW_DAILY_BYTES", 35 * 1024 * 1024), \
                    patch.object(dc_events, "PREVIEW_GLOBAL_PER_HOUR", 10 ** 6, create=True), patch.object(dc_events, "PREVIEW_GLOBAL_PER_DAY", 10 ** 6, create=True), \
                    patch.object(database, "add_cached_tg_post"), patch.object(database, "get_cached_tg_post", return_value=None):
                for i in range(n):
                    await dc_events._async_handle_direct_tg_post(MagicMock(), 1, 2, "durov", 100 + i, privileged=privileged)

        # count bytes the way the real _send_preview_reply does (it is replaced above to avoid the limiter)
        real_count = dc_events._count_preview_bytes
        with patch.object(dc_events, "_count_preview_bytes", real_count):
            asyncio.run(go(False, 10))
        strangers = len([f for f in sent if f])
        asyncio.run(go(True, 5))
        owner = len([f for f in sent if f]) - strangers
        print(f"\n[S4] 10 previews of 10 MB package against a 35 MB daily budget: {strangers} delivered to strangers, owner {owner} of 5")
        self.assertLessEqual(strangers, 4)     # 35 MB budget: the check is made before each fetch, so at most one over
        self.assertEqual(owner, 5)

    def test_lookup_cap_holds_over_a_day_not_only_within_an_hour(self):
        clock = [1000.0]
        fake_time = SimpleNamespace(monotonic=lambda: clock[0], time=time.time, sleep=time.sleep)
        client = MagicMock()
        client.is_connected.return_value = True
        from telethon.tl.types import Channel
        client.get_input_entity, client.get_entity = named_channel_lookup()
        client.get_messages = AsyncMock(return_value=None)

        async def go():
            with patch.object(bot, "userbot_client", client), patch.object(bot, "_extract_public_tg_post_rich", AsyncMock(return_value=None)), \
                    patch.object(dc_events, "_react"), patch.object(dc_events, "time", fake_time), \
                    patch.object(dc_events, "PREVIEW_GLOBAL_PER_HOUR", 10 ** 6, create=True), patch.object(dc_events, "PREVIEW_GLOBAL_PER_DAY", 10 ** 6, create=True):
                for i in range(400):                    # one new channel every 3 minutes: 20 hours, never more than 20 an hour
                    clock[0] += 180
                    await dc_events._async_handle_direct_tg_post(MagicMock(), 1, 2, f"channel{i}", 1000 + i)
        asyncio.run(go())
        self.assertLessEqual(client.get_entity.await_count, 100)   # 60 an hour would allow all 400

    def test_cached_previews_for_strangers_draw_from_the_reply_budget(self):
        database.add_cached_tg_post("durov/5", "text", "cached text")
        security._reply_tokens = 0.0
        sent = []

        async def fake_send(bot_, accid, chat_id, data):
            sent.append(data)

        async def go(privileged):
            with patch.object(dc_events, "_send_preview_reply", fake_send), patch.object(dc_events, "_react") as react:
                await dc_events._async_handle_direct_tg_post(MagicMock(), 1, 2, "durov", 5, privileged=privileged)
                return react

        self.addCleanup(setattr, security, "_reply_tokens", float(security.COMMAND_REPLY_PER_MINUTE))
        react = asyncio.run(go(False))
        self.assertEqual(sent, [])                                        # a stranger with the budget used up
        self.assertIn("⛔", [c.args[3] for c in react.call_args_list])
        asyncio.run(go(True))
        self.assertEqual(len(sent), 1)                                    # the owner and sub-admins are not held to it

    def test_concurrent_previews_cannot_overshoot_the_daily_byte_budget(self):
        files = []
        for i in range(3):
            fd, path = tempfile.mkstemp(dir=self.temp.name)
            os.write(fd, b"x" * (10 * 1024 * 1024))
            os.close(fd)
            files.append(path)
        sent = []

        async def go():
            async def one(path):
                try:
                    await dc_events._send_preview_reply(MagicMock(), 1, 2, SimpleNamespace(file=path))
                    sent.append(path)
                except dc_events._PreviewBudgetExceeded:
                    pass
            with patch.object(dc_events, "PREVIEW_DAILY_BYTES", 25 * 1024 * 1024), \
                    patch.object(dc_events, "_wait_for_global_dc_rate_limit", AsyncMock()), patch.object(bot, "_dc_send_msg_with_stats", return_value=1):
                dc_events._preview_privileged.set(False)
                await asyncio.gather(*(one(p) for p in files))
        asyncio.run(go())
        self.assertEqual(len(sent), 2)                                          # 3 x 10 MB against 25 MB: the third is refused
        self.assertEqual(dc_events._preview_bytes_today(), 20 * 1024 * 1024)    # the running total matches the deque

    def test_cache_directory_is_capped_oldest_first(self):
        with tempfile.TemporaryDirectory() as d:
            now = time.time()
            for i in range(30):
                p = os.path.join(d, f"f{i}.xdc")
                with open(p, "wb") as f:
                    f.write(b"x" * 1000)
                os.utime(p, (now - 1000 + i, now - 1000 + i))
            freed = dc_events._evict_preview_cache(d, max_bytes=10_000)
            left = sorted(os.listdir(d), key=lambda n: int(n[1:-4]))
        self.assertEqual(freed, 20_000)
        self.assertEqual(left, [f"f{i}.xdc" for i in range(20, 30)])   # the newest ten stay

    def test_uncached_preview_file_is_deleted_after_sending(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "bot_post.jpg")
            open(p, "wb").write(b"x")
            dc_events._discard_uncached_file(p, cache_allowed=True)
            self.assertTrue(os.path.exists(p))
            dc_events._discard_uncached_file(p, cache_allowed=False)
            self.assertFalse(os.path.exists(p))


class TestRichPostItemCaps(unittest.TestCase):
    def test_a_post_with_100_photos_downloads_at_most_the_cap(self):
        import formatting
        PageBlockPhoto = type("PageBlockPhoto", (), {})
        blocks = []
        photos = {}
        for i in range(100):
            b = PageBlockPhoto()
            b.photo_id = i
            b.caption = None
            blocks.append(b)
            photos[i] = SimpleNamespace(id=i, sizes=[])
        client = MagicMock()
        calls = []

        async def download_media(obj, file=None, thumb=None):
            calls.append(obj.id)
            with open(file, "wb") as f:
                f.write(b"x")
            return file

        client.download_media = download_media
        with tempfile.TemporaryDirectory() as d:
            image_urls, videos = [], []
            asyncio.run(formatting._process_page_blocks(blocks, photos, {}, client, 1, image_urls, videos, set(), set(), d))
        print(f"\n[H2] rich post with 100 photos: {len(calls)} downloads")
        self.assertLessEqual(len(calls), 20)


# --------------------------------------------------------------------------------------------
# L4: per-event costs
# --------------------------------------------------------------------------------------------

class TestMsgsChangedCost(TempDb):
    def setUp(self):
        super().setUp()
        reset(dc_events, "_seen_pre_messages", "_not_pre_messages", "_own_messages")

    def test_state_changes_of_our_own_messages_cost_one_rpc_in_total(self):
        rpc = MagicMock()
        rpc.get_message.return_value = SimpleNamespace(id=5, from_id=1, chat_id=9, download_state="Done", text="x", is_edited=False)
        b = MagicMock(rpc=rpc)
        queries = []
        orig = database.is_pending_download
        patch.object(database, "is_pending_download", lambda i: (queries.append(i), orig(i))[1]).start()
        self.addCleanup(patch.stopall)
        mappings = MagicMock(return_value=[])
        with patch.object(bot, "tg_app", MagicMock()), patch.object(bot, "main_loop", MagicMock()), \
                patch.object(database, "get_tg_mappings_with_hash_by_dc_msg_id", mappings):
            with cpu() as c:
                for _ in range(1000):   # queued, sent, delivered, read ... for 250 bridged messages
                    dc_events.handle_dc_message_changed(b, 1, SimpleNamespace(msg_id=5, chat_id=9))
        print(f"\n[L4] 1000 MsgsChanged for one own message: {rpc.get_message.call_count} get_message RPCs, "
              f"{mappings.call_count} mapping queries, {c.ms:.0f} ms CPU")
        self.assertLessEqual(rpc.get_message.call_count, 1)
        self.assertLessEqual(mappings.call_count, 1)


class TestPrune(TempDb):
    def vm_steps(self, func):
        conn_steps = [0]
        real_connect = database._connect

        def counting_connect(*a, **k):
            conn = real_connect(*a, **k)
            conn.set_progress_handler(lambda: conn_steps.__setitem__(0, conn_steps[0] + 1) or 0, 100)
            return conn

        with patch.object(database, "_connect", counting_connect):
            func()
        return conn_steps[0]

    def test_prune_costs_a_range_delete_not_a_table_scan(self):
        self.fill_message_map(n=10005)   # the hourly steady state: a few rows over the cap
        with cpu() as c:
            steps = self.vm_steps(lambda: database.cleanup_old_records(limit=10000))
        conn = database._connect()
        left = conn.execute("SELECT COUNT(*) FROM message_map").fetchone()[0]
        conn.close()
        print(f"\n[L4] prune of 10,005 rows down to 10,000: about {steps * 100} VM steps, {c.ms:.0f} ms CPU")
        self.assertEqual(left, 10000)
        self.assertLess(steps, 200)   # v2.39.0: a scan with NOT IN over every row, on every minute

    def test_polls_are_pruned_by_age(self):
        database.save_poll_context("fresh", 1, 2)
        conn = database._connect()
        conn.execute("INSERT INTO polls (poll_id, tg_chat_id, dc_chat_id, created_at) VALUES ('old', 1, 2, ?)",
                     (int(time.time()) - 40 * 86400,))
        conn.commit()
        conn.close()
        res = database.cleanup_old_records()
        self.assertEqual(res["polls"], 1)
        self.assertIsNotNone(database.get_poll_context("fresh"))
        self.assertIsNone(database.get_poll_context("old"))


class TestPendingTimeouts(unittest.TestCase):
    def test_hundreds_of_waiting_messages_use_one_thread(self):
        before = threading.active_count()
        with patch.object(dc_events, "resolve_pending_download", lambda *a, **k: None):
            for i in range(300):
                dc_events._schedule_pending_timeout(MagicMock(), 1, i, 0.5)
            during = threading.active_count()
            time.sleep(0.8)
        print(f"\n[L4] 300 waiting attachments: {during - before} extra thread(s)")
        self.assertLessEqual(during - before, 2)


if __name__ == "__main__":
    unittest.main()
