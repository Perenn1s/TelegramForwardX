"""A Telegram session file that stays quiet inside a cloud-synced program folder.

Telethon's own SQLite session commits about once a minute: every request
re-stamps the cached chats/users and saves the update state. In OneDrive that
means the session file (and a journal created and deleted next to it) changes
all the time, so it uploads constantly while MemeBot runs.

Here Telethon works on an in-memory copy. The file next to MemeBot.exe is
read once at start and written back only when it matters:

* immediately when the login itself changes (new key, data center or takeout);
* when the cached chats/users really change (not just their timestamps), at
  most once an hour and again when Telegram disconnects cleanly.

Update states are not needed: MemeBot runs without catch-up and keeps its own
history cursor. A key-less session is never written over the file, and every
write replaces the whole file atomically, so a crash cannot leave it half-saved.
"""

import hashlib
import logging
import os
from pathlib import Path
import sqlite3
import time

from telethon.sessions import SQLiteSession

log = logging.getLogger(__name__)
EXTENSION = ".session"
ENTITY_SAVE_INTERVAL = 3600
REPLACE_ATTEMPTS = 5


class SyncFriendlySession(SQLiteSession):
    def __init__(self, path, *, clock=time.monotonic):
        path = Path(path)
        self.path = path if path.suffix == EXTENSION else path.with_name(path.name + EXTENSION)
        self.clock = clock
        self._loading = True
        # No session_id: Telethon keeps this session in an in-memory database,
        # which _cursor below fills from the file before Telethon reads it.
        super().__init__()
        self._loading = False
        on_disk = self.path.exists()
        self._saved_login = self._login() if on_disk else None
        self._saved_entities = self._entity_digest() if on_disk else None
        self._saved_at = self.clock()

    def _cursor(self):
        if self._conn is None:
            self._conn = sqlite3.connect(":memory:", check_same_thread=False)
            if self.path.exists():
                # A normal connection lets SQLite roll back a journal left by a
                # crashed older version before the contents are copied.
                source = sqlite3.connect(self.path)
                try:
                    source.backup(self._conn)
                finally:
                    source.close()
        return self._conn.cursor()

    def _login(self):
        key = self._auth_key.key if self._auth_key else b""
        return self._dc_id, self._server_address, self._port, key, self._takeout_id

    def _entity_digest(self):
        digest = hashlib.sha256()
        rows = self._conn.execute("SELECT id, hash, username, phone, name FROM entities ORDER BY id")
        for row in rows:
            digest.update(repr(row).encode("utf-8"))
        return digest.hexdigest()

    def save(self):
        super().save()
        if not self._loading:
            self._write_back(closing=False)

    def close(self):
        # Keep the in-memory database: Telethon may connect again later, and
        # closing it would lose the session. Only the file is brought up to date.
        if self._conn is not None:
            self._conn.commit()
            self._write_back(closing=True)

    def delete(self):
        """After a log-out the saved key is useless, as with Telethon's file."""
        try:
            self.path.unlink(missing_ok=True)
            return True
        except OSError:
            return False

    def _write_back(self, *, closing):
        login = self._login()
        if not login[3]:
            # Telethon clears the key briefly while switching data centers.
            # The previous file still logs in, so it is never replaced by this.
            return False
        entities = self._entity_digest()
        if login != self._saved_login:
            reason = "login changed"
        elif entities != self._saved_entities and (
                closing or self.clock() - self._saved_at >= ENTITY_SAVE_INTERVAL):
            reason = "cached chats changed"
        else:
            return False
        if not self._replace_file():
            return False
        self._saved_login, self._saved_entities, self._saved_at = login, entities, self.clock()
        log.debug("Telegram session file updated (%s).", reason)
        return True

    def _replace_file(self):
        temporary = self.path.with_name(self.path.name + ".saving")
        try:
            temporary.unlink(missing_ok=True)
            target = sqlite3.connect(temporary)
            try:
                self._conn.backup(target)
            finally:
                target.close()
            for attempt in range(REPLACE_ATTEMPTS):
                try:
                    os.replace(temporary, self.path)
                    return True
                except PermissionError:
                    # A sync client or virus scanner can hold the file briefly.
                    if attempt == REPLACE_ATTEMPTS - 1:
                        raise
                    time.sleep(0.2 * (attempt + 1))
        except OSError as error:
            log.warning("Could not update the Telegram session file (%s); keeping the previous one "
                        "and retrying later.", type(error).__name__)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            return False
