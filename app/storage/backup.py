"""Database file backups taken before a schema migration (R4) or a contact cleanup (T30).

The SQLite backup API reads through a connection, so rows still sitting in
the WAL are included. Pre-migrate backups go next to the nightly ones in
``backups/`` and are named ``<stem>.<YYYY-MM-DD_HHMMSS>.pre-vNNNN.db``: never
the nightly ``<stem>.<YYYY-MM-DD>.db`` name, and the nightly retention cleanup
leaves them alone; only the newest few per database are kept.

A backup is written under a ``.part`` name and renamed when complete, so an
interrupted start leaves nothing that looks like a backup. The next start of
the same upgrade reuses a backup that still equals the database, instead of
taking another one each time.
"""

import logging
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from app.storage.connection import open_connection

logger = logging.getLogger(__name__)

PRE_MIGRATE_MARK = '.pre-v'
PRE_MIGRATE_KEEP = 3
PRE_CLEANUP_MARK = '.pre-cleanup'
PRE_CLEANUP_KEEP = 3
PART = '.part'
_HEADER = 100            # the SQLite header; its counters differ in a backup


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
                       keep: int = PRE_MIGRATE_KEEP, from_version: int = 0) -> Path:
    """Back up ``db_path`` (at ``from_version``) before its upgrade to ``to_version``;
    the path of an earlier backup when that one still equals the database."""
    db_path, backup_dir = Path(db_path), Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    for left in backup_dir.glob(f'{db_path.stem}.*{PRE_MIGRATE_MARK}*.db{PART}*'):
        _remove(left, 'unfinished')
    for left in backup_dir.glob(f'{db_path.stem}.*{PRE_MIGRATE_MARK}*.db'):
        if left.stat().st_size == 0:         # cut off before the .part names
            _remove(left, 'empty')
    same = _unchanged_backup(db_path, backup_dir, to_version, from_version)
    if same is not None:
        logger.warning(f'Backup before database upgrade to schema v{to_version}: '
                       f'the one of an earlier start still equals the database: {same}')
        return same
    dest = _take(db_path, backup_dir, f'{PRE_MIGRATE_MARK}{to_version:04d}',
                 'the database upgrade')
    logger.warning(f'Backup before database upgrade to schema v{to_version}: {dest}')

    _rotate(db_path, backup_dir, to_version, keep)
    return dest


def pre_cleanup_backup(db_path: Path, backup_dir: Path, keep: int = PRE_CLEANUP_KEEP) -> Path:
    """Back up ``db_path`` before contacts are deleted in bulk (T30). The newest
    ``keep`` stay, and no longer than the nightly backups do."""
    db_path, backup_dir = Path(db_path), Path(backup_dir)
    backup_dir.mkdir(parents=True, exist_ok=True)
    dest = _take(db_path, backup_dir, PRE_CLEANUP_MARK, 'the contact cleanup')
    logger.info(f'Backup before a contact cleanup: {dest}')
    mine = sorted(backup_dir.glob(f'{db_path.stem}.*{PRE_CLEANUP_MARK}.db'),
                  key=lambda p: p.name, reverse=True)
    for old in mine[keep:]:
        _remove(old, 'old')
    return dest


def _take(db_path: Path, backup_dir: Path, mark: str, before: str) -> Path:
    """One complete backup ``<stem>.<now><mark>.db``, or none."""
    needed = _needed_bytes(db_path)
    free = shutil.disk_usage(backup_dir).free
    if free < needed:
        raise InsufficientSpace(
            f'Not enough free space in {backup_dir} for a backup before {before}: '
            f'need {needed // 2**20 + 1} MB, have {free // 2**20} MB')

    stamp = datetime.now().strftime('%Y-%m-%d_%H%M%S')
    dest = backup_dir / f'{db_path.stem}.{stamp}{mark}.db'
    part = dest.with_name(dest.name + PART)
    try:
        backup_to(db_path, part)
        os.replace(part, dest)
    except BaseException:
        for left in (part, part.with_name(part.name + '-journal')):
            if left.exists():
                _remove(left, 'unfinished')
        raise
    return dest


def _backups(db_path: Path, backup_dir: Path) -> List[Path]:
    """Complete pre-migrate backups of ``db_path``, newest first."""
    found = backup_dir.glob(f'{db_path.stem}.*{PRE_MIGRATE_MARK}*.db')
    return sorted((p for p in found if _version_of(p) is not None),
                  key=lambda p: p.name, reverse=True)


def _for_upgrade(backups: List[Path], to_version: int) -> List[Path]:
    return [p for p in backups if p.name.endswith(f'{PRE_MIGRATE_MARK}{to_version:04d}.db')]


def _version_of(path: Path) -> Optional[int]:
    """user_version from the file header; None for a file without a database
    in it (what a start interrupted before the .part names left behind)."""
    try:
        with open(path, 'rb') as f:
            head = f.read(_HEADER)
    except OSError:
        return None
    if (len(head) < _HEADER or not head.startswith(b'SQLite format 3\x00')
            or path.with_name(path.name + '-journal').exists()):
        return None
    return int.from_bytes(head[60:64], 'big')


def _unchanged_backup(db_path: Path, backup_dir: Path, to_version: int,
                      from_version: int) -> Optional[Path]:
    """A backup for the same upgrade whose pages equal the database's.

    Equality, not existence: somebody who went back to 2.x, used it and
    upgrades again must get a new backup.
    """
    candidates = [p for p in _for_upgrade(_backups(db_path, backup_dir), to_version)
                  if _version_of(p) == from_version]
    if not candidates:
        return None
    try:
        with closing(open_connection(db_path, isolation_level=None)) as conn:
            # Everything committed must be in the file that is compared
            if conn.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0] != 0:
                return None
        return next((p for p in candidates if _same_pages(db_path, p)), None)
    except (sqlite3.Error, OSError) as e:
        logger.info(f'Earlier pre-upgrade backup not compared: {e}')
        return None


def _same_pages(a: Path, b: Path) -> bool:
    if a.stat().st_size != b.stat().st_size:
        return False
    with open(a, 'rb') as fa, open(b, 'rb') as fb:
        fa.seek(_HEADER)
        fb.seek(_HEADER)
        while True:
            x, y = fa.read(1 << 20), fb.read(1 << 20)
            if x != y:
                return False
            if not x:
                return True


def _rotate(db_path: Path, backup_dir: Path, to_version: int, keep: int) -> None:
    """Keep the newest ``keep``; of this upgrade always the newest one of the
    oldest schema (the way back), whatever was taken after it."""
    mine = _backups(db_path, backup_dir)
    kept = mine[:keep]
    way_back = min(_for_upgrade(mine, to_version), key=_version_of, default=None)
    if way_back is not None and way_back not in kept:
        kept = kept[:keep - 1] + [way_back]
    for old in mine:
        if old not in kept:
            _remove(old, 'old')


def _remove(path: Path, why: str) -> None:
    try:
        path.unlink()
        logger.info(f'Removed {why} pre-upgrade backup: {path.name}')
    except OSError as e:
        logger.warning(f'Could not remove {path}: {e}')
