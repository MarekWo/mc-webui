"""SQLite connections for every database of the server.

The only place that calls sqlite3.connect(). ConnectionProvider hands out one
transaction per `with` block, on a fresh connection per call as before; R6
replaces that with a single writer connection without changing callers.
"""

import asyncio
import logging
import sqlite3
import traceback
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Union

PathLike = Union[str, Path]

logger = logging.getLogger(__name__)

# R6: SQLite must never block the radio loop. guard_loop() is called wherever
# a thread could wait on the database; on a thread running an asyncio loop it
# records the caller (and raises when STRICT, as the test suite sets it).
STRICT_LOOP_GUARD = False
RECORD_LOOP_GUARD = False     # keep every hit in LOOP_GUARD_HITS (tests only)
LOOP_GUARD_HITS = []
_warned = set()


class DatabaseOnLoopError(RuntimeError):
    """Blocking database work attempted on a thread that runs an asyncio loop."""


def guard_loop(what: str) -> None:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    where = ''.join(traceback.format_stack(limit=16)[:-1])
    if STRICT_LOOP_GUARD or RECORD_LOOP_GUARD:
        LOOP_GUARD_HITS.append((what, where))
    if STRICT_LOOP_GUARD:
        raise DatabaseOnLoopError(f'{what} on an asyncio loop thread:\n{where}')
    key = where
    if key not in _warned:
        _warned.add(key)
        logger.warning(f'Database {what} on an asyncio loop thread (blocks the loop):\n{where}')


def open_connection(path: PathLike, *, timeout: float = 10, isolation_level=''):
    """A plain connection; ``isolation_level=None`` gives autocommit."""
    guard_loop('connection')
    return sqlite3.connect(str(path), timeout=timeout, isolation_level=isolation_level)


class ConnectionProvider:
    """Connections for one database file.

    ``path_getter`` is called on every connection, so the provider follows a
    file the owner renames or re-points (the per-radio database switch at
    device connect).
    """

    def __init__(self, path_getter: Callable[[], PathLike], writer=None):
        self._path_getter = path_getter
        # app.storage.writer.DatabaseWriter, or None (every call opens its own)
        self.writer = writer

    @property
    def path(self) -> Path:
        return Path(self._path_getter())

    def open(self):
        """A connection configured like every transaction's."""
        conn = open_connection(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def transaction(self):
        """One transaction: commit on a clean exit, roll back on an exception.

        On the writer thread it runs on the writer's long-lived connection;
        anywhere else on a short connection of its own (reads, R6).
        """
        if self.writer is not None and self.writer.in_writer_thread():
            conn = self.writer.connection()
            try:
                yield conn
                conn.commit()
            except Exception:
                try:
                    conn.rollback()
                except Exception:
                    self.writer.drop_connection()
                raise
            return
        conn = self.open()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def reset(self) -> None:
        """Close the writer's connection, e.g. before the file is renamed or re-pointed."""
        if self.writer is not None:
            self.writer.reset()
