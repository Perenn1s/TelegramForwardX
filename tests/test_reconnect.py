import _local_dir  # noqa: F401  (isolates local data; must stay first)
"""An outage never ends MemeBot: it waits, reconnects and catches up by itself."""

import asyncio
import configparser
import logging
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from playwright.async_api import Error as PlaywrightError
from telethon.errors import FloodWaitError, ServerError
from telethon.sessions import MemorySession

from browser_publisher import BrowserAttention, BrowserPublisher, BrowserSettings, BrowserUnavailable
from delivery_store import DeliveryStore
from forwarder import NeedsAttention, OFFLINE_REPORT_SECONDS, Outage, STABLE_SECONDS, main
from load_Api_x import create_telegram

CHANNEL = -1001
OFFLINE = "Connection to Telegram failed 3 time(s)"


def message(id, text="hello"):
    return SimpleNamespace(id=id, message=text, photo=False, video=False)


class FakeTelegram:
    """One client: connects or not, then stays up until told to drop."""

    def __init__(self, channel, *, online=True, me="me", connect_error=None):
        self.channel, self.online, self.me = channel, online, me
        self.connect_error = connect_error or ConnectionError(OFFLINE)
        self.session = object()
        self.dropped = asyncio.get_running_loop().create_future()
        self.start = AsyncMock()
        self.connect = AsyncMock(side_effect=self._connect)
        self.disconnect = AsyncMock()
        self.add_event_handler = Mock()
        self.remove_event_handler = Mock()

    async def _connect(self):
        if not self.online:
            raise self.connect_error

    async def get_me(self):
        return self.me

    async def get_input_entity(self, channel):
        return "entity"

    async def iter_messages(self, entity, min_id, reverse, limit):
        for item in [item for item in self.channel if item.id > min_id]:
            yield item

    def drop(self, error=None):
        self.dropped.set_exception(error or ConnectionError(OFFLINE))

    async def run_until_disconnected(self):
        await self.dropped


class ReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = DeliveryStore(":memory:")
        self.addCleanup(self.store.close)
        self.store.initialize(CHANNEL, 0)
        self.channel = []
        self.publisher = Mock(prepare=AsyncMock(), submit=AsyncMock(return_value="999"),
                              start=AsyncMock(), close=AsyncMock(), close_idle=AsyncMock(),
                              shutdown=AsyncMock())
        config = configparser.ConfigParser()
        config.read_dict({"Settings": {}, "Telegram": {"Telegram_CHANNEL_USERNAME": str(CHANNEL)}})
        self.clients, self.delays = [], []
        self.pause = asyncio.sleep
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        for target, value in {
                "forwarder.read_config": Mock(return_value=config),
                "forwarder.resolve_proxy": Mock(return_value=None),
                "forwarder.BrowserPublisher": Mock(return_value=self.publisher),
                "forwarder.utils.get_peer_id": Mock(return_value=CHANNEL),
                "forwarder.media_temp_dir": Mock(return_value=directory.name),
                "forwarder.asyncio.sleep": self.fake_sleep}.items():
            patcher = patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def fake_sleep(self, delay):
        self.delays.append(delay)
        await self.pause(0)

    def client(self, **options):
        client = FakeTelegram(self.channel, **options)
        self.clients.append(client)
        return client

    async def until(self, condition):
        async def poll():
            while not condition():
                await self.pause(0.005)
        await asyncio.wait_for(poll(), 5)

    def run_main(self, *clients, **options):
        factory = patch("forwarder.create_telegram", side_effect=clients)
        self.factory = factory.start()
        self.addCleanup(factory.stop)
        task = asyncio.create_task(main(self.store, **options))

        async def stop():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.addAsyncCleanup(stop)
        return task

    def state(self, message_id):
        row = self.store.get(CHANNEL, message_id)
        return row and row["state"]

    async def test_outage_is_waited_out_and_missed_messages_are_posted(self):
        self.channel.append(message(1))
        first, offline, back = self.client(), self.client(online=False), self.client()
        with self.assertLogs("forwarder", "INFO") as logs:
            task = self.run_main(first, offline, back)
            await self.until(lambda: self.state(1) == "sent")
            first.drop()
            self.channel.append(message(2))  # Posted while MemeBot was offline.
            await self.until(lambda: self.state(2) == "sent")
        self.assertFalse(task.done())
        self.assertEqual(self.publisher.submit.await_count, 2)
        # The login is kept in memory, checked without a prompt, and X's only once.
        self.assertEqual([call.args[2] for call in self.factory.call_args_list],
                         [None, first.session, offline.session])
        first.start.assert_awaited_once()
        offline.connect.assert_awaited_once()
        offline.start.assert_not_awaited()
        back.start.assert_not_awaited()
        self.publisher.start.assert_awaited_once_with(allow_login=True)
        first.disconnect.assert_awaited()
        offline.disconnect.assert_awaited()
        self.assertEqual(self.delays[:2], [5, 10])
        text = "\n".join(logs.output)
        self.assertEqual(text.count("cannot be reached"), 1)
        self.assertEqual(text.count("reconnected"), 1)

    async def test_starting_without_a_network_waits_for_it(self):
        clients = [self.client(online=False) for _ in range(7)]
        self.channel.append(message(1))
        for background in (False, True):
            with self.subTest(background=background):
                self.delays.clear()
                self.publisher.start.reset_mock()
                last = self.client()
                task = self.run_main(*clients, last, non_interactive=background)
                await self.until(lambda: self.publisher.start.await_count)
                self.assertFalse(task.done())
                self.assertEqual(self.delays, [5, 10, 20, 40, 60, 60, 60])
                self.assertEqual(last.start.await_count, int(not background))
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_login_lost_during_the_outage_stops_without_a_prompt(self):
        first, revoked = self.client(), self.client(me=None)
        task = self.run_main(first, revoked)
        await self.until(lambda: first.add_event_handler.called)
        first.drop()
        with self.assertRaisesRegex(NeedsAttention, "login required"):
            await task
        revoked.start.assert_not_awaited()
        self.publisher.shutdown.assert_awaited()

    async def test_telegram_trouble_while_reconnecting_is_retried(self):
        trouble = self.client(online=False, connect_error=ServerError(None, "No workers running", -500))
        # Telethon passes this on when the server hangs up during the handshake.
        hung_up = self.client(online=False, connect_error=asyncio.IncompleteReadError(b"", 8))
        flood = self.client(online=False, connect_error=FloodWaitError(None, capture=400))
        first, back = self.client(), self.client()
        task = self.run_main(first, trouble, hung_up, flood, back)
        await self.until(lambda: first.add_event_handler.called)
        first.drop()
        await self.until(lambda: back.add_event_handler.called)
        self.assertFalse(task.done())
        self.assertEqual(self.delays, [5, 10, 20, 400])

    async def test_connection_that_never_answers_is_abandoned(self):
        first, silent, back = self.client(), self.client(), self.client()
        silent.connect.side_effect = asyncio.Event().wait
        with patch("forwarder.CONNECT_TIMEOUT_SECONDS", 0.05):
            task = self.run_main(first, silent, back)
            await self.until(lambda: first.add_event_handler.called)
            first.drop()
            await self.until(lambda: back.add_event_handler.called)
        self.assertFalse(task.done())
        silent.disconnect.assert_awaited()

    async def test_connection_lost_while_reading_history_reconnects(self):
        first, back = self.client(), self.client()

        async def broken(*args, **kwargs):
            yield message(1)
            raise ConnectionError(OFFLINE)
        first.iter_messages = broken
        self.channel.extend([message(1), message(2)])
        self.run_main(first, back)
        await self.until(lambda: self.state(2) == "sent")
        self.assertEqual(self.state(1), "sent")
        self.assertEqual(self.publisher.submit.await_count, 2)

    async def test_post_in_progress_is_finished_before_reconnecting(self):
        self.channel.append(message(1))
        first, back = self.client(), self.client()
        clicked, confirmed = asyncio.Event(), asyncio.Event()

        async def submit():
            clicked.set()
            await confirmed.wait()
            return "999"
        self.publisher.submit.side_effect = submit
        self.run_main(first, back)
        await clicked.wait()
        first.drop()
        await self.pause(0.05)
        self.assertEqual(self.factory.call_count, 1)
        self.publisher.shutdown.assert_not_awaited()
        confirmed.set()
        await self.until(lambda: back.add_event_handler.called)
        self.assertEqual(self.state(1), "sent")
        self.publisher.submit.assert_awaited_once()

    async def test_post_left_unconfirmed_by_the_outage_still_stops(self):
        self.channel.append(message(1))
        first = self.client()
        clicked, confirmed = asyncio.Event(), asyncio.Event()

        async def submit():
            clicked.set()
            await confirmed.wait()
            raise BrowserAttention("no permalink")
        self.publisher.submit.side_effect = submit
        task = self.run_main(first)
        await clicked.wait()
        first.drop()
        await self.pause(0.05)
        confirmed.set()
        with self.assertRaisesRegex(NeedsAttention, "uncertain"):
            await task
        self.assertEqual(self.state(1), "uncertain")
        self.assertEqual(self.factory.call_count, 1)

    async def test_problem_that_needs_a_person_is_not_taken_for_an_outage(self):
        self.channel.append(message(1))
        first = self.client()

        async def prepare(*args, **kwargs):
            first.drop()
            raise BrowserAttention("X login expired")
        self.publisher.prepare.side_effect = prepare
        with self.assertRaisesRegex(NeedsAttention, "login expired"):
            await self.run_main(first)
        self.assertEqual(self.delays, [])

    async def test_unreachable_x_at_startup_is_retried(self):
        self.publisher.start.side_effect = [BrowserUnavailable("net::ERR_NETWORK_CHANGED")] * 2 + [None]
        first = self.client()
        task = self.run_main(first)
        await self.until(lambda: first.add_event_handler.called)
        self.assertFalse(task.done())
        self.assertEqual(self.delays, [5, 10])


