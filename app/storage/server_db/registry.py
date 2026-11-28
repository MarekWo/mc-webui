"""Which radios this server has served and which per-radio file holds each."""

import time
from typing import Dict, List, Optional

from app.storage.connection import ConnectionProvider


class RadioRegistryRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _write(self, fn, *args):
        writer = self._provider.writer
        return writer.call(fn, *args) if writer is not None else fn(*args)

    def record_connected(self, public_key: str, db_file: str, name: Optional[str] = None,
                         at: Optional[int] = None) -> None:
        """Insert or refresh a radio; its file name follows the latest switch."""
        return self._write(self._record_connected, public_key, db_file, name, at)

    def _record_connected(self, public_key, db_file, name, at):
        now = int(at if at is not None else time.time())
        public_key = public_key.lower()
        with self._provider.transaction() as conn:
            # A file name belongs to one radio: drop a stale claim on it first.
            conn.execute("DELETE FROM radios WHERE db_file = ? AND public_key <> ?",
                         (db_file, public_key))
            conn.execute(
                """INSERT INTO radios (public_key, db_file, name, first_seen_at, last_connected_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(public_key) DO UPDATE SET
                       db_file = excluded.db_file,
                       name = COALESCE(excluded.name, radios.name),
                       last_connected_at = excluded.last_connected_at""",
                (public_key, db_file, name, now, now))
            conn.execute(
                """INSERT INTO server_meta (key, value) VALUES ('current_radio', ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (public_key,))

    def current(self) -> Optional[Dict]:
        """The radio that connected last (set by record_connected only)."""
        with self._provider.transaction() as conn:
            row = conn.execute(
                """SELECT r.* FROM radios r JOIN server_meta m
                   ON m.key = 'current_radio' AND m.value = r.public_key""").fetchone()
            return dict(row) if row else None

    def register_seen(self, public_key: str, db_file: str, name: Optional[str] = None,
                      seen_at: Optional[int] = None) -> None:
        """Backfill a radio found on disk without touching an existing row."""
        return self._write(self._register_seen, public_key, db_file, name, seen_at)

    def _register_seen(self, public_key, db_file, name, seen_at):
        at = int(seen_at if seen_at is not None else time.time())
        with self._provider.transaction() as conn:
            conn.execute(
                """INSERT OR IGNORE INTO radios
                   (public_key, db_file, name, first_seen_at, last_connected_at)
                   VALUES (?, ?, ?, ?, ?)""",
                (public_key.lower(), db_file, name, at, at))

    def get(self, public_key: str) -> Optional[Dict]:
        with self._provider.transaction() as conn:
            row = conn.execute("SELECT * FROM radios WHERE public_key = ?",
                               (public_key.lower(),)).fetchone()
            return dict(row) if row else None

    def list(self) -> List[Dict]:
        with self._provider.transaction() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM radios ORDER BY last_connected_at DESC")]
