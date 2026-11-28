"""Key-value app settings.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import logging
from typing import Optional


from app.storage.connection import ConnectionProvider

logger = logging.getLogger(__name__)


class SettingsRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def get_setting(self, key: str) -> Optional[str]:
        """Get a setting value (JSON string) by key."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
            return row['value'] if row else None

    def set_setting(self, key: str, value: str) -> None:
        """Set a setting value (JSON string)."""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO app_settings (key, value)
                   VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                       value = excluded.value,
                       updated_at = datetime('now')""",
                (key, value)
            )

    def get_setting_json(self, key: str, default=None):
        """Get a setting, JSON-decoded. Returns default if not found."""
        import json
        raw = self.get_setting(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return default

    def set_setting_json(self, key: str, value) -> None:
        """Set a setting, JSON-encoding the value."""
        import json
        self.set_setting(key, json.dumps(value, ensure_ascii=False))
