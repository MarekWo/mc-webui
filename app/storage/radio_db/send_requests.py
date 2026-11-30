"""Idempotent sends (table ``send_requests``, migration 0003). One
transaction per method; ``now`` is passed in (the service owns the clock).

Pruning goes by insertion order first: the server's clock may jump (a Pi
without a battery clock), and a cutoff taken from it, or from the newest row
written during the jump, would drop rows a client is about to repeat. The
newest KEEP_ROWS always stay, whatever any clock says; beyond them a row goes
after a week, and beyond MAX_ROWS it goes in any case.
"""

from typing import Dict, Optional, Tuple

from app.storage.connection import ConnectionProvider

KEEP_SECONDS = 7 * 86400
KEEP_ROWS = 1000
MAX_ROWS = 20000


class SendRequestRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _connect(self):
        return self._provider.transaction()

    def get(self, caller: str, client_id: str) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM send_requests WHERE caller = ? AND client_id = ?",
                               (caller, client_id)).fetchone()
            return dict(row) if row is not None else None

    def begin(self, caller: str, client_id: str, conversation: str, text_hash: str,
              boot_id: str, now: int) -> Tuple[bool, Optional[Dict]]:
        """(True, None) when this call owns the send, else (False, the row)."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM send_requests WHERE caller = ? AND client_id = ?",
                               (caller, client_id)).fetchone()
            if row is not None:
                return False, dict(row)
            newest = conn.execute("SELECT MAX(rowid) FROM send_requests").fetchone()[0] or 0
            conn.execute("DELETE FROM send_requests WHERE rowid <= ? "
                         "OR (rowid <= ? AND created_at < ?)",
                         (newest - MAX_ROWS, newest - KEEP_ROWS, now - KEEP_SECONDS))
            conn.execute("""INSERT INTO send_requests (caller, client_id, conversation, text_hash,
                                state, boot_id, created_at) VALUES (?, ?, ?, ?, 'sending', ?, ?)""",
                         (caller, client_id, conversation, text_hash, boot_id, now))
            return True, None

    def finish(self, caller: str, client_id: str, state: Optional[str],
               message: Optional[str] = None) -> None:
        """'sent' with the message, 'refused', 'unknown', or None: nothing
        went out, so the id may be used again."""
        with self._connect() as conn:
            if state is None:
                conn.execute("DELETE FROM send_requests WHERE caller = ? AND client_id = ?",
                             (caller, client_id))
            else:
                conn.execute("UPDATE send_requests SET state = ?, message = ? "
                             "WHERE caller = ? AND client_id = ?",
                             (state, message, caller, client_id))
