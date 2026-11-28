"""Database file backups taken before a schema migration (R4).

The SQLite backup API reads through a connection, so rows still sitting in
the WAL are included. Pre-migrate backups go next to the nightly ones in
``backups/`` and are named ``<stem>.<YYYY-MM-DD_HHMMSS>.pre-vNNNN.db``: never
the nightly ``<stem>.<YYYY-MM-DD>.db`` name, and the nightly retention cleanup
leaves them alone; only the newest few per database are kept.
"""

import logging
import shutil
from datetime import datetime
from pathlib import Path

from app.storage.connection import open_connection

logger = logging.getLogger(__name__)

PRE_MIGRATE_MARK = '.pre-v'
PRE_MIGRATE_KEEP = 3


class InsufficientSpace(OSError):
    """Not enough free disk space for a safety backup."""


def backup_to(src: Path, dest: Path) -> Path:
    source = open_connection(src)
    target = open_connection(dest)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    return dest


def is_pre_migrate_backup(path: Path) -> bool:
    return PRE_MIGRATE_MARK in Path(path).name


def _needed_bytes(db_path: Path) -> int:
    size = 0
    for p in (db_path, db_path.with_name(db_path.name + '-wal')):
        if p.exists():
            size += p.stat().st_size
    return int(size * 1.1)


def pre_migrate_backup(db_path: Path, backup_dir: Path, to_version: int,
                       keep: int = PRE_MIGRATE_KEEP) -> Path:
    db_path, backup_dir = Path(db_path), Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    needed = _needed_bytes(db_path)
    free = shutil.disk_usage(backup_dir).free
    if free < needed:
        raise InsufficientSpace(
            f'Not enough free space in {backup_dir} for a backup before the database upgrade: '
            f'need {needed // 2**20 + 1} MB, have {free // 2**20} MB')

    stamp = datetime.now().strftime('%Y-%m-%d_%H%M%S')
    dest = backup_dir / f'{db_path.stem}.{stamp}{PRE_MIGRATE_MARK}{to_version:04d}.db'
    backup_to(db_path, dest)
    logger.warning(f'Backup before database upgrade to schema v{to_version}: {dest}')

    mine = sorted(backup_dir.glob(f'{db_path.stem}.*{PRE_MIGRATE_MARK}*.db'),
                  key=lambda p: p.name, reverse=True)
    for old in mine[keep:]:
        try:
            old.unlink()
            logger.info(f'Removed old pre-upgrade backup: {old.name}')
        except OSError as e:
            logger.warning(f'Could not remove {old}: {e}')
    return dest
