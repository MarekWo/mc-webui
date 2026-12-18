"""Channel messages.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import logging
from datetime import datetime, timedelta
from typing import Optional, List, Dict


from app.domain.ids import conversation_for_channel
from app.storage.connection import ConnectionProvider
from app.storage.radio_db.events import EventLog

logger = logging.getLogger(__name__)


class ChannelMessageRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider
        self._events = EventLog(provider)

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def insert_channel_message(self, channel_idx: int, sender: str, content: str,
                                timestamp: int, **kwargs) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO channel_messages
                   (channel_idx, sender, content, timestamp, sender_timestamp,
                    is_own, txt_type, snr, path_len, pkt_payload, raw_json, echo_state,
                    channel_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                           (SELECT channel_id FROM channels WHERE idx = ?))""",
                (channel_idx, sender, content, timestamp,
                 kwargs.get('sender_timestamp'),
                 1 if kwargs.get('is_own') else 0,
                 kwargs.get('txt_type', 0),
                 kwargs.get('snr'),
                 kwargs.get('path_len'),
                 kwargs.get('pkt_payload'),
                 kwargs.get('raw_json'),
                 kwargs.get('echo_state'),
                 channel_idx)
            )
            msg_id = cursor.lastrowid
            cid = conn.execute("SELECT channel_id FROM channel_messages WHERE id = ?",
                               (msg_id,)).fetchone()[0]
            self._events.append(conn, 'message.added', 'channel_message', msg_id,
                                conversation=conversation_for_channel(cid))
            # Repeats are often heard before the message itself arrives (R12)
            pkt = kwargs.get('pkt_payload')
            if pkt and conn.execute("UPDATE echoes SET cm_id = ? WHERE pkt_payload = ? "
                                    "AND cm_id IS NULL", (msg_id, pkt)).rowcount:
                self._events.append(conn, 'message.echoes_changed', 'channel_message', msg_id,
                                    coalesce=True)
            return msg_id

    def get_channel_message_by_id(self, msg_id: int) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM channel_messages WHERE id = ?", (msg_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_channel_messages_by_ids(self, msg_ids: List[int]) -> Dict[int, Dict]:
        """Batch-fetch channel messages by id with chunked IN queries.

        Returns {msg_id: row dict}; ids with no row are simply absent.
        Chunked at 500 to stay under SQLite's host-parameter limit."""
        result: Dict[int, Dict] = {}
        if not msg_ids:
            return result
        with self._connect() as conn:
            for i in range(0, len(msg_ids), 500):
                chunk = msg_ids[i:i + 500]
                placeholders = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"SELECT * FROM channel_messages WHERE id IN ({placeholders})",
                    chunk
                ).fetchall()
                for r in rows:
                    result[r['id']] = dict(r)
        return result

    def get_channel_messages(self, channel_idx: int = None, limit: int = 50,
                              offset: int = 0, days: int = None) -> List[Dict]:
        with self._connect() as conn:
            conditions = []
            params: list = []

            if channel_idx is not None:
                conditions.append("channel_idx = ?")
                params.append(channel_idx)

            if days is not None and days > 0:
                cutoff = int((datetime.now() - timedelta(days=days)).timestamp())
                conditions.append("timestamp >= ?")
                params.append(cutoff)

            where = (" WHERE " + " AND ".join(conditions)) if conditions else ""

            if limit and limit > 0:
                query = f"""SELECT * FROM (
                    SELECT * FROM channel_messages{where}
                    ORDER BY timestamp DESC LIMIT ? OFFSET ?
                ) ORDER BY timestamp ASC"""
                params.extend([limit, offset])
            else:
                query = f"SELECT * FROM channel_messages{where} ORDER BY timestamp ASC"

            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def get_message_dates(self) -> List[Dict]:
        """Get distinct dates that have channel messages, with counts.
        Returns list of {'date': 'YYYY-MM-DD', 'message_count': N}, newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT date(timestamp, 'unixepoch', 'localtime') as date,
                          COUNT(*) as message_count
                   FROM channel_messages
                   WHERE timestamp > 0
                   GROUP BY date
                   ORDER BY date DESC"""
            ).fetchall()
            return [dict(r) for r in rows]

    def get_channel_messages_by_date(self, date_str: str,
                                      channel_idx: int = None) -> List[Dict]:
        """Get channel messages for a specific date (YYYY-MM-DD)."""
        with self._connect() as conn:
            conditions = ["date(timestamp, 'unixepoch', 'localtime') = ?"]
            params: list = [date_str]

            if channel_idx is not None:
                conditions.append("channel_idx = ?")
                params.append(channel_idx)

            where = " WHERE " + " AND ".join(conditions)
            query = f"SELECT * FROM channel_messages{where} ORDER BY timestamp ASC"
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def delete_channel_messages(self, channel_idx: int) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM channel_messages WHERE channel_idx = ?",
                (channel_idx,)
            )
            return cursor.rowcount

    def update_message_pkt_payload(self, msg_id: int, pkt_payload: str) -> None:
        """Set pkt_payload on a channel message (used for sent message echo correlation)."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE channel_messages SET pkt_payload = ? WHERE id = ?",
                (pkt_payload, msg_id)
            )

    def set_echo_state(self, msg_id: int, state: str, only_from=None,
                       auto_resent: bool = False) -> bool:
        """Set echo_state (T25) of an own message; with ``only_from`` only when
        the current state is one of them. Whether the row changed."""
        sql = "UPDATE channel_messages SET echo_state = ?"
        args = [state]
        if auto_resent:
            sql += ", auto_resent = 1"
        sql += " WHERE id = ? AND is_own = 1"
        args.append(msg_id)
        if only_from is not None:
            states = list(only_from)
            sql += f" AND echo_state IN ({','.join('?' * len(states))})"
            args += states
        with self._connect() as conn:
            return conn.execute(sql, args).rowcount > 0

    def fail_stale_echo_states(self, older_than: int) -> int:
        """Messages still 'waiting'/'resent' though sent before ``older_than``
        (unix): their checks died with a restart. They become 'failed'."""
        with self._connect() as conn:
            ids = [r[0] for r in conn.execute(
                "SELECT id FROM channel_messages WHERE echo_state IN ('waiting', 'resent') "
                "AND timestamp < ?", (older_than,)).fetchall()]
            for msg_id in ids:
                conn.execute("UPDATE channel_messages SET echo_state = 'failed' WHERE id = ?",
                             (msg_id,))
                self._events.append(conn, 'message.updated', 'channel_message', msg_id,
                                    coalesce=True)
            return len(ids)

    def echo_state_of(self, msg_id: int) -> Optional[str]:
        with self._connect() as conn:
            row = conn.execute("SELECT echo_state FROM channel_messages WHERE id = ?",
                               (msg_id,)).fetchone()
            return row[0] if row else None

    def update_message_raw_packet(self, msg_id: int, raw_packet: str) -> None:
        """Set raw_packet on a channel message (full wire bytes for raw resend)."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE channel_messages SET raw_packet = ? WHERE id = ?",
                (raw_packet, msg_id)
            )

    def has_own_channel_message_with_pkt_payload(self, pkt_payload: str) -> bool:
        """Check if we sent a channel message with the given pkt_payload.

        Used by the CHANNEL_MSG_RECV handler to detect self-echoes of raw
        resends — when CMD_SEND_RAW_PACKET bypasses firmware's hasSeen mark
        and an echo from a repeater is processed as a "new" incoming
        message. Index `idx_cm_pkt` makes the lookup O(log n).
        """
        if not pkt_payload:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM channel_messages "
                "WHERE pkt_payload = ? AND is_own = 1 LIMIT 1",
                (pkt_payload,)
            ).fetchone()
            return row is not None
