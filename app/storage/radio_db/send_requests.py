"""Idempotent sends (table ``send_requests``, migration 0003). One
transaction per method; ``now`` is passed in (the service owns the clock)."""

from typing import Dict, Optional, Tuple

from app.storage.connection import ConnectionProvider

KEEP_SECONDS = 7 * 86400


class SendRequestRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _connect(self):
        return self._provider.transaction()

    def begin(self, caller: str, client_id: str, conversation: str, text_hash: str,
              boot_id: str, now: int) -> Tuple[bool, Optional[Dict]]:
        """(True, None) when this call owns the send, else (False, the row)."""
        with self._connect() as conn:
            conn.execute("DELETE FROM send_requests WHERE created_at < ?", (now - KEEP_SECONDS,))
            row = conn.execute("SELECT * FROM send_requests WHERE caller = ? AND client_id = ?",
                               (caller, client_id)).fetchone()
            if row is not None:
                return False, dict(row)
            conn.execute("""INSERT INTO send_requests (caller, client_id, conversation, text_hash,
                                state, boot_id, created_at) VALUES (?, ?, ?, ?, 'sending', ?, ?)""",
                         (caller, client_id, conversation, text_hash, boot_id, now))
            return True, None

    def finish(self, caller: str, client_id: str, state: Optional[str],
               message: Optional[str] = None) -> None:
        """'sent' with the message, 'unknown', or None: nothing went out, so
        the id may be used again."""
        with self._connect() as conn:
            if state is None:
                conn.execute("DELETE FROM send_requests WHERE caller = ? AND client_id = ?",
                             (caller, client_id))
            else:
                conn.execute("UPDATE send_requests SET state = ?, message = ? "
                             "WHERE caller = ? AND client_id = ?",
                             (state, message, caller, client_id))
