"""User-configured DM routing paths.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import logging
from typing import Optional, List, Dict


from app.storage.connection import ConnectionProvider



def _normalize_path_hex(path_hex: str) -> str:
    """Store routing paths in one shape so duplicates compare equal."""
    return (path_hex or '').strip().lower()

logger = logging.getLogger(__name__)


class ContactPathRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def get_contact_paths(self, contact_pubkey: str) -> List[Dict]:
        """Get all configured paths for a contact, ordered by sort_order."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM contact_paths
                   WHERE contact_pubkey = ?
                   ORDER BY sort_order ASC, id ASC""",
                (contact_pubkey.lower(),)
            ).fetchall()
            return [dict(r) for r in rows]

    def find_contact_path(self, contact_pubkey: str, path_hex: str,
                          hash_size: int = 1,
                          exclude_id: Optional[int] = None) -> Optional[Dict]:
        """Find a configured path with the same route, or None.

        The route is the hex plus the hash size - the same bytes read with a
        different hash size are a different set of hops, so both are compared.
        """
        sql = """SELECT * FROM contact_paths
                 WHERE contact_pubkey = ? AND path_hex = ? AND hash_size = ?"""
        params = [contact_pubkey.lower(), _normalize_path_hex(path_hex), hash_size]
        if exclude_id is not None:
            sql += " AND id != ?"
            params.append(exclude_id)
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def add_contact_path(self, contact_pubkey: str, path_hex: str,
                         hash_size: int = 1, label: str = '',
                         is_primary: bool = False) -> int:
        """Add a new path for a contact. Returns the new row ID."""
        pk = contact_pubkey.lower()
        path_hex = _normalize_path_hex(path_hex)
        with self._connect() as conn:
            if is_primary:
                conn.execute(
                    "UPDATE contact_paths SET is_primary = 0 WHERE contact_pubkey = ?",
                    (pk,)
                )
            # Auto-assign sort_order as max+1
            row = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 AS next_order FROM contact_paths WHERE contact_pubkey = ?",
                (pk,)
            ).fetchone()
            next_order = row['next_order'] if row else 0
            cursor = conn.execute(
                """INSERT INTO contact_paths
                   (contact_pubkey, path_hex, hash_size, label, is_primary, sort_order)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (pk, path_hex, hash_size, label, 1 if is_primary else 0, next_order)
            )
            return cursor.lastrowid

    def update_contact_path(self, path_id: int, contact_pubkey: Optional[str] = None,
                            **kwargs) -> bool:
        """Update fields on a contact path (path_hex, hash_size, label, is_primary);
        with ``contact_pubkey`` only a path of that contact (J10)."""
        allowed = {'path_hex', 'hash_size', 'label', 'is_primary', 'sort_order'}
        updates = {k: v for k, v in kwargs.items() if k in allowed}
        if not updates:
            return False
        if 'path_hex' in updates:
            updates['path_hex'] = _normalize_path_hex(updates['path_hex'])
        with self._connect() as conn:
            if not self._is_of(conn, path_id, contact_pubkey):
                return False
            # If setting as primary, clear others first
            if updates.get('is_primary'):
                row = conn.execute(
                    "SELECT contact_pubkey FROM contact_paths WHERE id = ?", (path_id,)
                ).fetchone()
                if row:
                    conn.execute(
                        "UPDATE contact_paths SET is_primary = 0 WHERE contact_pubkey = ?",
                        (row['contact_pubkey'],)
                    )
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            values = list(updates.values()) + [path_id]
            cursor = conn.execute(
                f"UPDATE contact_paths SET {set_clause} WHERE id = ?", values
            )
            return cursor.rowcount > 0

    @staticmethod
    def _is_of(conn, path_id: int, contact_pubkey: Optional[str]) -> bool:
        return contact_pubkey is None or conn.execute(
            "SELECT 1 FROM contact_paths WHERE id = ? AND contact_pubkey = ?",
            (path_id, contact_pubkey.lower())).fetchone() is not None

    def delete_contact_path(self, path_id: int, contact_pubkey: Optional[str] = None) -> bool:
        """Delete a single configured path; with ``contact_pubkey`` only one of
        that contact."""
        with self._connect() as conn:
            if not self._is_of(conn, path_id, contact_pubkey):
                return False
            cursor = conn.execute(
                "DELETE FROM contact_paths WHERE id = ?", (path_id,)
            )
            return cursor.rowcount > 0

    def delete_all_contact_paths(self, contact_pubkey: str) -> int:
        """Delete all configured paths for a contact. Returns count deleted."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM contact_paths WHERE contact_pubkey = ?",
                (contact_pubkey.lower(),)
            )
            return cursor.rowcount

    def reorder_contact_paths(self, contact_pubkey: str, path_ids: List[int]) -> bool:
        """Set sort_order based on the order of IDs in the list."""
        pk = contact_pubkey.lower()
        with self._connect() as conn:
            for order, pid in enumerate(path_ids):
                conn.execute(
                    "UPDATE contact_paths SET sort_order = ? WHERE id = ? AND contact_pubkey = ?",
                    (order, pid, pk)
                )
            return True

    def get_primary_contact_path(self, contact_pubkey: str) -> Optional[Dict]:
        """Get the primary path (or first by sort_order if none marked primary)."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM contact_paths
                   WHERE contact_pubkey = ?
                   ORDER BY is_primary DESC, sort_order ASC
                   LIMIT 1""",
                (contact_pubkey.lower(),)
            ).fetchone()
            return dict(row) if row else None
