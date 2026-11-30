"""DM retry state (stage 3, R11): tables dm_retries and dm_ack_codes.

Each method is one transaction. ``now`` (unix seconds) is always passed in:
the service owns the clock (tests run it on a fake one).
"""
import logging
from typing import Dict, List, Optional

from app.storage.connection import ConnectionProvider

logger = logging.getLogger(__name__)

OPEN = "(r.state = 'active' OR (r.accept_until IS NOT NULL AND r.accept_until > ?))"
OPEN_UNALIASED = OPEN.replace('r.', '')


class DmRetryRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _connect(self):
        return self._provider.transaction()

    # -- writes ---------------------------------------------------------

    @staticmethod
    def _add_code(conn, dm_id, code, attempt, path, hash_size, now):
        if code:
            conn.execute(
                """INSERT OR REPLACE INTO dm_ack_codes (code, dm_id, attempt, path, hash_size, sent_at)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (code, dm_id, attempt, path, hash_size, now))

    def start(self, dm_id: int, boot_id: str, code: Optional[str], now: int,
              max_attempts: Optional[int] = None, path: str = '', hash_size: int = 1) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT OR REPLACE INTO dm_retries
                   (dm_id, state, boot_id, attempt, max_attempts, path, hash_size,
                    started_at, updated_at)
                   VALUES (?, 'active', ?, 1, ?, ?, ?, ?, ?)""",
                (dm_id, boot_id, max_attempts, path, hash_size, now, now))
            self._add_code(conn, dm_id, code, 1, path, hash_size, now)

    def set_attempt(self, dm_id: int, attempt: int, max_attempts: Optional[int],
                    path: str, hash_size: int, now: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """UPDATE dm_retries SET attempt = ?, max_attempts = ?, path = ?, hash_size = ?,
                   updated_at = ? WHERE dm_id = ?""",
                (attempt, max_attempts, path, hash_size, now, dm_id))

    def add_code(self, dm_id: int, code: str, attempt: int, path: str, hash_size: int,
                 now: int) -> None:
        with self._connect() as conn:
            self._add_code(conn, dm_id, code, attempt, path, hash_size, now)

    def set_path_rotated(self, dm_id: int, rotated: bool, now: int) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE dm_retries SET path_rotated = ?, updated_at = ? WHERE dm_id = ?",
                         (1 if rotated else 0, now, dm_id))

    def finish(self, dm_id: int, state: str, now: int, accept_until: Optional[int],
               attempt: Optional[int] = None, max_attempts: Optional[int] = None) -> bool:
        """Close an active retry as failed / cancelled / interrupted.

        The DM row reads 'failed' (the 2.x UI knows no other end state). False
        when the retry was not active (already delivered or closed).
        """
        with self._connect() as conn:
            cur = conn.execute(
                """UPDATE dm_retries SET state = ?, finished_at = ?, updated_at = ?,
                   accept_until = ?, attempt = COALESCE(?, attempt),
                   max_attempts = COALESCE(?, max_attempts)
                   WHERE dm_id = ? AND state = 'active'""",
                (state, now, now, accept_until, attempt, max_attempts, dm_id))
            if not cur.rowcount:
                return False
            row = conn.execute("SELECT attempt, max_attempts FROM dm_retries WHERE dm_id = ?",
                               (dm_id,)).fetchone()
            conn.execute(
                """UPDATE direct_messages SET delivery_status = 'failed', delivery_attempt = ?,
                   delivery_max_attempts = ?, delivery_path = '' WHERE id = ?""",
                (row[0], row[1], dm_id))
            return True

    def confirm(self, dm_id: int, code: Optional[str], source: str, now: int,
                ack: Optional[Dict] = None, attempt: Optional[int] = None,
                max_attempts: Optional[int] = None, path: Optional[str] = None,
                hash_size: Optional[int] = None, in_window: bool = False) -> bool:
        """Mark a DM delivered: the acks row, the retry transition and the DM row.

        Idempotent: True only for the call that made the transition. A retry
        that is no longer active is reopened only inside its accept window
        (``in_window``: the caller knows it is, e.g. the code is still
        registered in the live process's grace period).
        Without a retry row (a DM sent before R11) the DM row is still set.
        """
        with self._connect() as conn:
            if ack is not None and code and not conn.execute(
                    "SELECT 1 FROM acks WHERE expected_ack = ?", (code,)).fetchone():
                conn.execute(
                    """INSERT INTO acks (expected_ack, snr, rssi, route_type, dm_id)
                       VALUES (?, ?, ?, ?, ?)""",
                    (code, ack.get('snr'), ack.get('rssi'), ack.get('route_type', ''), dm_id))
            has_row = conn.execute("SELECT 1 FROM dm_retries WHERE dm_id = ?",
                                   (dm_id,)).fetchone()
            if has_row:
                cur = conn.execute(
                    f"""UPDATE dm_retries SET state = 'delivered', confirmed_by = ?,
                        confirmed_code = ?, finished_at = ?, updated_at = ?
                        WHERE dm_id = ? AND state != 'delivered' AND (? OR {OPEN_UNALIASED})""",
                    (source, code, now, now, dm_id, 1 if in_window else 0, now))
                if not cur.rowcount:
                    return False
            else:
                done = conn.execute("SELECT delivery_status FROM direct_messages WHERE id = ?",
                                    (dm_id,)).fetchone()
                if not done or done[0] == 'delivered':
                    return False
            sets, args = ["delivery_status = 'delivered'"], []
            for col, val in (('delivery_attempt', attempt), ('delivery_max_attempts', max_attempts),
                             ('delivery_path', path), ('delivery_path_hash_size', hash_size)):
                if val is not None:
                    sets.append(f'{col} = ?')
                    args.append(val)
            conn.execute(f"UPDATE direct_messages SET {', '.join(sets)} WHERE id = ?",
                         (*args, dm_id))
            return True

    def prune(self, before: int) -> int:
        """Delete finished retry rows (and their codes) finished before ``before``."""
        with self._connect() as conn:
            ids = [r[0] for r in conn.execute(
                """SELECT dm_id FROM dm_retries WHERE state != 'active'
                   AND finished_at < ? AND (accept_until IS NULL OR accept_until < ?)""",
                (before, before))]
            for dm_id in ids:
                conn.execute("DELETE FROM dm_ack_codes WHERE dm_id = ?", (dm_id,))
                conn.execute("DELETE FROM dm_retries WHERE dm_id = ?", (dm_id,))
            return len(ids)

    # -- reads -------------------------------------------------------------

    def get(self, dm_id: int) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM dm_retries WHERE dm_id = ?", (dm_id,)).fetchone()
            return dict(row) if row else None

    def lookup_code(self, code: str, now: int) -> Optional[Dict]:
        """The retry an ACK code belongs to, if it can still be confirmed."""
        with self._connect() as conn:
            row = conn.execute(
                f"""SELECT r.*, c.attempt AS code_attempt FROM dm_ack_codes c
                    JOIN dm_retries r ON r.dm_id = c.dm_id
                    WHERE c.code = ? AND {OPEN}""", (code, now)).fetchone()
            return dict(row) if row else None

    def oldest_open_for_contact(self, pubkey: str, now: int) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                f"""SELECT r.* FROM dm_retries r JOIN direct_messages d ON d.id = r.dm_id
                    WHERE d.contact_pubkey = ? AND d.direction = 'out' AND r.state != 'delivered'
                    AND {OPEN} ORDER BY r.dm_id LIMIT 1""", (pubkey.lower(), now)).fetchone()
            return dict(row) if row else None

    def left_over(self, boot_id: str, given_up=()) -> List[Dict]:
        """Retries another process left active or on a rotated path, and those
        of ``given_up`` (dm ids this process gave up after a radio swap)."""
        marks = ','.join('?' * len(given_up))
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT r.*, d.contact_pubkey, d.expected_ack FROM dm_retries r
                   JOIN direct_messages d ON d.id = r.dm_id
                   WHERE (r.boot_id != ? OR r.dm_id IN ({marks}))
                   AND (r.state = 'active' OR r.path_rotated = 1)
                   ORDER BY r.dm_id""", (boot_id, *given_up)).fetchall()
            return [dict(r) for r in rows]

    def open_codes(self, now: int) -> Dict[str, int]:
        with self._connect() as conn:
            return {r[0]: r[1] for r in conn.execute(
                f"""SELECT c.code, c.dm_id FROM dm_ack_codes c JOIN dm_retries r
                    ON r.dm_id = c.dm_id WHERE {OPEN}""", (now,))}
