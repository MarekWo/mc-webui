"""Thread budget of the server (ADR-006 decision 2, revised 2026-11-30).

Under gunicorn gthread every request holds a worker thread, and an open
WebSocket (Socket.IO or /api/v1/ws) or a long-polling GET holds one for as long
as it lasts. The budget, for the default 192 threads (started as needed):

- 104 for long-lived connections (``limiter``); viewers and anonymous clients
  together get at most half of that (``non_owners``);
- 88 reserved: 24 for requests without a valid credential and 16 waiting for
  one of those places, 8 for logging in and pairing (a pool of its own: those
  answers are small, so a slow reader cannot hold them), 16 for requests of
  viewers (app/web/gate.py); 8 for /api/v1/ws sockets before their auth frame
  (app/api/v1/ws.py); so 16 are left for the owner, whatever the rest does.

Past a limit the answer is "busy" (HTTP 503; /api/v1/ws: close 1013). What a
thread never waits for is the request itself: app/web/worker.py reads it
before a thread takes it.
"""

import ipaddress
import os
import threading

DEFAULT_THREADS = 192
HTTP_RESERVE = 88           # threads never used by long-lived connections

# A body up to this size is complete before a thread takes the request
# (app/web/worker.py); only the owner may send more.
PREREAD_BODY = 64 * 1024


def _threads() -> int:
    return int(os.environ.get('MC_GUNICORN_THREADS', DEFAULT_THREADS) or DEFAULT_THREADS)


def http_reserve() -> int:
    return min(HTTP_RESERVE, max(1, _threads() // 2))


def _part(elevenths: int) -> int:
    return max(1, http_reserve() * elevenths // 11)


def default_limit() -> int:
    return int(os.environ.get('MC_MAX_LONG_LIVED') or max(1, _threads() - http_reserve()))


def anonymous_limit() -> int:
    return _part(3)


def waiting_limit() -> int:
    return _part(2)


def login_limit() -> int:
    return _part(1)


def viewer_limit() -> int:
    return _part(2)


def pre_auth_limit() -> int:
    return _part(1)


def address_key(address) -> str:
    """What counts as one client address: an IPv6 host has a whole /64."""
    try:
        ip = ipaddress.ip_address((address or '').split('%')[0])
    except ValueError:
        return address or '?'
    if ip.version == 6 and ip.ipv4_mapped is None:
        return str(ipaddress.ip_network((ip, 64), strict=False))
    return str(getattr(ip, 'ipv4_mapped', None) or ip)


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

    def acquire(self, key, limit: int = None) -> bool:
        with self._lock:
            n = self._counts.get(key, 0)
            if n >= (self.limit if limit is None else limit):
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


# Long-lived connections of viewers and anonymous (demo) clients, key 'all':
# at most half of the shared limit.
non_owners = CountLimiter(1 << 30)


def non_owner_limit() -> int:
    return max(1, limiter.limit // 2)
