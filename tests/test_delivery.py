import _local_dir  # noqa: F401  (isolates local data; must stay first)
import asyncio
import configparser
import os
import sqlite3
from pathlib import Path
import tempfile
import threading
import time
import unittest
import subprocess
import sys
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import requests

from delivery_store import DeliveryStore, instance_lock
from forwarder import Forwarder, NeedsAttention, cli, main
from run_background import supervise
from browser_publisher import BrowserAttention, BrowserUnavailable, ComposerNotReady, PostLimitReached, PostTooLong
from post_text import MAX_WEIGHT, weighted_length

# Live: X kept Post disabled for a 1,289-weight Chinese message and the
# forwarder retried it forever. 400 CJK characters weigh 800: three parts.
LONG_TEXT = "字" * 400


def message(id=1, text="hello", media=False):
    return SimpleNamespace(id=id, message=text, photo=media, video=False)


class StoreTests(unittest.TestCase):
    def test_abrupt_process_exit_preserves_queue_and_sending_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            script = """
import os, sys
from types import SimpleNamespace
from delivery_store import DeliveryStore
store = DeliveryStore(sys.argv[1])
store.initialize(-1001, 0)
store.ingest(-1001, SimpleNamespace(id=1, message='text', photo=False, video=False))
store.update(store.get(-1001, 1), 'sending')
os._exit(9)
"""
            result = subprocess.run([sys.executable, "-c", script, str(path)], check=False)
            self.assertEqual(result.returncode, 9)
            store = DeliveryStore(path)
            try:
                store.recover()
                self.assertEqual(store.cursor(-1001), 1)
                self.assertEqual(store.get(-1001, 1)["state"], "uncertain")
            finally:
                store.close()

    def test_crash_recovery_and_completed_state_survive_reopen(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            store = DeliveryStore(path)
            store.initialize(-1001, 0)
            for i in range(1, 5):
                store.ingest(-1001, message(i))
            store.update(store.get(-1001, 1), "processing")
            store.update(store.get(-1001, 2), "sending")
            store.update(store.get(-1001, 3), "sent", tweet_id="123")
            store.update(store.get(-1001, 4), "pending", next_attempt=9999999999)
            store.close()
            store = DeliveryStore(path)
            try:
                store.recover()
                self.assertEqual(store.cursor(-1001), 4)
                self.assertEqual(store.get(-1001, 1)["state"], "pending")
                self.assertEqual(store.get(-1001, 2)["state"], "uncertain")
                self.assertEqual(store.get(-1001, 3)["tweet_id"], "123")
                self.assertEqual(store.get(-1001, 4)["next_attempt"], 9999999999)
            finally:
                store.close()

    def test_ingestion_replay_preserves_job_lifecycle(self):
        store = DeliveryStore(":memory:")
        self.addCleanup(store.close)
        store.initialize(-1001, 0)
        store.ingest(-1001, message())
        store.update(store.get(-1001, 1), "sent", tweet_id="123")
        store.ingest(-1001, message())
        self.assertEqual(store.counts(), {"sent": 1})
        self.assertEqual(store.get(-1001, 1)["tweet_id"], "123")

    def test_failed_transaction_does_not_advance_cursor(self):
        store = DeliveryStore(":memory:")
        self.addCleanup(store.close)
        store.initialize(-1001, 0)
        store.db.execute("""CREATE TRIGGER fail_insert BEFORE INSERT ON deliveries
                            BEGIN SELECT RAISE(ABORT, 'simulated disk error'); END""")
        with self.assertRaises(Exception):
            store.ingest(-1001, message())
        self.assertEqual(store.cursor(-1001), 0)

    def test_queue_handles_more_than_old_memory_limit(self):
        store = DeliveryStore(":memory:")
        self.addCleanup(store.close)
        store.initialize(-1001, 0)
        for i in range(1, 251):
            store.ingest(-1001, message(i))
        self.assertEqual(store.counts(), {"pending": 250})
        self.assertEqual(store.next_job(-1001)["message_id"], 1)

    def test_manual_retry_does_not_reset_sent_jobs(self):
        store = DeliveryStore(":memory:")
        self.addCleanup(store.close)
        store.initialize(-1001, 0)
        store.ingest(-1001, message())
        store.update(store.get(-1001, 1), "uncertain")
        store.retry(-1001, 1)
        self.assertEqual(store.get(-1001, 1)["state"], "pending")
        store.update(store.get(-1001, 1), "sent", tweet_id="1")
        with self.assertRaises(ValueError):
            store.retry(-1001, 1)

    def test_waiting_store_leaves_only_its_database_file_and_stays_readable(self):
        # A WAL -shm index stays locked while the store is open, so OneDrive
        # would report it pending for as long as MemeBot runs.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            store = DeliveryStore(path)
            try:
                store.initialize(-1001, 0)
                for i in range(1, 30):
                    store.ingest(-1001, message(i))
                    store.update(store.get(-1001, i), "sent", tweet_id=str(i))
                self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), ["queue.sqlite3"])
                status = DeliveryStore(path, read_only=True)
                try:
                    self.assertEqual(status.counts(), {"sent": 29})
                finally:
                    status.close()
                store.update(store.get(-1001, 29), "uncertain")
            finally:
                store.close()
            reopened = DeliveryStore(path)
            try:
                self.assertEqual(reopened.counts(), {"sent": 28, "uncertain": 1})
            finally:
                reopened.close()

    def test_database_left_in_wal_mode_is_converted_with_every_update(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            # An older MemeBot used WAL and may have been closed without folding
            # its last commits back into the database file.
            script = """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute('PRAGMA journal_mode=WAL')
db.execute('PRAGMA wal_autocheckpoint=0')
db.execute('CREATE TABLE cursors (channel_id INTEGER PRIMARY KEY, message_id INTEGER NOT NULL)')
db.execute('INSERT INTO cursors VALUES (-1001, 42)')
db.commit()
os._exit(9)
"""
            result = subprocess.run([sys.executable, "-c", script, str(path)], check=False)
            self.assertEqual(result.returncode, 9)
            self.assertGreater(path.with_name(path.name + "-wal").stat().st_size, 0)
            store = DeliveryStore(path)
            try:
                self.assertEqual(store.cursor(-1001), 42)
                self.assertEqual(store.db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
                self.assertEqual(sorted(p.name for p in Path(directory).iterdir()), ["queue.sqlite3"])
            finally:
                store.close()

    def test_instance_lock_releases_on_close(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "instance.lock"
            with instance_lock(path):
                with self.assertRaisesRegex(RuntimeError, "already running"):
                    with instance_lock(path):
                        pass
            with instance_lock(path):
                pass


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = DeliveryStore(":memory:")
        self.addCleanup(self.store.close)
        self.store.initialize(-1001, 0)
        self.publisher = Mock(prepare=AsyncMock(), submit=AsyncMock(return_value="999"),
                              start=AsyncMock(), close=AsyncMock(), close_idle=AsyncMock(),
                              shutdown=AsyncMock())
        self.telegram = Mock()
        self.service = Forwarder(self.publisher, self.telegram, "entity", -1001, self.store)
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.base_patch = patch("forwarder.BASE_DIR", self.directory.name)
        self.base_patch.start()
        self.addCleanup(self.base_patch.stop)

    def add_job(self, id=1, media=False, text="hello"):
        self.store.ingest(-1001, message(id, text=text, media=media))
        return self.store.get(-1001, id)

    async def post_thread(self):
        while (job := self.store.next_job(-1001)) is not None:
            await self.service.process(job)

    async def test_success_records_id_only_after_submit_and_persists_sending_before_click(self):
        async def submit():
            self.assertEqual(self.store.get(-1001, 1)["state"], "sending")
            return "999"
        self.publisher.submit.side_effect = submit
        await self.service.process(self.add_job())
        self.assertEqual(self.store.get(-1001, 1)["tweet_id"], "999")
        self.assertEqual(self.store.get(-1001, 1)["state"], "sent")
        self.publisher.prepare.assert_awaited_once_with("hello", None)

    async def test_browser_closes_once_after_entire_batch_is_durably_sent(self):
        self.add_job(1)
        self.add_job(2)
        async def close_idle():
            self.assertEqual(self.store.counts(), {'sent': 2})
            self.assertEqual(self.publisher.submit.await_count, 2)
        self.publisher.close_idle.side_effect = close_idle
        with patch('forwarder.wait_signal', new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.service.run()
        self.publisher.close_idle.assert_awaited_once()

    async def test_browser_opened_for_startup_check_closes_when_nothing_is_due(self):
        # Before: it stayed open, in front, until the first post was sent.
        waits = AsyncMock(side_effect=[None, None, asyncio.CancelledError])
        with patch('forwarder.wait_signal', new=waits):
            with self.assertRaises(asyncio.CancelledError):
                await self.service.run()
        self.assertEqual(waits.await_count, 3)
        self.publisher.close_idle.assert_awaited_once()  # Not again on every idle tick.
        self.publisher.submit.assert_not_awaited()

    async def test_browser_closes_during_a_long_retry_wait_and_not_a_short_one(self):
        for delay, closes in ((20, 0), (3600, 1)):
            with self.subTest(delay=delay):
                self.publisher.close_idle.reset_mock()
                self.service.browser_in_use = True
                job = self.add_job(delay)
                self.store.update(job, 'pending', error='not ready', next_attempt=time.time() + delay)
                with patch('forwarder.wait_signal', new=AsyncMock(side_effect=asyncio.CancelledError)):
                    with self.assertRaises(asyncio.CancelledError):
                        await self.service.run()
                self.assertEqual(self.publisher.close_idle.await_count, closes)
                self.publisher.prepare.assert_not_awaited()
                self.store.update(job, 'sent', tweet_id='1')

    async def test_browser_closed_while_idle_is_closed_again_after_the_next_delivery(self):
        with patch('forwarder.wait_signal', new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.service.run()
            self.add_job()
            with self.assertRaises(asyncio.CancelledError):
                await self.service.run()
        self.assertEqual(self.store.counts(), {'sent': 1})
        self.assertEqual(self.publisher.close_idle.await_count, 2)

    async def test_browser_stays_open_while_an_album_is_still_collecting(self):
        await self.service.process(self.add_job())
        self.store.ingest(-1001, SimpleNamespace(id=2, message='album', photo=True, video=False, grouped_id=42))
        self.assertIsNone(self.store.next_job(-1001))
        with patch('forwarder.wait_signal', new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.service.run()
        self.publisher.close_idle.assert_not_awaited()

    async def test_journal_failure_after_publish_does_not_close_browser_or_requeue(self):
        job = self.add_job()
        update = self.store.update
        def fail_sent(job, state, **kwargs):
            if state == 'sent':
                raise sqlite3.OperationalError('disk full')
            return update(job, state, **kwargs)
        with patch.object(self.store, 'update', side_effect=fail_sent):
            with self.assertRaises(sqlite3.OperationalError):
                await self.service.process(job)
        self.assertEqual(self.store.get(-1001, 1)['state'], 'sending')
        self.publisher.close_idle.assert_not_awaited()

    async def test_publish_timeout_is_saved_for_review_and_stops_worker(self):
        self.publisher.submit.side_effect = BrowserAttention("no permalink")
        with self.assertRaises(NeedsAttention):
            await self.service.process(self.add_job())
        self.assertEqual(self.store.get(-1001, 1)["state"], "uncertain")
        self.assertIsNone(self.store.next_job(-1001))
        self.publisher.submit.assert_awaited_once()
        self.publisher.close_idle.assert_not_awaited()

    async def test_closed_browser_during_prepare_requeues_without_stopping(self):
        self.publisher.prepare.side_effect = BrowserUnavailable('tab closed before click')
        await self.service.process(self.add_job())
        job = self.store.get(-1001, 1)
        self.assertEqual(job['state'], 'pending')
        self.assertGreater(job['next_attempt'], 0)
        self.publisher.submit.assert_not_awaited()
        self.publisher.prepare.side_effect = None
        await self.service.process(job)
        self.assertEqual(self.store.get(-1001, 1)['state'], 'sent')
        self.publisher.submit.assert_awaited_once()

    async def test_post_limit_after_click_pauses_queue_without_stopping(self):
        self.publisher.submit.side_effect = PostLimitReached('daily post limit')
        first, second = self.add_job(1), self.add_job(2)
        await self.service.process(first)
        job = self.store.get(-1001, 1)
        self.assertEqual(job['state'], 'pending')
        self.assertGreater(job['next_attempt'], time.time() + 3000)
        # Message order holds the later delivery behind the paused one.
        self.assertEqual(self.store.next_job(-1001)['message_id'], 1)
        self.assertEqual(self.store.get(-1001, 2)['state'], 'pending')
        self.publisher.close_idle.assert_not_awaited()

    async def test_post_limit_before_typing_pauses_queue_without_clicking(self):
        self.publisher.prepare.side_effect = PostLimitReached('daily post limit')
        await self.service.process(self.add_job())
        job = self.store.get(-1001, 1)
        self.assertEqual(job['state'], 'pending')
        self.assertGreater(job['next_attempt'], time.time() + 3000)
        self.publisher.submit.assert_not_awaited()

    async def test_closed_browser_at_preclick_check_can_retry_safely(self):
        self.publisher.submit.side_effect = BrowserUnavailable('closed before click')
        await self.service.process(self.add_job())
        self.assertEqual(self.store.get(-1001, 1)['state'], 'pending')

    async def test_account_lost_at_preclick_check_is_retried_not_uncertain(self):
        self.publisher.submit.side_effect = ComposerNotReady('account not shown before the click')
        await self.service.process(self.add_job())
        self.assertEqual(self.store.get(-1001, 1)['state'], 'pending')

    async def test_connection_loss_after_click_is_never_retried(self):
        self.publisher.submit.side_effect = ConnectionError('lost after click')
        with self.assertRaises(NeedsAttention):
            await self.service.process(self.add_job())
        self.assertEqual(self.store.get(-1001, 1)['state'], 'uncertain')
        self.assertIsNone(self.store.next_job(-1001))

    async def test_cleanup_error_cannot_requeue_successfully_sent_message(self):
        context = Mock()
        context.__enter__ = Mock(return_value=self.directory.name)
        context.__exit__ = Mock(side_effect=PermissionError("file busy"))
        with patch("forwarder.tempfile.TemporaryDirectory", return_value=context):
            await self.service.process(self.add_job())
        self.assertEqual(self.store.get(-1001, 1)["state"], "sent")
        self.assertIsNone(self.store.next_job(-1001))

    async def test_persisted_retry_deadline_is_obeyed_by_worker(self):
        job = self.add_job()
        self.store.update(job, "pending", next_attempt=9999999999)
        with patch("forwarder.wait_signal", new=AsyncMock(side_effect=asyncio.CancelledError)):
            with self.assertRaises(asyncio.CancelledError):
                await self.service.run()
        self.publisher.submit.assert_not_called()

    async def test_history_flood_wait_is_respected(self):
        from telethon.errors import FloodWaitError
        self.service.sync_history = AsyncMock(side_effect=FloodWaitError(None, capture=120))
        with patch("forwarder.asyncio.sleep", new=AsyncMock(side_effect=asyncio.CancelledError)) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                await self.service.watch_history()
        sleep.assert_awaited_once_with(120)

    async def test_composer_failure_preserves_job_and_stops_without_clicking(self):
        self.publisher.prepare.side_effect = BrowserAttention("login required")
        first = self.add_job()
        self.add_job(2)
        with self.assertRaises(NeedsAttention):
            await self.service.process(first)
        self.assertEqual(self.store.get(-1001, 1)["state"], "failed")
        self.assertEqual(self.store.next_job(-1001)["message_id"], 2)
        self.publisher.submit.assert_not_awaited()

    async def test_slow_composer_retries_later_without_stopping(self):
        # Live: right after launch X loaded too slowly twice; nothing was typed.
        self.publisher.prepare.side_effect = ComposerNotReady("waiting for visible composer editor")
        first = self.add_job()
        self.add_job(2)
        await self.service.process(first)
        job = self.store.get(-1001, 1)
        self.assertEqual(job["state"], "pending")
        self.assertGreater(job["next_attempt"], time.time())
        # Message order keeps the later delivery behind the delayed one.
        self.assertEqual(self.store.next_job(-1001)["message_id"], 1)
        self.publisher.submit.assert_not_awaited()
        self.publisher.prepare.side_effect = None
        await self.service.process(self.store.get(-1001, 1))
        self.assertEqual(self.store.get(-1001, 1)["state"], "sent")

    async def test_repeated_not_ready_restarts_browser_and_logs_reason(self):
        # Live: X stayed unready in one window for hours; a reopened window posted.
        self.publisher.prepare.side_effect = ComposerNotReady(
            "X composer/upload did not become ready (checking Post button is unobstructed; TimeoutError: "
            "<div role=\"listbox\"> intercepts pointer events)")
        self.add_job()
        for attempt in range(1, 7):
            with self.assertLogs('forwarder', 'WARNING') as logs:
                await self.service.process(self.store.get(-1001, 1))
            self.assertIn('intercepts pointer events', '\n'.join(logs.output))
            self.assertEqual(self.publisher.request_restart.call_count, attempt // 3)
        self.assertEqual(self.store.get(-1001, 1)['state'], 'pending')
        self.publisher.submit.assert_not_awaited()

    async def test_over_long_text_is_posted_as_a_thread_of_replies(self):
        self.add_job(text=LONG_TEXT)
        self.add_job(2)
        self.publisher.submit.side_effect = ['801', '802', '803', '900']
        with self.assertLogs('forwarder', 'INFO') as logs:
            await self.post_thread()
        calls = self.publisher.prepare.await_args_list
        self.assertEqual(len(calls), 4)
        texts = [call.args[0] for call in calls[:3]]
        self.assertEqual(''.join(texts), LONG_TEXT)
        self.assertTrue(all(weighted_length(text) <= MAX_WEIGHT for text in texts))
        # Each part answers the one before it; only the first stands alone.
        self.assertEqual([call.kwargs for call in calls], [{}, {'reply_to': '801'}, {'reply_to': '802'}, {}])
        self.assertEqual(calls[3].args, ('hello', None))
        self.assertEqual(self.store.get(-1001, 1)['state'], 'sent')
        self.assertEqual(self.store.get(-1001, 1)['tweet_id'], '801')
        self.assertEqual([row['tweet_id'] for row in self.store.thread(self.store.get(-1001, 1))],
                         ['801', '802', '803'])
        self.assertEqual(self.store.get(-1001, 2)['tweet_id'], '900')
        output = '\n'.join(logs.output)
        self.assertIn('thread of 3 parts', output)
        self.assertIn('thread part 3/3 sent', output)

    async def test_thread_part_waits_in_order_and_resets_retry_count(self):
        self.add_job(text=LONG_TEXT)
        self.add_job(2)
        self.publisher.submit.side_effect = ['801']
        await self.service.process(self.store.next_job(-1001))
        job = self.store.get(-1001, 1)
        self.assertEqual((job['state'], job['attempts'], job['next_attempt']), ('pending', 0, 0))
        self.assertIsNone(job['tweet_id'])
        # The rest of the thread goes before the next message.
        self.assertEqual(self.store.next_job(-1001)['message_id'], 1)

    async def test_restart_continues_saved_thread_without_reposting_or_resplitting(self):
        self.add_job(text=LONG_TEXT)
        self.publisher.submit.side_effect = ['801']
        await self.service.process(self.store.next_job(-1001))
        self.store.recover()
        parts = [row['text'] for row in self.store.thread(self.store.get(-1001, 1))]
        self.publisher.prepare.reset_mock()
        self.publisher.submit.side_effect = ['802', '803']
        service = Forwarder(self.publisher, self.telegram, "entity", -1001, self.store)
        with patch('forwarder.split_post', side_effect=AssertionError('plan is saved')):
            while (job := self.store.next_job(-1001)) is not None:
                await service.process(job)
        self.assertEqual([call.args[0] for call in self.publisher.prepare.await_args_list], parts[1:])
        self.assertEqual(self.store.get(-1001, 1)['state'], 'sent')

    async def test_unconfirmed_thread_part_stops_then_mark_sent_continues_with_next_part(self):
        self.add_job(text=LONG_TEXT)
        self.publisher.submit.side_effect = ['801', BrowserAttention('no permalink')]
        await self.service.process(self.store.next_job(-1001))
        with self.assertRaisesRegex(NeedsAttention, 'thread part 2/3'):
            await self.service.process(self.store.next_job(-1001))
        job = self.store.get(-1001, 1)
        self.assertEqual(job['state'], 'uncertain')
        self.assertIn('thread part 2/3', job['last_error'])
        self.assertEqual(self.store.mark_sent(job, '802'), (2, 3))
        self.publisher.submit.side_effect = ['803']
        await self.post_thread()
        self.assertEqual(self.publisher.prepare.await_args.kwargs, {'reply_to': '802'})
        self.assertEqual(self.store.get(-1001, 1)['tweet_id'], '801')
        self.assertEqual(self.store.get(-1001, 1)['state'], 'sent')

    async def test_retry_after_unconfirmed_part_reposts_only_that_part(self):
        self.add_job(text=LONG_TEXT)
        self.publisher.submit.side_effect = ['801', BrowserAttention('no permalink')]
        await self.service.process(self.store.next_job(-1001))
        with self.assertRaises(NeedsAttention):
            await self.service.process(self.store.next_job(-1001))
        self.store.retry(-1001, 1)
        self.publisher.prepare.reset_mock()
        self.publisher.submit.side_effect = ['802', '803']
        await self.post_thread()
        self.assertEqual([call.kwargs for call in self.publisher.prepare.await_args_list],
                         [{'reply_to': '801'}, {'reply_to': '802'}])

    async def test_short_text_is_one_post_without_a_thread(self):
        await self.service.process(self.add_job(text="中" * 140))
        self.assertEqual(self.publisher.prepare.await_args.args, ("中" * 140, None))
        self.assertEqual(self.store.thread(self.store.get(-1001, 1)), [])

    async def test_text_x_still_counts_too_long_is_skipped_without_stopping(self):
        self.publisher.prepare.side_effect = [PostTooLong('X counts the text as too long (-3 characters left)'), None]
        first = self.add_job()
        self.add_job(2)
        with self.assertLogs('forwarder', 'ERROR'):
            await self.service.process(first)
        self.assertEqual(self.store.get(-1001, 1)['state'], 'failed')
        self.assertIn('too long', self.store.get(-1001, 1)['last_error'])
        self.publisher.submit.assert_not_awaited()
        await self.service.process(self.store.next_job(-1001))
        self.assertEqual(self.store.get(-1001, 2)['state'], 'sent')

    async def test_media_download_failure_retries_without_posting(self):
        self.telegram.get_messages = AsyncMock(side_effect=OSError("offline"))
        await self.service.process(self.add_job(media=True))
        self.assertEqual(self.store.get(-1001, 1)["state"], "pending")
        self.publisher.submit.assert_not_called()

    async def test_upload_failure_stops_and_cleans_media(self):
        paths = []
        async def download(file):
            path = Path(file) / "image.jpg"
            path.write_bytes(b"fake")
            paths.append(path)
            return str(path)
        self.telegram.get_messages = AsyncMock(return_value=SimpleNamespace(download_media=download))
        self.publisher.prepare.side_effect = BrowserAttention("upload blocked")
        with self.assertRaises(NeedsAttention):
            await self.service.process(self.add_job(media=True))
        self.assertEqual(self.store.get(-1001, 1)["state"], "failed")
        self.assertFalse(paths[0].exists())
        self.publisher.submit.assert_not_called()

    async def test_deleted_media_is_retained_as_failed(self):
        self.telegram.get_messages = AsyncMock(return_value=None)
        await self.service.process(self.add_job(media=True))
        self.assertEqual(self.store.get(-1001, 1)["state"], "failed")
        self.publisher.submit.assert_not_called()

    async def test_shutdown_finishes_recording_inflight_success(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def post():
            started.set()
            await release.wait()
            return "999"
        self.publisher.submit.side_effect = post
        task = asyncio.create_task(self.service.process(self.add_job()))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        self.assertEqual(self.store.get(-1001, 1)["state"], "sending")
        release.set()
        with suppress(asyncio.CancelledError):
            await task
        self.assertEqual(self.store.get(-1001, 1)["state"], "sent")

    async def test_shutdown_during_prepare_never_clicks_publish(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def prepare(*args):
            started.set()
            await release.wait()
        self.publisher.prepare.side_effect = prepare
        task = asyncio.create_task(self.service.process(self.add_job()))
        await asyncio.wait_for(started.wait(), 2)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with suppress(asyncio.CancelledError):
            await task
        self.assertEqual(self.store.get(-1001, 1)["state"], "pending")
        self.publisher.submit.assert_not_awaited()

    async def test_new_message_with_same_content_is_not_filtered(self):
        await self.service.process(self.add_job(1))
        await self.service.process(self.add_job(2))
        self.assertEqual(self.publisher.submit.call_count, 2)

    async def test_startup_history_baseline_does_not_dump_all_old_messages(self):
        self.telegram.get_messages = AsyncMock(return_value=[message(90)])
        other_service = Forwarder(self.publisher, self.telegram, "new", -1002, self.store)
        await other_service.initialize_history()
        self.assertEqual(self.store.cursor(-1002), 90)
        self.assertEqual(self.store.counts(), {})

    async def test_restart_ingests_offline_history_from_saved_cursor(self):
        self.store.ingest(-1001, message(5))
        async def history(*args, **kwargs):
            self.assertEqual(kwargs["min_id"], 5)
            self.assertTrue(kwargs["reverse"])
            yield message(6)
            yield message(8)
        self.telegram.iter_messages = history
        self.assertEqual(await self.service.sync_history(), 2)
        self.assertEqual(self.store.cursor(-1001), 8)
        self.assertEqual(self.store.counts(), {"pending": 3})

    async def test_live_update_does_not_jump_history_cursor(self):
        await self.service.on_message(message(100))
        self.assertEqual(self.store.cursor(-1001), 0)
        self.assertTrue(self.service.history_wake.is_set())

    async def test_history_resume_after_partial_page_failure(self):
        async def broken_history(*args, **kwargs):
            yield message(1)
            raise ConnectionError("disconnected")
        self.telegram.iter_messages = broken_history
        with self.assertRaises(ConnectionError):
            await self.service.sync_history()
        self.assertEqual(self.store.cursor(-1001), 1)
        self.assertEqual(self.store.counts(), {"pending": 1})

    async def test_invalid_channel_fails_once_and_cleans_up(self):
        config = configparser.ConfigParser()
        config.read_dict({"Settings": {"proxy_mode": "off"},
                          "Telegram": {"Telegram_CHANNEL_USERNAME": "invalid"}})
        telegram = Mock(start=AsyncMock(), connect=AsyncMock(), disconnect=AsyncMock(),
                        get_input_entity=AsyncMock(side_effect=ValueError("invalid channel")))
        with patch("forwarder.read_config", return_value=config), \
             patch("forwarder.resolve_proxy", return_value=None), \
             patch("forwarder.BrowserPublisher", return_value=self.publisher), \
             patch("forwarder.create_telegram", return_value=telegram):
            with self.assertRaisesRegex(ValueError, "invalid channel"):
                await main(self.store)
        telegram.add_event_handler.assert_not_called()
        telegram.get_input_entity.assert_awaited_once()
        telegram.disconnect.assert_awaited_once()

    async def test_background_login_does_not_prompt(self):
        config = configparser.ConfigParser()
        config.read_dict({"Settings": {"proxy_mode": "off"}})
        telegram = Mock(connect=AsyncMock(), disconnect=AsyncMock(),
                        get_me=AsyncMock(return_value=None))
        with patch("forwarder.read_config", return_value=config), \
             patch("forwarder.resolve_proxy", return_value=None), \
             patch("forwarder.BrowserPublisher", return_value=self.publisher), \
             patch("forwarder.create_telegram", return_value=telegram):
            with self.assertRaises(NeedsAttention):
                await main(self.store, non_interactive=True)
        telegram.start.assert_not_called()

    async def test_startup_login_continues_directly_into_normal_workflow(self):
        class Stop(Exception):
            """Ends the test: forwarding itself has no normal end."""
        config = configparser.ConfigParser()
        config.read_dict({'Settings': {}, 'Telegram': {'Telegram_CHANNEL_USERNAME': '-1001'}})
        for background in (False, True):
            telegram = Mock(start=AsyncMock(), connect=AsyncMock(), disconnect=AsyncMock(),
                            get_me=AsyncMock(return_value='me'),
                            get_input_entity=AsyncMock(return_value='entity'),
                            run_until_disconnected=AsyncMock())
            service = Mock(initialize_history=AsyncMock(), run=AsyncMock(side_effect=Stop),
                           watch_history=AsyncMock(), telegram=telegram, entity='entity', unconfirmed=None)
            self.publisher.start.reset_mock()
            with patch('forwarder.read_config', return_value=config), \
                 patch('forwarder.resolve_proxy', return_value=None), \
                 patch('forwarder.create_telegram', return_value=telegram), \
                 patch('forwarder.BrowserPublisher', return_value=self.publisher), \
                 patch('forwarder.utils.get_peer_id', return_value=-1001), \
                 patch('forwarder.Forwarder', return_value=service):
                with self.assertRaises(Stop):
                    await main(self.store, non_interactive=background)
            self.publisher.start.assert_awaited_once_with(allow_login=not background)
            service.initialize_history.assert_awaited_once()
            service.run.assert_awaited_once()
        # Stopping never leaves the dedicated browser behind.
        self.assertEqual(self.publisher.shutdown.await_count, 2)

    async def test_failed_startup_login_never_starts_forwarding(self):
        config = configparser.ConfigParser()
        config.read_dict({'Settings': {}, 'Telegram': {'Telegram_CHANNEL_USERNAME': '-1001'}})
        telegram = Mock(start=AsyncMock(), connect=AsyncMock(), disconnect=AsyncMock(), get_input_entity=AsyncMock())
        self.publisher.start.side_effect = BrowserAttention('login timeout')
        with patch('forwarder.read_config', return_value=config), \
             patch('forwarder.resolve_proxy', return_value=None), \
             patch('forwarder.create_telegram', return_value=telegram), \
             patch('forwarder.BrowserPublisher', return_value=self.publisher), \
             patch('forwarder.utils.get_peer_id', return_value=-1001), \
             patch('forwarder.Forwarder') as service:
            with self.assertRaises(BrowserAttention):
                await main(self.store)
        service.assert_not_called()
        telegram.add_event_handler.assert_not_called()


class SupervisorTests(unittest.TestCase):
    def test_crash_restart_backoff_and_clean_exit(self):
        children = [Mock(wait=Mock(return_value=code)) for code in (1, 1, 0)]
        factory, sleep = Mock(side_effect=children), Mock()
        self.assertEqual(supervise(["test"], popen=factory, sleep=sleep, clock=lambda: 0), 0)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 10])
        self.assertEqual(factory.call_count, 3)

    def test_attention_exit_not_restarted(self):
        factory, sleep = Mock(return_value=Mock(wait=Mock(return_value=2))), Mock()
        self.assertEqual(supervise(["test"], popen=factory, sleep=sleep), 0)
        factory.assert_called_once()
        sleep.assert_not_called()

    def test_interrupt_terminates_hidden_child(self):
        child = Mock(wait=Mock(side_effect=[KeyboardInterrupt, 0]))
        self.assertEqual(supervise(["test"], popen=Mock(return_value=child)), 0)
        child.terminate.assert_called_once()


class ManagementTests(unittest.TestCase):
    def test_status_is_readonly_while_forwarder_holds_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            state.mkdir()
            store = DeliveryStore(state / "deliveries.sqlite3")
            try:
                store.initialize(-1001, 0)
                store.ingest(-1001, message())
                store.update(store.get(-1001, 1), "sending")
                with instance_lock(state / "forwarder.lock"), \
                     patch("forwarder.BASE_DIR", directory), \
                     patch("forwarder.configure_logging"), \
                     patch("sys.argv", ["forwarder.py", "--status"]):
                    self.assertEqual(cli(), 0)
                self.assertEqual(store.get(-1001, 1)["state"], "sending")
            finally:
                store.close()

    def test_mark_sent_and_retry_commands_do_not_publish(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            state.mkdir()
            store = DeliveryStore(state / "deliveries.sqlite3")
            store.initialize(-1001, 0)
            store.ingest(-1001, message())
            store.update(store.get(-1001, 1), "uncertain")
            store.close()
            with patch("forwarder.BASE_DIR", directory), patch("forwarder.configure_logging"), \
                 patch("forwarder.main") as run:
                with patch("sys.argv", ["forwarder.py", "--mark-sent=-1001:1", "--tweet-id=999"]):
                    self.assertEqual(cli(), 0)
                with patch("sys.argv", ["forwarder.py", "--retry=-1001:1"]):
                    self.assertEqual(cli(), 2)
                run.assert_not_called()
            store = DeliveryStore(state / "deliveries.sqlite3")
            try:
                self.assertEqual(store.get(-1001, 1)["tweet_id"], "999")
            finally:
                store.close()

    def test_mark_sent_inside_a_thread_records_that_part_and_keeps_the_rest_queued(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "state"
            state.mkdir()
            store = DeliveryStore(state / "deliveries.sqlite3")
            store.initialize(-1001, 0)
            store.ingest(-1001, message(text=LONG_TEXT))
            job = store.batch_job(store.get(-1001, 1))
            store.plan_thread(job, ["one", "two", "three"])
            store.record_part(job, 0, "801")
            store.update(job, "uncertain")
            store.close()
            with patch("forwarder.BASE_DIR", directory), patch("forwarder.configure_logging"), \
                 patch("forwarder.main") as run, \
                 patch("sys.argv", ["forwarder.py", "--mark-sent=-1001:1", "--tweet-id=802"]):
                with self.assertLogs("forwarder", "INFO") as logs:
                    self.assertEqual(cli(), 0)
                run.assert_not_called()
            self.assertIn("Thread part 2/3", "\n".join(logs.output))
            store = DeliveryStore(state / "deliveries.sqlite3")
            try:
                self.assertEqual(store.get(-1001, 1)["state"], "pending")
                self.assertEqual([row["tweet_id"] for row in store.thread(store.get(-1001, 1))], ["801", "802", None])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
