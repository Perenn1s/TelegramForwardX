import _local_dir  # noqa: F401  (isolates local data; must stay first)
"""The Telegram session file in the program folder changes only when it matters."""

import configparser
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from telethon.crypto import AuthKey
from telethon.sessions import SQLiteSession

import load_Api_x
from telegram_session import ENTITY_SAVE_INTERVAL, SyncFriendlySession

KEY = AuthKey(b"k" * 256)
NEW_KEY = AuthKey(b"n" * 256)


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def add_entity(session, entity_id, name, stamp=None):
    # What Telethon's process_entities does: insert or replace, re-stamped.
    session._cursor().execute("insert or replace into entities values (?,?,?,?,?,?)",
                              (entity_id, 77, None, None, name, stamp or int(time.time())))


class SessionFileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.path = self.folder / "meme_bot_session.session"
        # A session written by plain Telethon, as the program folder holds today.
        original = SQLiteSession(str(self.folder / "meme_bot_session"))
        original.set_dc(2, "149.154.167.51", 443)
        original.auth_key = KEY
        add_entity(original, -1001457727552, "channel", stamp=1)
        original.save()
        original.close()
        self.clock = FakeClock()

    def snapshot(self):
        return self.path.read_bytes(), self.path.stat().st_mtime_ns

    def stored_key(self):
        db = sqlite3.connect(self.path)
        try:
            return db.execute("select auth_key from sessions").fetchone()[0]
        finally:
            db.close()  # An open handle would block the atomic replace on Windows.

    def open(self):
        return SyncFriendlySession(self.path, clock=self.clock)

    def assert_no_side_files(self):
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["meme_bot_session.session"])

    def test_reads_saved_login(self):
        session = self.open()
        self.assertEqual((session.dc_id, session.server_address, session.port), (2, "149.154.167.51", 443))
        self.assertEqual(session.auth_key.key, KEY.key)
        self.assertEqual(session.get_input_entity(-1001457727552).channel_id, 1457727552)

    def test_routine_restamping_and_update_state_never_touch_the_file(self):
        before = self.snapshot()
        session = self.open()
        for _ in range(5):
            # Every request result re-stamps known chats; Telethon saves each minute.
            add_entity(session, -1001457727552, "channel")
            session.auth_key = KEY  # Telethon re-assigns the same key on each connect.
            session.save()
            self.clock.now += ENTITY_SAVE_INTERVAL
        session.close()
        self.assertEqual(self.snapshot(), before)
        self.assert_no_side_files()

    def test_new_chats_are_saved_hourly_and_on_clean_disconnect(self):
        session = self.open()
        before = self.snapshot()
        add_entity(session, 42, "new user")
        session.save()
        self.assertEqual(self.snapshot(), before)
        self.clock.now += ENTITY_SAVE_INTERVAL
        session.save()
        self.assertNotEqual(self.snapshot(), before)

        before = self.snapshot()
        add_entity(session, 43, "another user")
        session.close()
        self.assertNotEqual(self.snapshot(), before)
        self.assert_no_side_files()
        reopened = SyncFriendlySession(self.path)
        self.assertEqual(reopened._cursor().execute("select count(*) from entities").fetchone()[0], 3)

    def test_new_login_is_written_at_once_and_survives_restart(self):
        session = self.open()
        session.auth_key = NEW_KEY
        session.save()
        self.assertEqual(self.stored_key(), NEW_KEY.key)
        self.assertEqual(SyncFriendlySession(self.path).auth_key.key, NEW_KEY.key)
        self.assert_no_side_files()

    def test_cleared_key_during_dc_switch_never_replaces_working_file(self):
        session = self.open()
        session.set_dc(4, "149.154.167.91", 443)
        session.auth_key = None
        session.save()
        session.close()
        self.assertEqual(self.stored_key(), KEY.key)

    def test_session_stays_usable_after_disconnect(self):
        session = self.open()
        session.close()
        self.assertEqual(session.auth_key.key, KEY.key)
        session.auth_key = NEW_KEY
        session.save()
        self.assertEqual(self.stored_key(), NEW_KEY.key)

    def test_first_login_creates_file_only_once_a_key_exists(self):
        self.path.unlink()
        session = self.open()
        session.set_dc(2, "149.154.167.51", 443)
        session.save()
        self.assertFalse(self.path.exists())
        session.auth_key = KEY
        session.save()
        self.assertEqual(self.stored_key(), KEY.key)

    def test_locked_file_keeps_old_copy_and_retries_on_next_save(self):
        session = self.open()
        session.auth_key = NEW_KEY
        with patch("telegram_session.os.replace", side_effect=PermissionError), \
             patch("telegram_session.time.sleep"), self.assertLogs("telegram_session", "WARNING"):
            session.save()
        self.assertEqual(self.stored_key(), KEY.key)
        self.assert_no_side_files()
        session.save()
        self.assertEqual(self.stored_key(), NEW_KEY.key)

    def test_journal_left_by_crashed_telethon_is_rolled_back_on_load(self):
        # Simulate Telethon killed mid-commit: a hot journal next to the file.
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA journal_mode=DELETE")
        db.execute("BEGIN")
        db.execute("update sessions set auth_key=?", (b"garbage",))
        hot = self.path.with_name(self.path.name + "-journal")
        db.execute("PRAGMA cache_size=1")
        db.execute("insert into entities select id + 1000000, hash, username, phone, name, date "
                   "from entities")  # Forces pages, and the journal, to disk.
        self.assertTrue(hot.exists())
        copy = self.folder / "copy"
        copy.mkdir()
        for name in (self.path.name, hot.name):
            (copy / name).write_bytes((self.folder / name).read_bytes())
        db.rollback()
        db.close()
        recovered = SyncFriendlySession(copy / self.path.name)
        self.assertEqual(recovered.auth_key.key, KEY.key)

    def test_forwarder_client_uses_quiet_session_without_writing(self):
        config = configparser.ConfigParser()
        config.read_dict({"Telegram": {"Telegram_API_ID": "123", "Telegram_API_HASH": "fake"}})
        before = self.snapshot()
        with patch("load_Api_x.BASE_DIR", str(self.folder)):
            client = load_Api_x.create_telegram(config)
        self.assertIsInstance(client.session, SyncFriendlySession)
        self.assertEqual(client.session.auth_key.key, KEY.key)
        self.assertEqual(self.snapshot(), before)


if __name__ == "__main__":
    unittest.main()