class OutageTests(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.outage = Outage(clock=lambda: self.now)
        self.addCleanup(self.outage.telethon_warnings, True)

    def test_hours_offline_log_a_few_lines_only(self):
        with self.assertLogs("forwarder", "INFO") as logs:
            for _ in range(6 * 60):
                self.now += self.outage.failed(ConnectionError(OFFLINE))
            self.outage.restored()
        hours = 6 * 3600 / OFFLINE_REPORT_SECONDS
        self.assertLessEqual(len(logs.output), hours + 2)
        self.assertIn("reconnected after 35", logs.output[-1])

    def test_telethon_warnings_return_after_the_outage(self):
        sender = logging.getLogger("telethon.network.mtprotosender")
        with self.assertLogs("forwarder", "INFO"):
            before = sender.isEnabledFor(logging.WARNING)
            self.outage.failed(ConnectionError(OFFLINE))
            self.assertFalse(sender.isEnabledFor(logging.WARNING))
            self.assertTrue(sender.isEnabledFor(logging.ERROR))
            self.outage.restored()
        self.assertEqual(sender.isEnabledFor(logging.WARNING), before)

    def test_pauses_start_short_again_only_after_a_stable_connection(self):
        error = ConnectionError(OFFLINE)
        with self.assertLogs("forwarder", "INFO"):
            self.assertEqual([self.outage.failed(error) for _ in range(3)], [5, 10, 20])
            self.outage.restored()
            self.now += STABLE_SECONDS - 1
            self.assertEqual(self.outage.failed(error), 40)
            self.outage.restored()
            self.now += STABLE_SECONDS
            self.assertEqual(self.outage.failed(error), 5)


class SessionTests(unittest.TestCase):
    def test_reconnecting_reuses_the_session_in_memory(self):
        config = configparser.ConfigParser()
        config.read_dict({"Telegram": {"Telegram_API_ID": "1", "Telegram_API_HASH": "x"}})
        session = MemorySession()
        with patch("load_Api_x.SyncFriendlySession") as from_file:
            self.assertIs(create_telegram(config, None, session).session, session)
        from_file.assert_not_called()


class BrowserNetworkTests(unittest.IsolatedAsyncioTestCase):
    def publisher(self):
        publisher = BrowserPublisher(".", BrowserSettings())
        publisher.page = Mock(is_closed=Mock(return_value=False), close=AsyncMock(),
                              evaluate=AsyncMock(return_value=[1920, 1080]),
                              add_locator_handler=AsyncMock(), remove_locator_handler=AsyncMock())
        publisher.ensure_ready = AsyncMock()
        publisher.settle_after_post = AsyncMock()
        publisher.drop_unsent_page = AsyncMock()
        return publisher

    async def test_network_error_before_the_click_can_be_retried(self):
        for code in ("INTERNET_DISCONNECTED", "NETWORK_CHANGED", "NAME_NOT_RESOLVED", "CONNECTION_TIMED_OUT"):
            with self.subTest(code=code):
                publisher = self.publisher()
                publisher.open_composer = AsyncMock(side_effect=PlaywrightError(
                    f"Page.goto: net::ERR_{code} at https://x.com/compose/post"))
                with self.assertRaisesRegex(BrowserUnavailable, code):
                    await publisher.prepare("message")
                publisher.drop_unsent_page.assert_awaited_once()
                self.assertFalse(publisher.prepared)

    async def test_other_page_errors_still_need_a_person(self):
        publisher = self.publisher()
        publisher.open_composer = AsyncMock(side_effect=PlaywrightError("net::ERR_CERT_AUTHORITY_INVALID"))
        with self.assertRaises(BrowserAttention) as caught:
            await publisher.prepare("message")
        self.assertNotIsInstance(caught.exception, BrowserUnavailable)

    async def test_x_unreachable_at_launch_closes_that_browser_and_can_be_retried(self):
        publisher = self.publisher()
        publisher.attach_manual = AsyncMock(side_effect=PlaywrightError("Page.goto: net::ERR_NAME_NOT_RESOLVED"))
        publisher.close_browser = AsyncMock(return_value=True)
        publisher.keep_page = True
        with self.assertRaisesRegex(BrowserUnavailable, "NAME_NOT_RESOLVED"):
            await publisher.start_manual()
        publisher.close_browser.assert_awaited_once_with(wait_for_exit=True)
        self.assertFalse(publisher.keep_page)


if __name__ == "__main__":
    unittest.main()
