"""Echoes heard back, ACK rows and observed DM paths.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import logging
from typing import Dict, Iterable, List, Optional


from app.storage.connection import ConnectionProvider
from app.storage.radio_db.events import EventLog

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

    def claim_ack(self, dm_id: int, expected_ack: str) -> Optional[Dict]:
        """Give the newest ACK of this code that is nobody's to a DM; the row,
        None when there is none."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM acks WHERE expected_ack = ? AND dm_id IS NULL
                   ORDER BY id DESC LIMIT 1""", (expected_ack,)).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE acks SET dm_id = ? WHERE id = ?", (dm_id, row['id']))
            return dict(row)

    def insert_echo(self, pkt_payload: str, **kwargs) -> None:
        """Store a heard repeat, linked to its channel message when it is known.

        cm_id comes from the sender's correlation (our own messages) or from
        the payload (received ones, R12). A message gets one coalesced
        'message.echoes_changed' event, not one per repeat (Marek, 2026-11-28).
        """
        with self._connect() as conn:
            cm_id = kwargs.get('cm_id')
            dm_id = kwargs.get('dm_id')
            if dm_id is not None:
                cm_id = None            # a DM copy (T23): never a channel message
            elif cm_id is None and pkt_payload:
                row = conn.execute("SELECT id FROM channel_messages WHERE pkt_payload = ? "
                                   "ORDER BY id LIMIT 1", (pkt_payload,)).fetchone()
                cm_id = row[0] if row else None
            conn.execute(
                """INSERT INTO echoes (pkt_payload, path, snr, direction, cm_id, hash_size,
                                       transport_codes, dm_id, rssi)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (pkt_payload,
                 kwargs.get('path'),
                 kwargs.get('snr'),
                 kwargs.get('direction', 'incoming'),
                 cm_id,
                 kwargs.get('hash_size', 1),
                 kwargs.get('transport_codes'),
                 dm_id,
                 kwargs.get('rssi'))
            )
            if cm_id is not None:
                EventLog(self._provider).append(conn, 'message.echoes_changed', 'channel_message',
                                                cm_id, coalesce=True)
            if dm_id is not None:
                from app.storage.radio_db.event_map import _dm_conv
                EventLog(self._provider).append(conn, 'message.echoes_changed', 'direct_message',
                                                dm_id, coalesce=True,
                                                conversation=_dm_conv(conn, dm_id))

    def get_echoes_for_dm(self, dm_id: int, limit: Optional[int] = None) -> List[Dict]:
        """The heard copies of an incoming DM's packet (T23), in the order heard."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM echoes WHERE dm_id = ? ORDER BY received_at ASC, id ASC LIMIT ?",
                (dm_id, -1 if limit is None else limit)).fetchall()
            return [dict(r) for r in rows]

    def dm_echo_summaries(self, dm_ids: List[int]) -> Dict[int, Dict]:
        """{dm_id: {'count', 'rssi' (of the first copy), 'pkt_payload'}} of
        the incoming DMs whose packet was correlated (T23)."""
        result: Dict[int, Dict] = {}
        with self._connect() as conn:
            for i in range(0, len(dm_ids), 500):
                chunk = dm_ids[i:i + 500]
                rows = conn.execute(
                    f"""SELECT d.id, d.pkt_payload,
                          (SELECT COUNT(*) FROM echoes e WHERE e.dm_id = d.id) AS n,
                          (SELECT e.rssi FROM echoes e WHERE e.dm_id = d.id
                            ORDER BY e.received_at ASC, e.id ASC LIMIT 1) AS rssi
                        FROM direct_messages d
                        WHERE d.id IN ({",".join("?" * len(chunk))})
                          AND d.direction = 'in' AND d.pkt_payload IS NOT NULL""",
                    chunk).fetchall()
                for r in rows:
                    result[r['id']] = {'count': r['n'], 'rssi': r['rssi'],
                                       'pkt_payload': r['pkt_payload']}
        return result

    def get_echoes_for_message(self, pkt_payload: str, limit: Optional[int] = None) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM echoes WHERE pkt_payload = ? ORDER BY received_at ASC, id ASC "
                "LIMIT ?", (pkt_payload, -1 if limit is None else limit)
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

    def echo_summaries(self, payloads: List[str],
                       first_hops_for: Optional[Iterable[str]] = None) -> Dict[str, Dict]:
        """{pkt_payload: {'count', 'transport_codes' (of the first copy that
        carries any, or None)}}: what a page of messages needs, without
        reading every echo. Ordered as get_echoes_for_payloads.

        For the payloads in ``first_hops_for`` (own messages) also
        ``first_hops``: the distinct first hops of the copies heard, upper
        case, in the order heard, each cut to the hash size of the first copy
        (the web UI's echo badge, ``echoRepeaters`` of mc-app)."""
        result: Dict[str, Dict] = {}
        with self._connect() as conn:
            for i in range(0, len(payloads), 500):
                chunk = payloads[i:i + 500]
                rows = conn.execute(
                    f"""SELECT e.pkt_payload, COUNT(*) AS n,
                          (SELECT f.transport_codes FROM echoes f
                            WHERE f.pkt_payload = e.pkt_payload AND f.transport_codes <> ''
                            ORDER BY f.received_at ASC, f.id ASC LIMIT 1) AS codes
                        FROM echoes e WHERE e.pkt_payload IN ({",".join("?" * len(chunk))})
                        GROUP BY e.pkt_payload""", chunk).fetchall()
                for r in rows:
                    result[r['pkt_payload']] = {'count': r['n'], 'transport_codes': r['codes']}
            wanted = sorted({p for p in (first_hops_for or ()) if p in result})
            for i in range(0, len(wanted), 500):
                chunk = wanted[i:i + 500]
                rows = conn.execute(
                    f"""SELECT pkt_payload, path, hash_size FROM echoes
                        WHERE pkt_payload IN ({",".join("?" * len(chunk))})
                        ORDER BY received_at ASC, id ASC""", chunk).fetchall()
                sizes: Dict[str, int] = {}
                for r in rows:
                    entry = result[r['pkt_payload']]
                    hops = entry.setdefault('first_hops', [])
                    size = sizes.setdefault(r['pkt_payload'], r['hash_size'] or 1)
                    path = (r['path'] or '').upper()
                    if path and path[:2 * size] not in hops:
                        hops.append(path[:2 * size])
                for p in chunk:
                    result[p].setdefault('first_hops', [])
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
