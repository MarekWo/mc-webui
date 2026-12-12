"""MQTT brokers of the observer.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import logging
from typing import Optional, List, Dict, Any


from app.storage.connection import ConnectionProvider
from app.storage.secretbox import LABEL_BROKER_PASSWORD, SecretCodec

logger = logging.getLogger(__name__)


class ObserverBrokerRepository:
    def __init__(self, provider: ConnectionProvider, secrets: Optional[SecretCodec] = None):
        self._provider = provider
        # Stored passwords are sealed at rest (R14); readers get plaintext.
        self._secrets = secrets or SecretCodec()

    def _reveal(self, row):
        row = dict(row)
        if 'password' in row:
            row['password'] = self._secrets.reveal(row['password'], LABEL_BROKER_PASSWORD)
        return row

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def create_observer_broker(self, name: str, host: str, port: int = 1883,
                               username: str = '', password: str = '',
                               use_tls: bool = False, tls_verify: bool = True,
                               preset: Optional[str] = None,
                               is_disabled: bool = False) -> int:
        """Insert a new observer broker. Raises sqlite3.IntegrityError on duplicate name."""
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO observer_brokers
                       (name, host, port, username, password, use_tls, tls_verify, preset,
                        is_disabled)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (name, host, port, username, self._secrets.seal_input(password, LABEL_BROKER_PASSWORD),
                 1 if use_tls else 0, 1 if tls_verify else 0, preset or None,
                 1 if is_disabled else 0)
            )
            return cursor.lastrowid

    def list_observer_brokers(self) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM observer_brokers ORDER BY name COLLATE NOCASE"
            ).fetchall()
            return [self._reveal(r) for r in rows]

    def get_observer_broker(self, broker_id: int) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM observer_brokers WHERE id = ?", (broker_id,)
            ).fetchone()
            return self._reveal(row) if row else None

    def update_observer_broker(self, broker_id: int, name: Optional[str] = None,
                               host: Optional[str] = None, port: Optional[int] = None,
                               username: Optional[str] = None, password: Optional[str] = None,
                               use_tls: Optional[bool] = None,
                               tls_verify: Optional[bool] = None,
                               is_disabled: Optional[bool] = None,
                               preset: Optional[str] = None) -> bool:
        """Update fields on an observer broker. Pass None to leave a field unchanged.

        ``preset=''`` turns a preset broker back into a typed-in one (NULL).
        """
        sets = []
        params: List[Any] = []
        if preset is not None:
            sets.append("preset = ?")
            params.append(preset or None)
        if password is not None:
            password = self._secrets.seal_input(password, LABEL_BROKER_PASSWORD)
        for column, value in (("name", name), ("host", host), ("port", port),
                              ("username", username), ("password", password)):
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(value)
        for column, value in (("use_tls", use_tls), ("tls_verify", tls_verify),
                              ("is_disabled", is_disabled)):
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(1 if value else 0)
        if not sets:
            return False
        sets.append("updated_at = datetime('now')")
        params.append(broker_id)
        with self._connect() as conn:
            cursor = conn.execute(
                f"UPDATE observer_brokers SET {', '.join(sets)} WHERE id = ?",
                params
            )
            return cursor.rowcount > 0

    def delete_observer_broker(self, broker_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM observer_brokers WHERE id = ?", (broker_id,))
            return cursor.rowcount > 0

    def seal_plaintext(self, conn) -> tuple:
        """Seal 2.x plaintext passwords in place. (sealed, unreadable)."""
        sealed = unreadable = 0
        for row in conn.execute("SELECT id, password FROM observer_brokers "
                                "WHERE password IS NOT NULL AND password <> ''").fetchall():
            value = row['password']
            if not self._secrets.readable(value, LABEL_BROKER_PASSWORD):
                unreadable += 1
                continue
            new = self._secrets.seal(value, LABEL_BROKER_PASSWORD)
            if new != value:
                conn.execute("UPDATE observer_brokers SET password = ? WHERE id = ?",
                             (new, row['id']))
                sealed += 1
        return sealed, unreadable
