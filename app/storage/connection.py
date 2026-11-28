"""SQLite connections for every database of the server.

The only place that calls sqlite3.connect(). ConnectionProvider hands out one
transaction per `with` block, on a fresh connection per call as before; R6
replaces that with a single writer connection without changing callers.
"""

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Union

PathLike = Union[str, Path]


def open_connection(path: PathLike, *, timeout: float = 10, isolation_level=''):
    """A plain connection; ``isolation_level=None`` gives autocommit."""
    return sqlite3.connect(str(path), timeout=timeout, isolation_level=isolation_level)


class ConnectionProvider:
    """Connections for one database file.

    ``path_getter`` is called on every connection, so the provider follows a
    file the owner renames or re-points (the per-radio database switch at
    device connect).
    """

    def __init__(self, path_getter: Callable[[], PathLike]):
        self._path_getter = path_getter

    @property
    def path(self) -> Path:
        return Path(self._path_getter())

    @contextmanager
    def transaction(self):
        """One transaction: commit on a clean exit, roll back on an exception."""
        conn = open_connection(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def reset(self) -> None:
        """Forget any cached connection (none yet; the R6 writer keeps one)."""
