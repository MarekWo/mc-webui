"""Backoff for login, setup and pairing attempts.

Per key (client address, or a global key), failures inside a window count;
past ``free_failures`` every further attempt must wait 2^n seconds, capped.
No hard lockout: behind a tunnel every client shares one address, and a hard
lock would let anyone lock the owner out. A browser that logged in before has a
key of its own (AuthService.known_browser_id). A success clears the key.

Callers check ``retry_after()`` BEFORE the expensive password verify.
"""

import threading
import time
from typing import Callable, Dict, List


class Backoff:
    def __init__(self, free_failures: int = 5, window: float = 15 * 60,
                 max_delay: float = 15 * 60, clock: Callable[[], float] = time.monotonic,
                 max_keys: int = 10000):
        self.free_failures = free_failures
        self.window = window
        self.max_delay = max_delay
        self._clock = clock
        self._max_keys = max_keys
        self._failures: Dict[str, List[float]] = {}
        self._lock = threading.Lock()

    def _recent(self, key, now):
        times = [t for t in self._failures.get(key, ()) if now - t < self.window]
        if times:
            self._failures[key] = times
        else:
            self._failures.pop(key, None)
        return times

    def retry_after(self, key: str) -> float:
        """Seconds the caller must still wait (0 = may try now)."""
        with self._lock:
            now = self._clock()
            times = self._recent(key, now)
            over = len(times) - self.free_failures
            if not times or over < 0:
                return 0.0
            delay = min(self.max_delay, 2.0 ** over)
            return max(0.0, times[-1] + delay - now)

    def failure(self, key: str) -> None:
        with self._lock:
            now = self._clock()
            if key not in self._failures and len(self._failures) >= self._max_keys:
                # Bounded memory: forget the stalest key.
                oldest = min(self._failures, key=lambda k: self._failures[k][-1])
                self._failures.pop(oldest, None)
            self._recent(key, now)
            self._failures.setdefault(key, []).append(now)

    def refund(self, key: str) -> None:
        """Take back the last failure: the attempt was not judged."""
        with self._lock:
            times = self._failures.get(key)
            if times:
                times.pop()
            if not times:
                self._failures.pop(key, None)

    def success(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)

    def reset(self) -> None:
        with self._lock:
            self._failures.clear()
