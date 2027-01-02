"""Durable Telegram-to-X forwarding with restart recovery."""

import argparse
import asyncio
import configparser
import logging
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from contextlib import suppress

import requests
from telethon import events, utils
from telethon.errors import FloodWaitError, ServerError, TimedOutError

from delivery_store import AlreadyRunning, DeliveryStore, data_directory, instance_lock
from local_storage import (MEDIA_PREFIX, clean_stale_media, clean_stale_runtimes, media_temp_dir,
                           runtime_lock, storage_report)
from load_Api_x import BASE_DIR, create_telegram, read_config
from browser_publisher import (BrowserPublisher, BrowserSettings, BrowserAttention, BrowserUnavailable,
                               ComposerNotReady, PostLimitReached, PostTooLong)
from post_text import split_post
from proxy_settings import resolve_proxy
from runtime_logging import configure_logging

log = logging.getLogger(__name__)
# X does not say when its daily limit resets; the queue waits in order.
POST_LIMIT_RETRY_SECONDS = 3600
# After this many not-ready attempts in a row, retry in a fresh browser.
RESTART_BROWSER_EVERY = 3
# The browser is closed whenever the next attempt is further away than this.
BROWSER_IDLE_SECONDS = 30
# The network, the proxy or Telegram itself has a problem that passes by itself.
TELEGRAM_DOWN = (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError,
                 FloodWaitError, ServerError, TimedOutError)
# A dead proxy or tunnel can accept a connection and never answer. Connecting
# itself takes up to a minute, including Telethon's own retries.
CONNECT_TIMEOUT_SECONDS = 180
# While Telegram is out of reach, pause at most this long between attempts.
OFFLINE_RETRY_SECONDS = 60
# A long outage is logged this often: the log may be in a cloud-synced folder.
OFFLINE_REPORT_SECONDS = 1800
# After a connection that lasted this long, the pauses start short again.
STABLE_SECONDS = 60


class NeedsAttention(RuntimeError):
    """Exit code 2 stops automatic restarts until configuration is fixed."""


def failure_delay(error, failures, now=None):
    if isinstance(error, FloodWaitError):
        return max(1, error.seconds)
    return min(300, 5 * 2 ** min(max(failures - 1, 0), 6))


async def wait_signal(signal, timeout):
    with suppress(asyncio.TimeoutError):
        await asyncio.wait_for(signal.wait(), timeout=max(0.05, timeout))


