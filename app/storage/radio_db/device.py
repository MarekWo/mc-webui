"""The radio identity row.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import json
import logging
from typing import Optional, Dict


from app.storage.connection import ConnectionProvider

logger = logging.getLogger(__name__)


def _json(value) -> Dict:
    """A stored JSON object, {} when there is none."""
    try:
        found = json.loads(value) if value else {}
    except (TypeError, ValueError):
        found = {}
    return found if isinstance(found, dict) else {}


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
                       device_info = CASE WHEN lower(device.public_key) = lower(excluded.public_key)
                                          THEN device.device_info END,
                       self_info = COALESCE(excluded.self_info, device.self_info)""",
                (public_key, name, self_info)
            )

    def update_device_info(self, public_key: str, self_info: Dict = None,
                           device_info: Dict = None) -> bool:
        """Merge what the radio ``public_key`` reported (or took) into its row;
        True when that changed something. The row of another radio stays."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM device WHERE id = 1 AND lower(public_key) = ?",
                               (public_key.lower(),)).fetchone()
            if row is None:
                return False
            stored, info = _json(row['self_info']), _json(row['device_info'])
            new = {**stored, **(self_info or {})}
            new_info = {**info, **(device_info or {})}
            name = (self_info or {}).get('name') or row['name']
            if (new, new_info, name) == (stored, info, row['name']):
                return False
            conn.execute(
                "UPDATE device SET name = ?, self_info = ?, device_info = ? WHERE id = 1",
                (name, json.dumps(new, default=str) if new else None,
                 json.dumps(new_info, default=str) if new_info else None))
            return True

    def get_device_info(self) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM device WHERE id = 1").fetchone()
            return dict(row) if row else None
