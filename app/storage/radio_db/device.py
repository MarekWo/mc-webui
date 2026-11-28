"""The radio identity row.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import logging
from typing import Optional, Dict


from app.storage.connection import ConnectionProvider

logger = logging.getLogger(__name__)


class DeviceRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def set_device_info(self, public_key: str, name: str, self_info: str = None) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO device (id, public_key, name, self_info)
                   VALUES (1, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       public_key = excluded.public_key,
                       name = excluded.name,
                       self_info = COALESCE(excluded.self_info, device.self_info)""",
                (public_key, name, self_info)
            )

    def get_device_info(self) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM device WHERE id = 1").fetchone()
            return dict(row) if row else None

    def get_public_key(self) -> Optional[str]:
        """Get device public key (used for DB filename resolution)."""
        with self._connect() as conn:
            row = conn.execute("SELECT public_key FROM device WHERE id = 1").fetchone()
            return row['public_key'] if row and row['public_key'] else None
