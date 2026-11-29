"""Room server settings (stage 3, R18): saved password, auto-login, viewers.

Repository of the per-radio database (table ``rooms``, migration 0002). A row
exists only for a room the owner configured; every write creates it on demand.
The password is sealed at rest (R14) and never leaves through the row
readers: they report ``has_password`` instead, and get_room_password() is for
the server's own login only.
"""

import logging
import re
from typing import Dict, List, Optional

from app.domain.rooms import VIEWER_MODES
from app.storage.connection import ConnectionProvider
from app.storage.secretbox import LABEL_ROOM_PASSWORD, SecretCodec

logger = logging.getLogger(__name__)

_KEY_RE = re.compile(r'^[0-9a-f]{64}$')
_COLUMNS = ('public_key', 'auto_login', 'viewers', 'muted', 'last_login_at',
            'last_login_role', 'last_login_server_ts', 'created_at')


def room_key(public_key) -> str:
    """Lowercase 64-hex key, or ValueError."""
    key = (public_key or '').lower() if isinstance(public_key, str) else ''
    if not _KEY_RE.match(key):
        raise ValueError('room public key must be 64 hex characters')
    return key


class RoomRepository:
    def __init__(self, provider: ConnectionProvider, secrets: Optional[SecretCodec] = None):
        self._provider = provider
        self._secrets = secrets or SecretCodec()

    def _connect(self):
        return self._provider.transaction()

    @staticmethod
    def _row(row) -> Dict:
        out = {c: row[c] for c in _COLUMNS}
        out['auto_login'] = bool(out['auto_login'])
        out['muted'] = bool(out['muted'])
        out['has_password'] = bool(row['password'])
        return out

    @staticmethod
    def _ensure(conn, key):
        conn.execute("INSERT OR IGNORE INTO rooms (public_key) VALUES (?)", (key,))

    def get_rooms(self) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM rooms ORDER BY created_at, public_key").fetchall()
            return [self._row(r) for r in rows]

    def get_room(self, public_key: str) -> Optional[Dict]:
        key = room_key(public_key)
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM rooms WHERE public_key = ?", (key,)).fetchone()
            return self._row(row) if row else None

    def save_room_settings(self, public_key: str, auto_login: Optional[bool] = None,
                           viewers: Optional[str] = None, muted: Optional[bool] = None) -> bool:
        """Set the given fields (None = keep). True when the row changed."""
        key = room_key(public_key)
        if viewers is not None and viewers not in VIEWER_MODES:
            raise ValueError(f'viewers must be one of {", ".join(VIEWER_MODES)}')
        fields = {}
        if auto_login is not None:
            fields['auto_login'] = 1 if auto_login else 0
        if viewers is not None:
            fields['viewers'] = viewers
        if muted is not None:
            fields['muted'] = 1 if muted else 0
        with self._connect() as conn:
            before = conn.execute("SELECT * FROM rooms WHERE public_key = ?", (key,)).fetchone()
            self._ensure(conn, key)
            if fields:
                sets = ', '.join(f'{c} = ?' for c in fields)
                conn.execute(f"UPDATE rooms SET {sets} WHERE public_key = ?",
                             (*fields.values(), key))
            if before is None:
                return True
            return any(before[c] != v for c, v in fields.items())

    def set_room_password(self, public_key: str, password: Optional[str]) -> bool:
        """Save (sealed) or, with None / '', forget the room password."""
        key = room_key(public_key)
        stored = self._secrets.seal_input(password, LABEL_ROOM_PASSWORD) if password else None
        with self._connect() as conn:
            before = conn.execute("SELECT password FROM rooms WHERE public_key = ?",
                                  (key,)).fetchone()
            self._ensure(conn, key)
            conn.execute("UPDATE rooms SET password = ? WHERE public_key = ?", (stored, key))
            return before is None or bool(before['password']) or stored is not None

    def get_room_password(self, public_key: str) -> Optional[str]:
        """Plaintext for the server's own login; None when none is saved, '' when
        the saved one cannot be opened (another instance key)."""
        key = room_key(public_key)
        with self._connect() as conn:
            row = conn.execute("SELECT password FROM rooms WHERE public_key = ?",
                               (key,)).fetchone()
        if not row or not row['password']:
            return None
        return self._secrets.reveal(row['password'], LABEL_ROOM_PASSWORD)

    def update_room_login(self, public_key: str, at: int, role: Optional[str],
                          server_ts: Optional[int]) -> bool:
        key = room_key(public_key)
        with self._connect() as conn:
            self._ensure(conn, key)
            conn.execute(
                "UPDATE rooms SET last_login_at = ?, last_login_role = ?, "
                "last_login_server_ts = ? WHERE public_key = ?",
                (int(at) if at is not None else None, role,
                 int(server_ts) if server_ts is not None else None, key))
            return True

    def seal_plaintext(self, conn) -> tuple:
        """Seal passwords saved before the instance key was attached. (sealed, unreadable)."""
        sealed = unreadable = 0
        for row in conn.execute("SELECT public_key, password FROM rooms "
                                "WHERE password IS NOT NULL AND password <> ''").fetchall():
            value = row['password']
            if not self._secrets.readable(value, LABEL_ROOM_PASSWORD):
                unreadable += 1
                continue
            new = self._secrets.seal(value, LABEL_ROOM_PASSWORD)
            if new != value:
                conn.execute("UPDATE rooms SET password = ? WHERE public_key = ?",
                             (new, row['public_key']))
                sealed += 1
        return sealed, unreadable
