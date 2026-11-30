"""Flood-scope regions and the region of each channel.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import logging
from typing import Optional, List, Dict


from app.storage.connection import ConnectionProvider
from app.storage.radio_db.events import EventLog

logger = logging.getLogger(__name__)


class RegionRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider
        self._events = EventLog(provider)

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def create_region(self, name: str, key_hex: str) -> int:
        """Insert a new region. Raises sqlite3.IntegrityError on duplicate name."""
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO regions (name, key_hex) VALUES (?, ?)""",
                (name, key_hex)
            )
            return cursor.lastrowid

    def list_regions(self) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM regions ORDER BY name COLLATE NOCASE"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_region(self, region_id: int) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM regions WHERE id = ?", (region_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_region_by_name(self, name: str) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM regions WHERE name = ?", (name,)
            ).fetchone()
            return dict(row) if row else None

    def delete_region(self, region_id: int) -> bool:
        """Delete a region; the channels scoped to it lose their scope (cascade),
        each with its event (G6)."""
        with self._connect() as conn:
            channels = [r['channel_id'] for r in conn.execute(
                """SELECT DISTINCT ch.channel_id FROM channel_scopes cs
                   JOIN channels ch ON ch.idx = cs.channel_idx
                   WHERE cs.region_id = ? AND ch.channel_id IS NOT NULL""", (region_id,))]
            cursor = conn.execute("DELETE FROM regions WHERE id = ?", (region_id,))
            if cursor.rowcount <= 0:
                return False
            for cid in channels:
                self._prefs_changed(conn, cid)
            self._events.append(conn, 'region.removed', 'region', region_id)
            return True

    def _prefs_changed(self, conn, channel_id: str) -> None:
        self._events.append(conn, 'channel.prefs_changed', 'channel', channel_id, coalesce=True)

    def set_channel_region(self, channel_id: str, region: Optional[str]) -> None:
        """The region (by name; None for none) of a channel by its stable id, in
        one job: LookupError without such a channel, ValueError without such a
        region."""
        with self._connect() as conn:
            row = conn.execute("SELECT idx FROM channels WHERE channel_id = ? ORDER BY idx LIMIT 1",
                               (channel_id,)).fetchone()
            if row is None:
                raise LookupError(f'No channel {channel_id}')
            region_id = None
            if region is not None:
                found = conn.execute("SELECT id FROM regions WHERE name = ?", (region,)).fetchone()
                if found is None:
                    raise ValueError('region must be the name of an existing region, or null')
                region_id = found['id']
            self.set_channel_scope(row['idx'], region_id)
            self._prefs_changed(conn, channel_id)

    def set_default_region(self, region_id: Optional[int]) -> None:
        """Clear any existing default, then set the given region as default.

        Passing None clears the default flag on all regions.
        """
        with self._connect() as conn:
            conn.execute("UPDATE regions SET is_default = 0, updated_at = datetime('now') WHERE is_default = 1")
            if region_id is not None:
                conn.execute(
                    "UPDATE regions SET is_default = 1, updated_at = datetime('now') WHERE id = ?",
                    (region_id,)
                )

    def get_default_region(self) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM regions WHERE is_default = 1 LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

    def set_channel_scope(self, channel_idx: int, region_id: Optional[int]) -> None:
        """Set or clear the region mapping for a channel.

        region_id=None removes the mapping (firmware default will apply).
        """
        with self._connect() as conn:
            if region_id is None:
                conn.execute("DELETE FROM channel_scopes WHERE channel_idx = ?", (channel_idx,))
            else:
                conn.execute(
                    """INSERT INTO channel_scopes (channel_idx, region_id)
                       VALUES (?, ?)
                       ON CONFLICT(channel_idx) DO UPDATE SET
                           region_id = excluded.region_id,
                           updated_at = datetime('now')""",
                    (channel_idx, region_id)
                )

    def get_channel_scope(self, channel_idx: int) -> Optional[Dict]:
        """Return the region dict assigned to this channel, or None."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT r.id AS region_id, r.name, r.key_hex, r.is_default
                   FROM channel_scopes cs
                   JOIN regions r ON r.id = cs.region_id
                   WHERE cs.channel_idx = ?""",
                (channel_idx,)
            ).fetchone()
            return dict(row) if row else None

    def get_all_channel_scopes(self) -> Dict[int, Dict]:
        """Bulk-load the full channel->region mapping for UI rendering."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT cs.channel_idx, r.id AS region_id, r.name, r.key_hex, r.is_default
                   FROM channel_scopes cs
                   JOIN regions r ON r.id = cs.region_id"""
            ).fetchall()
            return {r['channel_idx']: dict(r) for r in rows}
