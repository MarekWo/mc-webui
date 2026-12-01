"""Channel slots and their secrets.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import logging
from typing import List, Dict, Optional


from app.domain.ids import channel_id, conversation_for_channel
from app.storage.connection import ConnectionProvider
from app.storage.radio_db.events import EventLog

logger = logging.getLogger(__name__)


class ChannelRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider
        self._events = EventLog(provider)

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def upsert_channel(self, idx: int, name: str, secret: str = None) -> None:
        """Store a slot's channel; events only for a real change (R12).

        A slot whose channel changed (another key, or another name for a slot
        without a key) is a different channel: the old one is removed, and the
        slot's read marker, mute, favourite, profile and region scope go with
        it, so the new channel does not inherit them (Marek, 2026-11-28).
        """
        with self._connect() as conn:
            old = conn.execute("SELECT name, secret, channel_id FROM channels WHERE idx = ?",
                               (idx,)).fetchone()
            kept_secret = secret or (old['secret'] if old else None)
            cid = channel_id(kept_secret, name)
            if not secret and old and old['channel_id'] and old['name'] == name:
                cid = old['channel_id']
            conn.execute(
                """INSERT INTO channels (idx, name, secret, channel_id)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(idx) DO UPDATE SET
                       name = excluded.name,
                       secret = COALESCE(excluded.secret, channels.secret),
                       channel_id = excluded.channel_id,
                       updated_at = datetime('now')""",
                (idx, name, secret, cid)
            )
            if old is None or old['channel_id'] is None:
                if old is None or cid:
                    self._events.append(conn, 'channel.added', 'channel', cid,
                                        conversation=conversation_for_channel(cid),
                                        data={'slot': idx})
            elif (old['channel_id'] != cid and old['channel_id'].startswith('n')
                  and old['name'] == name and cid and cid.startswith('k')):
                # Same channel, its key now known: the id moves from the name
                # to the key, and its messages and preferences stay with it.
                conn.execute("UPDATE channel_messages SET channel_id = ? WHERE channel_id = ?",
                             (cid, old['channel_id']))
                self._events.append(conn, 'channel.removed', 'channel', old['channel_id'],
                                    data={'slot': idx, 'replaced_by': cid})
                self._events.append(conn, 'channel.added', 'channel', cid,
                                    conversation=conversation_for_channel(cid),
                                    data={'slot': idx})
            elif old['channel_id'] != cid:
                self._forget_slot(conn, idx)
                self._gone(conn, idx, old['channel_id'])
                self._events.append(conn, 'channel.added', 'channel', cid,
                                    conversation=conversation_for_channel(cid),
                                    data={'slot': idx})
            elif old['name'] != name:
                self._events.append(conn, 'channel.changed', 'channel', cid,
                                    data={'slot': idx}, coalesce=True)

    def add_channel(self, idx: int, name: str, secret: str,
                    region_id: Optional[int] = None) -> None:
        """A channel just written to a slot of the radio, with its region
        scope (none when the region was deleted meanwhile), in one job. What
        was set for the empty slot (mute, scope, read marker) is not its."""
        with self._connect() as conn:
            self._forget_slot(conn, idx)
            self.upsert_channel(idx, name, secret)
            if region_id is not None:
                conn.execute(
                    """INSERT OR REPLACE INTO channel_scopes (channel_idx, region_id)
                       SELECT ?, id FROM regions WHERE id = ?""", (idx, region_id))

    def _gone(self, conn, idx: int, cid: str) -> None:
        """The channel left slot ``idx``: removed, or only changed when it is
        in another slot too."""
        elsewhere = conn.execute("SELECT 1 FROM channels WHERE channel_id = ? AND idx != ?",
                                 (cid, idx)).fetchone()
        self._events.append(conn, 'channel.changed' if elsewhere else 'channel.removed',
                            'channel', cid, data={'slot': idx}, coalesce=bool(elsewhere))

    @staticmethod
    def _forget_slot(conn, idx: int) -> None:
        """The per-slot state that belongs to the channel, not to the slot."""
        conn.execute("DELETE FROM read_status WHERE key = ?", (f'chan_{idx}',))
        conn.execute("DELETE FROM channel_scopes WHERE channel_idx = ?", (idx,))

    def delete_channel_and_messages(self, idx: int) -> bool:
        """A slot's channel and its history, in one job whose events name the
        channel (J8). The slot's messages and, wherever they were received,
        those of its channel; but nothing of a channel that is still in
        another slot: those messages get that slot as theirs, so the 2.x reads
        by slot never show them in the next channel of this one."""
        with self._connect() as conn:
            row = conn.execute("SELECT channel_id FROM channels WHERE idx = ?", (idx,)).fetchone()
            where = """WHERE (channel_idx = ? OR channel_id = ?)
                         AND (channel_id IS NULL OR channel_id NOT IN
                              (SELECT c.channel_id FROM channels c
                                WHERE c.idx != ? AND c.channel_id IS NOT NULL))"""
            args = (idx, row['channel_id'] if row else None, idx)
            counts = conn.execute(f"SELECT channel_id, COUNT(*) AS n FROM channel_messages {where} "
                                  "GROUP BY channel_id", args).fetchall()
            conn.execute(f"DELETE FROM channel_messages {where}", args)
            conn.execute(
                """UPDATE channel_messages SET channel_idx =
                       (SELECT MIN(c.idx) FROM channels c
                         WHERE c.channel_id = channel_messages.channel_id AND c.idx != ?)
                   WHERE channel_idx = ? AND channel_id IN
                       (SELECT channel_id FROM channels WHERE idx != ?)""", (idx, idx, idx))
            for r in counts:
                if r['channel_id']:
                    self._events.append(conn, 'channel.messages_cleared', 'channel',
                                        r['channel_id'],
                                        conversation=conversation_for_channel(r['channel_id']),
                                        data={'slot': idx, 'count': r['n']})
            return self.delete_channel(idx)

    def get_channels(self) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM channels ORDER BY idx"
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_channel(self, idx: int) -> bool:
        with self._connect() as conn:
            old = conn.execute("SELECT channel_id FROM channels WHERE idx = ?", (idx,)).fetchone()
            cursor = conn.execute("DELETE FROM channels WHERE idx = ?", (idx,))
            if cursor.rowcount > 0:
                self._forget_slot(conn, idx)
                if old and old['channel_id']:
                    self._gone(conn, idx, old['channel_id'])
            return cursor.rowcount > 0
