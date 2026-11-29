"""Saved repeater logins (My Repeaters).

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import logging
from typing import Optional, List, Dict


from app.storage.connection import ConnectionProvider
from app.storage.secretbox import LABEL_REPEATER_PASSWORD, SecretCodec

logger = logging.getLogger(__name__)


class RepeaterRepository:
    def __init__(self, provider: ConnectionProvider, secrets: Optional[SecretCodec] = None):
        self._provider = provider
        # Stored passwords are sealed at rest (R14); readers get plaintext.
        self._secrets = secrets or SecretCodec()

    def _reveal(self, row):
        row = dict(row)
        if 'password' in row:
            row['password'] = self._secrets.reveal(row['password'], LABEL_REPEATER_PASSWORD)
        return row

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def get_repeaters(self) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM repeaters ORDER BY added_at"
            ).fetchall()
            return [self._reveal(r) for r in rows]

    def get_repeater(self, public_key: str) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM repeaters WHERE public_key = ?", (public_key,)
            ).fetchone()
            return self._reveal(row) if row else None

    def add_repeater(self, public_key: str) -> bool:
        """Add a repeater entry. Returns False if it already exists."""
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO repeaters (public_key) VALUES (?)",
                (public_key,)
            )
            return cursor.rowcount > 0

    def set_repeater_password(self, public_key: str, password: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE repeaters SET password = ? WHERE public_key = ?",
                (self._secrets.seal_input(password, LABEL_REPEATER_PASSWORD), public_key)
            )
            return cursor.rowcount > 0

    def update_repeater_login(self, public_key: str, role: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE repeaters SET last_login_at = datetime('now'), "
                "last_login_role = ? WHERE public_key = ?",
                (role, public_key)
            )
            return cursor.rowcount > 0

    def delete_repeater(self, public_key: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM repeaters WHERE public_key = ?", (public_key,))
            return cursor.rowcount > 0

    def seal_plaintext(self, conn) -> tuple:
        """Seal 2.x plaintext passwords in place. (sealed, unreadable)."""
        sealed = unreadable = 0
        for row in conn.execute("SELECT public_key, password FROM repeaters "
                                "WHERE password IS NOT NULL AND password <> ''").fetchall():
            value = row['password']
            if not self._secrets.readable(value, LABEL_REPEATER_PASSWORD):
                unreadable += 1
                continue
            new = self._secrets.seal(value, LABEL_REPEATER_PASSWORD)
            if new != value:
                conn.execute("UPDATE repeaters SET password = ? WHERE public_key = ?",
                             (new, row['public_key']))
                sealed += 1
        return sealed, unreadable
