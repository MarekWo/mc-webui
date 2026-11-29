"""Starvation guard for long-lived connections (ADR-006 decision 2).

Under gunicorn gthread every open WebSocket (Socket.IO or /api/v1/ws) holds a
worker thread for its whole life. Past ``limit`` the server refuses new ones
(Socket.IO: connect refused 'busy'; plain WebSocket: close code 1013, "try
again later"), so plain HTTP always keeps some threads. A home server has a
handful of clients; this is for a reconnect storm.
"""

import os
import threading

DEFAULT_THREADS = 128
HTTP_RESERVE = 16


def default_limit() -> int:
    threads = int(os.environ.get('MC_GUNICORN_THREADS', DEFAULT_THREADS) or DEFAULT_THREADS)
    return int(os.environ.get('MC_MAX_LONG_LIVED', max(1, threads - HTTP_RESERVE)))


class ConnectionLimiter:
    def __init__(self, limit: int = None):
        self.limit = default_limit() if limit is None else limit
        self._open = set()
        self._lock = threading.Lock()

    def acquire(self, key) -> bool:
        """Count ``key`` as open; False (not counted) when the limit is reached."""
        with self._lock:
            if key in self._open:
                return True
            if len(self._open) >= self.limit:
                return False
            self._open.add(key)
            return True

    def release(self, key) -> None:
        with self._lock:
            self._open.discard(key)

    @property
    def open_count(self) -> int:
        with self._lock:
            return len(self._open)


limiter = ConnectionLimiter()


class CountLimiter:
    """At most ``limit`` open connections per key (e.g. per client address)."""

    def __init__(self, limit: int):
        self.limit = limit
        self._counts = {}
        self._lock = threading.Lock()

    def acquire(self, key) -> bool:
        with self._lock:
            n = self._counts.get(key, 0)
            if n >= self.limit:
                return False
            self._counts[key] = n + 1
            return True

    def release(self, key) -> None:
        with self._lock:
            n = self._counts.get(key, 0) - 1
            if n > 0:
                self._counts[key] = n
            else:
                self._counts.pop(key, None)

    def count(self, key) -> int:
        with self._lock:
            return self._counts.get(key, 0)
