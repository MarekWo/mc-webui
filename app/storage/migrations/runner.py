"""Numbered schema migrations tracked in PRAGMA user_version.

A migration is a module ``mNNNN_<name>.py`` in a migrations package with
``VERSION`` (int), ``NAME`` (str), ``upgrade(conn)`` and optionally
``REAPPLY = True``. migrate() runs every migration newer than the file's
user_version in one transaction that also sets user_version: an interrupted
upgrade leaves the file as it was, never half upgraded. A file newer than
this build is refused untouched.

``REAPPLY`` marks the baseline (0001) until 3.0 freezes it: it is idempotent
and runs on every open, as the schema script and ALTERs did before R4, so a
schema change merged from dev still reaches files already at version 1. The
other use is an idempotent backfill of rows 2.x wrote to a 3.0 file (0002).
"""

import contextlib
import importlib
import logging
import pkgutil
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, List, Optional

from app.storage import progress
from app.storage.backup import InsufficientSpace, pre_migrate_backup
from app.storage.connection import open_connection

logger = logging.getLogger(__name__)

_MODULE_RE = re.compile(r'^m(\d{4})_\w+$')


class MigrationError(RuntimeError):
    """A migration failed; the file was rolled back to its last version."""


class SchemaTooNewError(MigrationError):
    """The file was written by a newer build than this one."""


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    upgrade: Callable[[sqlite3.Connection], None]
    reapply: bool = False


@dataclass(frozen=True)
class MigrationResult:
    from_version: int
    to_version: int
    applied: List[int]
    backup: Optional[Path] = None


def discover(package: str) -> List[Migration]:
    """Load mNNNN_*.py from ``package``; versions must be 1..N with no gaps."""
    pkg = importlib.import_module(package)
    found = []
    for info in pkgutil.iter_modules(pkg.__path__):
        m = _MODULE_RE.match(info.name)
        if not m:
            continue
        mod = importlib.import_module(f'{package}.{info.name}')
        if mod.VERSION != int(m.group(1)):
            raise MigrationError(f'{info.name}: VERSION {mod.VERSION} does not match its file name')
        found.append(Migration(mod.VERSION, mod.NAME, mod.upgrade, getattr(mod, 'REAPPLY', False)))
    found.sort(key=lambda mig: mig.version)
    versions = [mig.version for mig in found]
    if versions != list(range(1, len(found) + 1)):
        raise MigrationError(f'{package}: migration versions must be 1..N without gaps, got {versions}')
    return found


def run_script(conn: sqlite3.Connection, sql: str) -> None:
    """Execute a multi-statement script inside the caller's transaction.

    executescript() would COMMIT first; this splits statements with
    sqlite3.complete_statement() (which understands trigger bodies) instead.
    """
    buf = ''
    for line in sql.splitlines(keepends=True):
        buf += line
        if sqlite3.complete_statement(buf):
            if buf.strip():
                conn.execute(buf)
            buf = ''
    if buf.strip() and not all(l.strip().startswith('--') or not l.strip() for l in buf.splitlines()):
        raise MigrationError(f'incomplete SQL statement at end of script: {buf.strip()[:80]!r}')


def user_version(path) -> int:
    conn = open_connection(path, isolation_level=None)
    try:
        return conn.execute('PRAGMA user_version').fetchone()[0]
    finally:
        conn.close()


def migrate(path, migrations: List[Migration], backup_dir=None) -> MigrationResult:
    """Bring the database at ``path`` to the newest of ``migrations``.

    With ``backup_dir``, a file that has tables and a pending migration is
    backed up first (app/storage/backup.py); no backup, no upgrade.
    """
    latest = migrations[-1].version if migrations else 0
    conn = open_connection(path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA foreign_keys=ON')
        start = conn.execute('PRAGMA user_version').fetchone()[0]
        if start > latest:
            raise SchemaTooNewError(
                f'{path}: schema version {start}, this build knows up to {latest}. '
                f'Install a newer mc-webui or restore a backup made before the upgrade.')

        backup = None
        pending = [m.version for m in migrations if m.version > start]
        has_tables = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type = 'table'").fetchone()[0] > 0
        if pending and has_tables and backup_dir is not None:
            try:
                with progress.working('backup before a database upgrade'):
                    backup = pre_migrate_backup(Path(path), Path(backup_dir), pending[-1],
                                                from_version=start)
            except (InsufficientSpace, OSError, sqlite3.Error) as e:
                raise MigrationError(f'{e} - the database was not upgraded') from e

        if not pending and not any(m.reapply for m in migrations):
            return MigrationResult(start, start, [])
        with (progress.working('database upgrade') if pending else contextlib.nullcontext()):
            applied = _apply(conn, path, migrations, start, backup)
        for mig in applied:
            logger.info(f'Migration {mig.version:04d} ({mig.name}) applied to {Path(path).name}')
        return MigrationResult(start, max(start, latest), [m.version for m in applied], backup)
    finally:
        conn.close()


def _apply(conn, path, migrations: List[Migration], start: int,
           backup: Optional[Path]) -> List[Migration]:
    """Run what is pending (and the reapplied ones) as one transaction."""
    version, applied, mig = start, [], migrations[0]
    try:
        conn.execute('BEGIN IMMEDIATE')
        for mig in migrations:
            if mig.version <= version and not mig.reapply:
                continue
            mig.upgrade(conn)
            if mig.version > version:
                applied.append(mig)
                version = mig.version
        conn.execute(f'PRAGMA user_version = {int(version)}')
        conn.execute('COMMIT')
        return applied
    except Exception as e:
        try:
            if conn.in_transaction:      # a full disk has already rolled it back
                conn.execute('ROLLBACK')
        except sqlite3.Error as undo:
            logger.error(f'Rollback after a failed migration: {undo}')
        logger.critical(f'Migration {mig.version:04d} ({mig.name}) failed on {path}: {e!r}; '
                        f'the file stays at schema version {start}'
                        + (f'; backup taken before the upgrade: {backup}' if backup else ''))
        raise MigrationError(f'migration {mig.version:04d} {mig.name} failed: {e}') from e
