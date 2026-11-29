"""The server-level database (R5): state that belongs to this server, not to a
radio, so it survives a radio swap. Opened once, never re-pointed.

Lives in MC_CONFIG_DIR/server/ by default (config.server_db_path): outside the
directory whose *.db files startup scans for the radio database, and with its
own server/backups/ that the backup list and download route never show.
"""

from pathlib import Path
from typing import Optional

from app.storage.connection import ConnectionProvider
from app.storage.migrations.runner import discover, migrate
from app.storage.server_db.auth import AuthRepository
from app.storage.server_db.registry import RadioRegistryRepository
from app.storage.writer import DatabaseWriter

SERVER_MIGRATIONS = discover('app.storage.migrations.server')


class ServerDatabase:
    def __init__(self, path: Path, backup_dir: Optional[Path] = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.backup_dir = Path(backup_dir) if backup_dir else self.path.parent / 'backups'
        self._provider = ConnectionProvider(lambda: self.path)
        self._writer = DatabaseWriter('server-db-writer', self._provider.open)
        self._provider.writer = self._writer
        self.schema_version = migrate(self.path, SERVER_MIGRATIONS,
                                      backup_dir=self.backup_dir).to_version
        self.radios = RadioRegistryRepository(self._provider)
        self.auth = AuthRepository(self._provider)

    def close(self, timeout: float = 2.0) -> bool:
        return self._writer.stop(timeout)