class Outage:
    """Paces reconnecting to Telegram and logs an outage, not every attempt."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.failures = 0
        self.connected = self.since = self.reported = None

    def failed(self, error):
        """Note a lost connection or a failed attempt; returns the pause before the next."""
        now = self.clock()
        if self.connected is not None and now - self.connected >= STABLE_SECONDS:
            self.failures = 0
        self.connected = None
        self.failures += 1
        if self.since is None:
            self.since = self.reported = now
            log.warning("Telegram cannot be reached (%s: %s). MemeBot keeps running, reconnects by itself and then "
                        "catches up on the messages posted meanwhile.", type(error).__name__, error)
        elif now - self.reported >= OFFLINE_REPORT_SECONDS:
            self.reported = now
            log.warning("Telegram still cannot be reached after %.0f min (%s); still trying.",
                        (now - self.since) / 60, type(error).__name__)
        self.telethon_warnings(False)
        if isinstance(error, FloodWaitError):
            return failure_delay(error, self.failures)
        return min(OFFLINE_RETRY_SECONDS, failure_delay(error, self.failures))

    def restored(self):
        self.connected = self.clock()
        if self.since is not None:
            log.info("Telegram reconnected after %.0f min; catching up from the saved position.",
                     (self.connected - self.since) / 60)
            self.since = None
        self.telethon_warnings(True)

    @staticmethod
    def telethon_warnings(shown):
        # Telethon warns about every single attempt: one line per 15 seconds.
        logging.getLogger("telethon.network").setLevel(logging.NOTSET if shown else logging.ERROR)


class Forwarder:
    def __init__(self, publisher, telegram, entity, channel_id, store):
        self.publisher = publisher
        self.telegram, self.entity = telegram, entity
        self.channel_id, self.store = channel_id, store
        self.wake = asyncio.Event()
        self.history_wake = asyncio.Event()
        # Startup opened the browser to verify the login; it is closed again
        # as soon as nothing is due.
        self.browser_in_use = True
        # Set when a post interrupted by a lost connection ended unconfirmed.
        self.unconfirmed = None

    async def on_message(self, event):
        # History ingestion alone owns the durable cursor. An out-of-order live
        # update must never jump over an older message that has not been saved.
        self.history_wake.set()

    async def initialize_history(self):
        if self.store.cursor(self.channel_id) is None:
            latest = await self.telegram.get_messages(self.entity, limit=1)
            baseline = latest[0].id if latest else 0
            self.store.initialize(self.channel_id, baseline)
            log.info("First run: channel %s starts after message %s; old history is not posted.",
                     self.channel_id, baseline)

    async def sync_history(self):
        cursor = self.store.cursor(self.channel_id)
        if cursor is None:
            raise RuntimeError("History cursor has not been initialized")
        count = 0
        async for message in self.telegram.iter_messages(
                self.entity, min_id=cursor, reverse=True, limit=200):
            self.store.ingest(self.channel_id, message)
            self.wake.set()
            count += 1
        if count < 200:
            self.store.finalize_albums(self.channel_id)
            self.wake.set()
        return count

    async def watch_history(self):
        while True:
            self.history_wake.clear()
            try:
                count = await self.sync_history()
            except FloodWaitError as error:
                log.warning("Telegram history is rate limited; waiting %ss.", error.seconds)
                await asyncio.sleep(max(1, error.seconds))
                continue
            if count == 200:
                await asyncio.sleep(0)
                continue
            # Periodic reconciliation also covers missed events/reconnections.
            await wait_signal(self.history_wake, 30)

    def record_failure(self, job, error, *, publishing=False):
        key = f"{job['channel_id']}:{job['message_id']}"
        if 'thread_part' in job.keys():
            key += f" (thread part {job['thread_part']})"
        if isinstance(error, PostLimitReached):
            # Confirmed unpublished, even after the click. The queue is served
            # in message order, so this deadline pauses all later deliveries.
            self.store.update(job, 'pending', error=error, next_attempt=time.time() + POST_LIMIT_RETRY_SECONDS)
            log.warning('Delivery %s not published: X daily post limit reached. Queue paused; retrying in %s minutes.',
                        key, POST_LIMIT_RETRY_SECONDS // 60)
            return
        if publishing:
            # Any failure after entering submit may have followed a successful
            # click, including a lost browser connection or an unrecognized UI.
            part = f" (thread part {job['thread_part']}; earlier parts are saved)" if 'thread_part' in job.keys() else ""
            self.store.update(job, "uncertain", error=f"Browser publish result unconfirmed{part}; check X before retry")
            raise NeedsAttention(f"Delivery {key}: browser publish result is uncertain. "
                                 "Check X before --retry; forwarding stopped to prevent duplicates.") from error
        if isinstance(error, BrowserUnavailable):
            delay = failure_delay(error, job['attempts'] + 1)
            self.store.update(job, 'pending', error=error, next_attempt=time.time() + delay)
            log.warning('Delivery %s saved: the browser or X became unreachable before publishing. Retrying in %ss. %s',
                        key, delay, error)
            return
        if isinstance(error, ComposerNotReady):
            # X loaded too slowly (e.g. right after launch); nothing was typed
            # or clicked, so retrying later cannot duplicate a post.
            attempt = job['attempts'] + 1
            delay = failure_delay(error, attempt)
            self.store.update(job, 'pending', error=error, next_attempt=time.time() + delay)
            log.warning('Delivery %s saved: X was not ready before posting (nothing was posted). '
                        'Retrying in %ss. %s', key, delay, error)
            if attempt % RESTART_BROWSER_EVERY == 0:
                self.publisher.request_restart()
            return
        if isinstance(error, PostTooLong):
            # Text is split to fit before posting, so X disagreeing with the
            # count is unexpected. Retrying cannot help; later posts go on.
            self.store.update(job, "failed", error=error)
            log.error("Delivery %s skipped: %s Later deliveries continue; see --status.", key, error)
            return
        if isinstance(error, BrowserAttention):
            self.store.update(job, "failed", error=error)
            raise NeedsAttention(f"Delivery {key}: before publish click: {error}") from error
        if isinstance(error, (requests.RequestException, *TELEGRAM_DOWN)):
            delay = failure_delay(error, job["attempts"] + 1)
            self.store.update(job, "pending", error=error, next_attempt=time.time() + delay)
            log.warning("Delivery %s failed (%s); saved for retry in %.0fs",
                        key, type(error).__name__, delay)
        else:
            self.store.update(job, "failed", error=error)
            log.error("Delivery %s needs manual correction/retry: %s", key, error)

    async def publish(self, job, part=None):
        self.store.update(job, "sending")
        try:
            tweet_id = await self.publisher.submit()
            if not isinstance(tweet_id, str) or not tweet_id.isdigit():
                raise ValueError("Browser returned no valid X post ID")
        except (BrowserUnavailable, ComposerNotReady) as error:
            # Emitted only by submit's account check, before invoking click.
            self.record_failure(job, error)
            return
        except Exception as error:
            self.record_failure(job, error, publishing=True)
            return
        # A journal failure leaves 'sending' for conservative crash recovery.
        if part is None:
            self.store.update(job, "sent", tweet_id=tweet_id)
            log.info("Delivery %s:%s sent as X post https://x.com/i/status/%s",
                     job["channel_id"], job["message_id"], tweet_id)
            return
        posted, total = self.store.record_part(job, part, tweet_id)
        log.info("Delivery %s:%s thread part %s/%s sent as X post https://x.com/i/status/%s%s",
                 job["channel_id"], job["message_id"], posted, total, tweet_id,
                 "" if posted == total else "; the next part follows")

    async def process(self, job):
        album = self.store.members(job)
        members = self.store.batch(job)
        if (any(row['state'] not in ('pending', 'sent') for row in album)
                or any(row['state'] != 'pending' for row in members)):
            raise NeedsAttention('Album contains previously sent or unresolved media; review before retrying')
        reply_to = None
        if members[0]['message_id'] != album[0]['message_id']:
            preceding = [row for row in album if row['message_id'] < members[0]['message_id']]
            if any(row['state'] != 'sent' or not row['tweet_id'] for row in preceding):
                raise NeedsAttention('Earlier album batches must be confirmed before sending replies')
            reply_to = album[0]['tweet_id']
        job = dict(job, member_ids=tuple(row['message_id'] for row in members))
        text = '' if reply_to else '\n\n'.join(row['text'] for row in album if row['text'])
        part = None
        if not reply_to:
            # Too long for one post: a thread, one part per pass, each its own
            # single publish click. Media goes with the first part.
            thread = self.store.thread(job)
            if not thread and len(parts := split_post(text)) > 1:
                thread = self.store.plan_thread(job, parts)
                log.info("Delivery %s:%s is too long for one X post; it is posted as a thread of %s parts.",
                         job["channel_id"], job["message_id"], len(parts))
            if thread:
                waiting = [row for row in thread if not row['tweet_id']]
                if not waiting:
                    self.store.record_part(job, thread[-1]['part'], thread[-1]['tweet_id'])
                    return
                part = waiting[0]['part']
                text = waiting[0]['text']
                reply_to = thread[part - 1]['tweet_id'] if part else None
                job['thread_part'] = f"{part + 1}/{len(thread)}"
        self.browser_in_use = True
        self.store.update(job, "processing", attempt=True)
        try:
            # Media stays on this computer, never in the (maybe cloud-synced) program folder.
            with tempfile.TemporaryDirectory(prefix=MEDIA_PREFIX, dir=media_temp_dir()) as directory:
                media = [row for row in members if row['media_kind']] if not part else []
                paths = []
                for member in media:
                    message = await self.telegram.get_messages(self.entity, ids=member['message_id'])
                    if message is None:
                        raise ValueError("Telegram source media was deleted or is inaccessible")
                    # Separate folders prevent repeated Telegram filenames from overwriting each other.
                    folder = Path(directory) / str(member['message_id'])
                    folder.mkdir()
                    path = await message.download_media(file=str(folder) + "/")
                    if not path:
                        raise ValueError("Telegram media download returned no file")
                    paths.append(path)
                attachments = paths if len(paths) > 1 else paths[0] if paths else None
                # Playwright operations must finish before shutdown closes the
                # browser or removes an attached media file.
                options = {'reply_to': reply_to} if reply_to else {}
                preparing = asyncio.create_task(self.publisher.prepare(text, attachments, **options))
                try:
                    await asyncio.shield(preparing)
                except asyncio.CancelledError:
                    with suppress(Exception):
                        await preparing
                    raise
                sending = asyncio.create_task(self.publish(job, part))
                try:
                    await asyncio.shield(sending)
                except asyncio.CancelledError:
                    # Finish recording the outcome before closing SQLite.
                    try:
                        await sending
                    except NeedsAttention as unconfirmed:
                        self.unconfirmed = unconfirmed
                    raise
        except (NeedsAttention, sqlite3.Error):
            raise
        except asyncio.CancelledError:
            if self.store.get(job["channel_id"], job["message_id"])["state"] == "processing":
                self.store.update(job, "pending")
            raise
        except Exception as error:
            state = self.store.get(job["channel_id"], job["message_id"])["state"]
            if state == "processing":
                self.record_failure(job, error)
            elif state == "sending":
                self.record_failure(job, error, publishing=True)
            else:
                # Cleanup can fail after X succeeded. Never change a recorded
                # outcome back to pending merely because deleting a file failed.
                log.error("Delivery %s:%s cleanup failed; keeping state %s: %s",
                          job["channel_id"], job["message_id"], state, error)

    async def run(self):
        while True:
            self.wake.clear()
            job = self.store.next_job(self.channel_id)
            if job is None:
                # An album still collecting its media is sent within seconds.
                if not self.store.has_pending(self.channel_id):
                    await self.release_browser()
                await wait_signal(self.wake, 30)
            elif job["next_attempt"] > time.time():
                delay = job["next_attempt"] - time.time()
                if delay > BROWSER_IDLE_SECONDS:
                    await self.release_browser()
                await wait_signal(self.wake, min(30, delay))
            else:
                await self.process(job)

    async def release_browser(self):
        """Close the browser once per idle period; the next delivery reopens it."""
        if self.browser_in_use:
            self.browser_in_use = False
            await self.publisher.close_idle()


async def open_channel(telegram, config, *, ask_login):
    """Connect, check the login and look up the channel."""
    await asyncio.wait_for(telegram.connect(), CONNECT_TIMEOUT_SECONDS)
    if ask_login:
        await telegram.start()  # May wait for a person to type the login code.
    # Not is_user_authorized(): it also says no when Telegram merely has
    # trouble answering, and nobody may be there to restart MemeBot.
    elif await asyncio.wait_for(telegram.get_me(), CONNECT_TIMEOUT_SECONDS) is None:
        raise NeedsAttention("Telegram login required. Run MemeBot.exe --login (or python load_Api_x.py) first.")
    channel = config.get("Telegram", "Telegram_CHANNEL_USERNAME").strip()
    if channel.lstrip("-").isdigit():
        channel = int(channel)
    entity = await asyncio.wait_for(telegram.get_input_entity(channel), CONNECT_TIMEOUT_SECONDS)
    return entity, utils.get_peer_id(entity)


async def open_browser_at_startup(publisher, allow_login):
    failures = 0
    while True:
        try:
            return await publisher.start(allow_login=allow_login)
        except BrowserUnavailable as error:
            failures += 1
            delay = failure_delay(error, failures)
            log.warning('Browser or X unreachable during startup; retrying in %ss. %s', delay, error)
            await publisher.close()
            await asyncio.sleep(delay)


async def forward(service, outage):
    """Forward until the connection to Telegram ends and return what ended it.

    Anything else that stops forwarding is raised: it does not pass by itself.
    """
    telegram = service.telegram
    try:
        await service.initialize_history()
    except TELEGRAM_DOWN as error:
        return error
    outage.restored()
    log.info("Listening to channel %s; saved deliveries: %s", service.channel_id, service.store.counts())
    telegram.add_event_handler(service.on_message, events.NewMessage(chats=service.entity))
    sending = asyncio.create_task(service.run())
    receiving = [asyncio.create_task(service.watch_history()),
                 asyncio.create_task(telegram.run_until_disconnected())]
    try:
        await asyncio.wait([sending, *receiving], return_when=asyncio.FIRST_COMPLETED)
    finally:
        telegram.remove_event_handler(service.on_message)
        for task in (sending, *receiving):
            task.cancel()
        # A post being sent right now is finished and recorded first.
        results = await asyncio.gather(sending, *receiving, return_exceptions=True)
    errors = [error for error in results if isinstance(error, Exception)]  # Not the cancellations.
    if service.unconfirmed:
        raise service.unconfirmed
    for error in errors:
        if error is results[0] or not isinstance(error, TELEGRAM_DOWN):
            raise error
    return errors[0] if errors else ConnectionError("Telegram closed the connection")


async def main(store, non_interactive=False):
    config = read_config()
    proxy = await asyncio.to_thread(resolve_proxy, config["Settings"])
    publisher = BrowserPublisher(BASE_DIR, BrowserSettings.from_config(config), proxy)
    outage = Outage()
    session = None
    logged_in = browser_checked = False
    try:
        while True:
            # Telethon gives up for good after a few minutes offline, so every
            # connection gets a new client, as a restart would. The session
            # stays in memory: a login never depends on reading the file again.
            telegram = create_telegram(config, proxy, session)
            session = telegram.session
            try:
                try:
                    entity, channel_id = await open_channel(
                        telegram, config, ask_login=not (non_interactive or logged_in))
                except TELEGRAM_DOWN as error:
                    lost = error
                else:
                    logged_in = True
                    if not browser_checked:
                        await open_browser_at_startup(publisher, allow_login=not non_interactive)
                        browser_checked = True
                    lost = await forward(Forwarder(publisher, telegram, entity, channel_id, store), outage)
            finally:
                await telegram.disconnect()
            # Nothing is sent while offline; the next delivery reopens it.
            await publisher.shutdown()
            await asyncio.sleep(outage.failed(lost))
    finally:
        outage.telethon_warnings(True)
        await publisher.shutdown()


def current_settings():
    try:
        return BrowserSettings.from_config(read_config())
    except Exception:
        return None


def delivery_key(value):
    try:
        channel, message = map(int, value.split(":"))
        if not channel or message <= 0:
            raise ValueError()
        return channel, message
    except ValueError as error:
        raise argparse.ArgumentTypeError("Use CHANNEL_ID:MESSAGE_ID, e.g. -1001234567890:42") from error


def cli():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--status", action="store_true", help="Show saved counts and tasks needing attention")
    action.add_argument("--retry", type=delivery_key, help="Requeue a task after checking/correcting it")
    action.add_argument("--mark-sent", type=delivery_key, help="Resolve an uncertain task already posted to X")
    parser.add_argument("--tweet-id", help="X post ID, required with --mark-sent")
    parser.add_argument("--non-interactive", action="store_true")
    args = parser.parse_args()
    if args.mark_sent and not (args.tweet_id and args.tweet_id.isdigit()):
        parser.error("--mark-sent requires a numeric --tweet-id")
    state = data_directory(BASE_DIR)
    management = args.status or args.retry or args.mark_sent
    configure_logging(log_file=None if management else str(state / "forwarder.log"))
    try:
        if args.status:
            for line in storage_report(BASE_DIR, current_settings()):
                log.info("Storage: %s", line)
            if not (state / "deliveries.sqlite3").exists():
                log.info("No saved deliveries yet. Start the forwarder to initialize its history cursor.")
                return 0
            store = DeliveryStore(state / "deliveries.sqlite3", read_only=True)
            try:
                log.info("Saved deliveries: %s", store.counts())
                for job in store.attention():
                    # Each task must remain visible; the flood filter groups
                    # equal format strings and would otherwise hide task #2.
                    log.warning(f"{job['channel_id']}:{job['message_id']} {job['state']} "
                                f"attempts={job['attempts']} error={job['last_error']}")
            finally:
                store.close()
            return 0
        with instance_lock(state / "forwarder.lock"):
            store = DeliveryStore(state / "deliveries.sqlite3")
            try:
                store.recover()
                if args.retry:
                    store.retry(*args.retry)
                    log.info("Delivery queued for next run: %s:%s", *args.retry)
                elif args.mark_sent:
                    job = store.get(*args.mark_sent)
                    if job is None or job["state"] != "uncertain":
                        raise ValueError("--mark-sent requires an uncertain delivery")
                    if any(row['state'] != 'uncertain' for row in store.batch(job)):
                        raise ValueError('All batch members must be uncertain before --mark-sent')
                    progress = store.mark_sent(job, args.tweet_id)
                    if progress and progress[0] < progress[1]:
                        log.info("Thread part %s/%s of %s:%s recorded as sent; the next part is posted on the next run.",
                                 *progress, *args.mark_sent)
                    else:
                        log.info("Delivery recorded as sent: %s:%s", *args.mark_sent)
                else:
                    with runtime_lock():
                        # Under both locks no post is being prepared, so any
                        # media folder found now was left by a forced stop.
                        try:
                            clean_stale_media(BASE_DIR)
                            clean_stale_runtimes()
                        except OSError as error:  # Housekeeping never blocks forwarding.
                            log.warning("Skipped cleanup of leftover files (%s).", error)
                        for line in storage_report(BASE_DIR, current_settings()):
                            log.info("Storage: %s", line)
                        asyncio.run(main(store, args.non_interactive))
            finally:
                store.close()
        return 0
    except KeyboardInterrupt:
        log.info("Stopped; pending deliveries remain on disk.")
        return 0
    except (NeedsAttention, BrowserAttention, AlreadyRunning, ValueError, configparser.Error, KeyError, sqlite3.Error) as exc:
        log.error("Forwarder needs attention (%s): %s", type(exc).__name__, exc)
        return 2
    except Exception as exc:
        log.error("Forwarder stopped (%s): %s", type(exc).__name__, exc)
        return 1


if __name__ == "__main__":
    sys.exit(cli())
