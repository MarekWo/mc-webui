"""Whether long database work (backup, migration, compaction) is under way.

While create_app() upgrades a large database nothing serves requests;
app/web/startup.py answers /health for as long as work is reported here.
Bounded by MAX_SECONDS: past that a stuck upgrade looks as stuck as it is.
"""

import threading
import time
from contextlib import contextmanager
from typing import Optional

MAX_SECONDS = 2 * 3600

_lock = threading.Lock()
_depth = 0
_since = 0.0
_what = ''


@contextmanager
def working(what: str):
    global _depth, _since, _what
    with _lock:
        if _depth == 0:
            _since = time.monotonic()
        _depth += 1
        _what = what
    try:
        yield
    finally:
        with _lock:
            _depth -= 1


def current() -> Optional[str]:
    """What is being done, or None."""
    with _lock:
        if _depth and time.monotonic() - _since < MAX_SECONDS:
            return _what
    return None
