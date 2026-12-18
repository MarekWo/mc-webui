"""Direct messages and their delivery state.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import json
import logging
import time
from typing import Optional, List, Dict


from app.storage.connection import ConnectionProvider

logger = logging.getLogger(__name__)


class DirectMessageRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def set_dm_pkt_payload(self, dm_id: int, pkt_payload: str) -> bool:
        """The packet payload of an incoming DM, correlated from RX_LOG_DATA
        (T23). Only while none is stored."""
        with self._connect() as conn:
            return conn.execute(
                "UPDATE direct_messages SET pkt_payload = ? WHERE id = ? AND direction = 'in' "
                "AND pkt_payload IS NULL", (pkt_payload, dm_id)).rowcount > 0

    def insert_direct_message(self, contact_pubkey: str, direction: str,
                               content: str, timestamp: int, **kwargs) -> int:
        if contact_pubkey:
            contact_pubkey = contact_pubkey.lower()
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO direct_messages
                   (contact_pubkey, direction, content, timestamp, sender_timestamp,
                    txt_type, snr, path_len, expected_ack, pkt_payload, signature, raw_json,
                    author_prefix)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (contact_pubkey, direction, content, timestamp,
                 kwargs.get('sender_timestamp'),
                 kwargs.get('txt_type', 0),
                 kwargs.get('snr'),
                 kwargs.get('path_len'),
                 kwargs.get('expected_ack'),
                 kwargs.get('pkt_payload'),
                 kwargs.get('signature'),
                 kwargs.get('raw_json'),
                 kwargs.get('author_prefix'))
            )
            return cursor.lastrowid

    def get_dm_messages(self, contact_pubkey: str, limit: int = 50,
                         offset: int = 0) -> List[Dict]:
        contact_pubkey = contact_pubkey.lower()
        with self._connect() as conn:
            # Support both full key and prefix matching
            if len(contact_pubkey) < 64:
                condition = "contact_pubkey LIKE ?"
                param = contact_pubkey + '%'
            else:
                condition = "contact_pubkey = ?"
                param = contact_pubkey
            rows = conn.execute(
                f"""SELECT * FROM (
                    SELECT * FROM direct_messages
                    WHERE {condition}
                    ORDER BY timestamp DESC LIMIT ? OFFSET ?
                ) ORDER BY timestamp ASC""",
                (param, limit, offset)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_dm_conversations(self, plain_only: bool = False) -> List[Dict]:
        """Get list of DM conversations with last message info.

        ``plain_only`` counts plain texts only (txt_type 0): CLI commands and
        their replies (txt_type 1-3) are left out of counts and previews, and
        a thread holding nothing else is left out (what viewers see)."""
        plain = " AND COALESCE({t}.txt_type, 0) = 0" if plain_only else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"""SELECT
                    dm.contact_pubkey,
                    COALESCE(c.name, dm.contact_pubkey) AS display_name,
                    COUNT(*) AS message_count,
                    MAX(dm.timestamp) AS last_message_timestamp,
                    (SELECT content FROM direct_messages d2
                     WHERE d2.contact_pubkey = dm.contact_pubkey{plain.format(t='d2')}
                     ORDER BY d2.timestamp DESC LIMIT 1) AS last_message_preview,
                    (SELECT direction FROM direct_messages d3
                     WHERE d3.contact_pubkey = dm.contact_pubkey{plain.format(t='d3')}
                     ORDER BY d3.timestamp DESC LIMIT 1) AS last_direction
                FROM direct_messages dm
                LEFT JOIN contacts c ON dm.contact_pubkey = c.public_key
                WHERE dm.contact_pubkey IS NOT NULL{plain.format(t='dm')}
                GROUP BY dm.contact_pubkey
                ORDER BY last_message_timestamp DESC"""
            ).fetchall()
            return [dict(r) for r in rows]

    def get_dm_by_id(self, dm_id: int) -> Optional[Dict]:
        """Fetch a direct message by its ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM direct_messages WHERE id = ?", (dm_id,)
            ).fetchone()
            return dict(row) if row else None

    def update_dm_delivery_info(self, dm_id: int, attempt: int,
                                max_attempts: int, path: str,
                                hash_size: int = 1):
        """Store successful delivery details (attempt number, path used, hop byte size)."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE direct_messages SET delivery_attempt=?, "
                "delivery_max_attempts=?, delivery_path=?, delivery_path_hash_size=? "
                "WHERE id=?",
                (attempt, max_attempts, path, hash_size, dm_id))

    def update_dm_delivery_status(self, dm_id: int, status: str):
        """Mark message delivery as failed."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE direct_messages SET delivery_status=? WHERE id=?",
                (status, dm_id))

    def get_recent_delivered_dm_with_empty_path(self, contact_pubkey: str) -> Optional[Dict]:
        """Find most recent delivered outgoing DM with empty delivery_path."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT id, delivery_attempt, delivery_max_attempts
                   FROM direct_messages
                   WHERE contact_pubkey=? AND direction='out'
                   AND (delivery_path IS NULL OR delivery_path='')
                   AND (delivery_status IS NULL OR delivery_status = 'delivered')
                   AND delivery_attempt IS NOT NULL
                   ORDER BY id DESC LIMIT 1""",
                (contact_pubkey,)
            ).fetchone()
            return dict(row) if row else None

    def relink_orphaned_dms(self, public_key: str, name: str = '') -> int:
        """Re-link DMs with NULL contact_pubkey back to this contact.

        When a contact is deleted, ON DELETE SET NULL nullifies contact_pubkey.
        When the contact is re-added, re-link those orphaned DMs.
        Matches by pubkey prefix in raw_json (the received event of an incoming
        DM, or the marker hard_delete_contact() leaves on an outgoing one) or
        by contact name in raw_json.

        A row with no raw_json cannot be attributed to anyone and stays
        orphaned. Such rows used to be handed to whichever contact was added
        next, which filed one contact's sent messages under another.
        """
        public_key = public_key.lower()
        prefix = public_key[:12]
        with self._connect() as conn:
            if name:
                cursor = conn.execute(
                    """UPDATE direct_messages SET contact_pubkey = ?
                       WHERE contact_pubkey IS NULL
                       AND (raw_json LIKE ? OR raw_json LIKE ?)""",
                    (public_key, f'%{prefix}%', f'%"name": "{name}"%')
                )
            else:
                cursor = conn.execute(
                    """UPDATE direct_messages SET contact_pubkey = ?
                       WHERE contact_pubkey IS NULL
                       AND raw_json LIKE ?""",
                    (public_key, f'%{prefix}%')
                )
            if cursor.rowcount > 0:
                logger.info(f"Re-linked {cursor.rowcount} orphaned DMs to {public_key[:12]}...")
            return cursor.rowcount

    def find_dm_duplicate(self, contact_pubkey: Optional[str], content: str,
                           sender_timestamp: int = None,
                           window_seconds: int = 300,
                           orphan_prefix: str = '') -> Optional[Dict]:
        """Check for duplicate incoming DM (for receiver-side dedup).

        If sender_timestamp is provided, matches exact (sender, timestamp, text).
        Otherwise falls back to time-window match (same sender + text within window).
        With contact_pubkey None, the sender is the one whose key prefix
        (orphan_prefix) is in the raw_json of a DM stored without a contact.
        """
        if contact_pubkey:
            sender_sql = "contact_pubkey = ?"
            sender_arg = contact_pubkey.lower()
        elif orphan_prefix:
            sender_sql = "contact_pubkey IS NULL AND raw_json LIKE ?"
            sender_arg = '%"pubkey_prefix": "' + orphan_prefix.lower() + '"%'
        else:
            return None
        with self._connect() as conn:
            if sender_timestamp is not None:
                row = conn.execute(
                    f"""SELECT id FROM direct_messages
                       WHERE {sender_sql} AND direction = 'in'
                       AND content = ? AND sender_timestamp = ?
                       LIMIT 1""",
                    (sender_arg, content, sender_timestamp)
                ).fetchone()
            else:
                cutoff = int(time.time()) - window_seconds
                row = conn.execute(
                    f"""SELECT id FROM direct_messages
                       WHERE {sender_sql} AND direction = 'in'
                       AND content = ? AND timestamp > ?
                       LIMIT 1""",
                    (sender_arg, content, cutoff)
                ).fetchone()
            return dict(row) if row else None

    def relink_orphaned_incoming_dms(self, public_keys) -> int:
        """Attach incoming DMs stored without a contact to their sender.

        Such a DM keeps the sender's key prefix in raw_json (pubkey_prefix).
        It goes to the one key among public_keys that starts with that
        prefix, provided that key is in the contacts table; a prefix that
        matches several keys stays unattached.
        """
        keys = [k.lower() for k in public_keys if k and len(k) == 64]
        if not keys:
            return 0
        relinked = 0
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, raw_json FROM direct_messages "
                "WHERE contact_pubkey IS NULL AND direction = 'in' "
                "AND raw_json LIKE '%pubkey_prefix%'"
            ).fetchall()
            for row in rows:
                try:
                    prefix = (json.loads(row['raw_json']).get('pubkey_prefix') or '').lower()
                except (ValueError, AttributeError):
                    continue
                matches = [k for k in keys if prefix and k.startswith(prefix)]
                if len(matches) != 1:
                    continue
                cursor = conn.execute(
                    """UPDATE direct_messages SET contact_pubkey = ?
                       WHERE id = ? AND contact_pubkey IS NULL
                       AND EXISTS (SELECT 1 FROM contacts WHERE public_key = ?)""",
                    (matches[0], row['id'], matches[0])
                )
                relinked += cursor.rowcount
        if relinked:
            logger.info(f"Re-linked {relinked} incoming DMs stored without a contact")
        return relinked
