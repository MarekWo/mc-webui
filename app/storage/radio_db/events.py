"""The event log: the sync feed's foundation (stage 3, R12).

Every change a client must learn about appends one row to ``events`` inside
the same transaction as the change, so the log and the data never disagree.
``seq`` orders events by commit (one writer thread writes them all) and is
the cursor; a cursor is ``"<log_id>.<seq>"``, where ``log_id`` names this
radio's file, so a cursor from another file (a radio swap, a restore) asks
for a full resync. Every event, live or read back, carries ``log`` and
``seq``; ``cursor_of(event)`` is the cursor right after it (R16).

Events say *what* changed (kind + id, a small ``data``), not the new state:
a client reads the current rows (R16). That keeps coalescing lossless (only
the newest event of an entity and type is kept when ``coalesce`` is set) and
keeps secrets out of the log.

Rows appended in a transaction are published after its commit through the
provider's event sink (``Database.attach_event_sink``), never on rollback.
"""
import json
import logging
import time
from dataclasses import dataclass, field
from typing import List, Optional

from app.storage.connection import ConnectionProvider

logger = logging.getLogger(__name__)

DEFAULT_RETENTION_DAYS = 30   # Marek, 2026-11-28: its own setting, default 30


class EventOffWriter(RuntimeError):
    """An event was appended off the writer thread: its seq order would be wrong."""


@dataclass
class SyncPage:
    events: List[dict] = field(default_factory=list)
    cursor: str = ''
    more: bool = False
    resync_required: bool = False
    reason: Optional[str] = None      # no_cursor, log_changed, expired, ahead


def cursor_of(event: dict) -> str:
    """The cursor just after ``event`` (a live one from the sink or a read row)."""
    return f"{event['log']}.{event['seq']}"


class EventLog:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def append(self, conn, type: str, kind: str, entity_id, *, conversation: Optional[str] = None,
               data: Optional[dict] = None, coalesce: bool = False) -> int:
        """Append one event inside the caller's open transaction ``conn``."""
        writer = self._provider.writer
        if writer is not None and not writer.in_writer_thread():
            raise EventOffWriter(f'{type} appended off the writer thread')
        entity_id = str(entity_id)
        if coalesce:
            conn.execute("DELETE FROM events WHERE entity_kind = ? AND entity_id = ? AND type = ?",
                         (kind, entity_id, type))
        ts = int(time.time() * 1000)
        payload = json.dumps(data, separators=(',', ':'), default=str) if data else None
        seq = conn.execute(
            """INSERT INTO events (ts, type, entity_kind, entity_id, conversation, data)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (ts, type, kind, entity_id, conversation, payload)).lastrowid
        self._provider.stage_event({'log': self._cached_log_id(conn), 'seq': seq, 'ts': ts,
                                    'type': type, 'kind': kind, 'id': entity_id,
                                    'conversation': conversation, 'data': data or None})
        return seq

    def _cached_log_id(self, conn) -> str:
        """The log id of the file ``conn`` is on, read once per file (R16)."""
        key = ('event_log_id', str(self._provider.path))
        log_id = self._provider.file_cache.get(key)
        if log_id is None:
            log_id = self._provider.file_cache[key] = self._log_id(conn)
        return log_id

    # -- reads -------------------------------------------------------------------

    def _log_id(self, conn) -> str:
        row = conn.execute("SELECT value FROM sync_state WHERE key = 'log_id'").fetchone()
        return row[0] if row else ''

    @staticmethod
    def _pruned(conn) -> int:
        row = conn.execute("SELECT value FROM sync_state WHERE key = 'pruned_through'").fetchone()
        return int(row[0]) if row else 0

    def _top(self, conn) -> int:
        # After a prune that emptied the log, the head stays where it was
        seq = conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()[0]
        return max(seq, self._pruned(conn))

    def head(self) -> str:
        with self._provider.transaction() as conn:
            return f'{self._log_id(conn)}.{self._top(conn)}'

    def read(self, since: Optional[str], limit: int = 500) -> SyncPage:
        """Events after the cursor ``since``, or a resync request.

        Resync when the cursor is missing or malformed, names another log,
        is older than retention, or is ahead of this log (a rewound file).
        """
        with self._provider.transaction() as conn:
            log_id = self._log_id(conn)
            top = self._top(conn)
            head = f'{log_id}.{top}'
            try:
                their_log, their_seq = (since or '').rsplit('.', 1)
                their_seq = int(their_seq)
            except ValueError:
                return SyncPage(cursor=head, resync_required=True, reason='no_cursor')
            reason = ('log_changed' if their_log != log_id
                      else 'expired' if their_seq < self._pruned(conn)
                      else 'ahead' if their_seq > top else None)
            if reason:
                return SyncPage(cursor=head, resync_required=True, reason=reason)
            rows = conn.execute(
                """SELECT seq, ts, type, entity_kind, entity_id, conversation, data FROM events
                   WHERE seq > ? ORDER BY seq LIMIT ?""", (their_seq, limit + 1)).fetchall()
        more = len(rows) > limit
        rows = rows[:limit]
        events = [{'log': log_id, 'seq': r[0], 'ts': r[1], 'type': r[2], 'kind': r[3], 'id': r[4],
                   'conversation': r[5], 'data': json.loads(r[6]) if r[6] else None}
                  for r in rows]
        last = events[-1]['seq'] if events else their_seq
        return SyncPage(events=events, cursor=f'{log_id}.{last}', more=more)

    # -- retention ---------------------------------------------------------------

    def prune(self, conn, before_ms: int) -> int:
        """Delete events older than ``before_ms`` inside ``conn``; remember up to where."""
        top = conn.execute("SELECT MAX(seq) FROM events WHERE ts < ?", (before_ms,)).fetchone()[0]
        if top is None:
            return 0
        n = conn.execute("DELETE FROM events WHERE seq <= ?", (top,)).rowcount
        conn.execute("INSERT OR REPLACE INTO sync_state (key, value) VALUES ('pruned_through', ?)",
                     (str(top),))
        return n
