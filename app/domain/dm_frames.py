"""Which heard TXT_MSG frame an incoming DM came in (T23, /api/v1 revision 13).

The firmware pushes every received packet as RX_LOG_DATA before it decrypts
anything, and hands over a DM later (CONTACT_MSG_RECV) with only its SNR and
raw path_len byte. The DM's ciphertext is under a secret only the radio holds,
so the first copy is matched on what both sides carry:

- addressed to us (dest hash = our key's first byte; the caller filters),
- from the sender (src hash = the first byte of its key prefix),
- the same route: a direct-routed DM (path_len 0xFF in the event) arrives
  with no path; a flood one with the raw path_len byte the event repeats,
- the same SNR (both are the same int8 / 4 reading of the first copy),
- the newest such frame of the last ``WINDOW`` seconds.

Its payload hex is the same in every copy, so later copies are matched
exactly (``owner``). A DM queued while nothing was connected has no frame
and stays unmatched; unmatched frames expire. Pure: the radio loop owns one.
"""

import time
from typing import Dict, List, Optional, Tuple

WINDOW = 30           # seconds a frame waits for its DM event
KNOWN_FOR = 120       # seconds later copies of a matched DM are recognised
MAX_FRAMES = 64

_ROUTE_DIRECT = (0x02, 0x03)          # DIRECT, TRANSPORT_DIRECT


class DmFrameMatcher:

    def __init__(self, clock=time.time):
        self._clock = clock
        self._frames: List[Dict] = []
        self._known: Dict[str, Tuple[int, float]] = {}   # payload -> (dm_id, until)

    def clear(self) -> None:
        """The link went down: what was heard before cannot be told apart."""
        self._frames.clear()

    def _prune(self, now: float) -> None:
        self._frames = [f for f in self._frames if now - f['at'] <= WINDOW][-MAX_FRAMES:]
        self._known = {p: v for p, v in self._known.items() if v[1] >= now}

    def owner(self, payload: str) -> Optional[int]:
        """The DM a later copy belongs to, or None."""
        known = self._known.get(payload)
        return known[0] if known and known[1] >= self._clock() else None

    def add(self, frame: Dict) -> None:
        """A heard TXT_MSG frame addressed to us: {payload, path, path_len_raw,
        route_type, snr, rssi, hash_size, transport_codes}."""
        now = self._clock()
        self._prune(now)
        self._frames.append({**frame, 'at': now})

    def take(self, sender_prefix: str, path_len, snr) -> List[Dict]:
        """The frames of the DM just received, the matched copy and the copies of
        it heard so far, in the order heard; [] when none matches. They leave
        the buffer either way."""
        now = self._clock()
        self._prune(now)
        src = (sender_prefix or '')[:2].lower()
        if len(src) != 2 or snr is None or path_len is None:
            return []
        hit = None
        for f in reversed(self._frames):
            if f['payload'][2:4] != src or f['snr'] != snr:
                continue
            if path_len == 0xFF:
                if f['route_type'] in _ROUTE_DIRECT and f['path_len_raw'] & 0x3F == 0:
                    hit = f
                    break
            elif f['route_type'] not in _ROUTE_DIRECT and f['path_len_raw'] == path_len:
                hit = f
                break
        if hit is None:
            return []
        copies = [f for f in self._frames if f['payload'] == hit['payload']]
        self._frames = [f for f in self._frames if f['payload'] != hit['payload']]
        return copies

    def remember(self, payload: str, dm_id: int) -> None:
        self._known[payload] = (dm_id, self._clock() + KNOWN_FOR)
