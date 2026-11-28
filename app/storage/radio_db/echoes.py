"""Echoes heard back, ACK rows and observed DM paths.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import logging
from typing import Optional, List, Dict


from app.storage.connection import ConnectionProvider

logger = logging.getLogger(__name__)


class EchoRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def insert_ack(self, expected_ack: str, **kwargs) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO acks (expected_ack, snr, rssi, route_type, is_retry, dm_id)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (expected_ack,
                 kwargs.get('snr'),
                 kwargs.get('rssi'),
                 kwargs.get('route_type'),
                 1 if kwargs.get('is_retry') else 0,
                 kwargs.get('dm_id'))
            )

    def get_ack_for_dm(self, expected_ack: str) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM acks WHERE expected_ack = ? ORDER BY received_at DESC LIMIT 1",
                (expected_ack,)
            ).fetchone()
            return dict(row) if row else None

    def insert_echo(self, pkt_payload: str, **kwargs) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO echoes (pkt_payload, path, snr, direction, cm_id, hash_size,
                                       transport_codes)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (pkt_payload,
                 kwargs.get('path'),
                 kwargs.get('snr'),
                 kwargs.get('direction', 'incoming'),
                 kwargs.get('cm_id'),
                 kwargs.get('hash_size', 1),
                 kwargs.get('transport_codes'))
            )

    def get_echoes_for_message(self, pkt_payload: str) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM echoes WHERE pkt_payload = ? ORDER BY received_at ASC, id ASC",
                (pkt_payload,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_echoes_for_payloads(self, payloads: List[str]) -> Dict[str, List[Dict]]:
        """Batch-fetch echoes for many pkt_payloads with chunked IN queries.

        Returns {pkt_payload: [echo dicts ordered by received_at]}. The
        received_at column has one-second resolution, so ties are broken by
        id to keep the order the copies were actually heard in — the first
        one is the copy the firmware delivered.
        Chunked at 500 to stay under SQLite's host-parameter limit."""
        result: Dict[str, List[Dict]] = {}
        if not payloads:
            return result
        with self._connect() as conn:
            for i in range(0, len(payloads), 500):
                chunk = payloads[i:i + 500]
                placeholders = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"""SELECT * FROM echoes WHERE pkt_payload IN ({placeholders})
                        ORDER BY received_at ASC, id ASC""",
                    chunk
                ).fetchall()
                for r in rows:
                    result.setdefault(r['pkt_payload'], []).append(dict(r))
        return result

    def insert_path(self, contact_pubkey: str, **kwargs) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO paths (contact_pubkey, pkt_payload, path, snr, path_len)
                   VALUES (?, ?, ?, ?, ?)""",
                (contact_pubkey,
                 kwargs.get('pkt_payload'),
                 kwargs.get('path'),
                 kwargs.get('snr'),
                 kwargs.get('path_len'))
            )
