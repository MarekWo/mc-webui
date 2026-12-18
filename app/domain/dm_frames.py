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
exactly (``add`` returns their DM), also those heard while the DM is stored. A DM queued while nothing was connected has no frame
and stays unmatched; unmatched frames expire. Pure: the radio loop owns one.
"""

from typing import Dict, List, Optional, Tuple

WINDOW = 30           # seconds a frame waits for its DM event
KNOWN_FOR = 120       # seconds later copies of a matched DM are recognised
MAX_FRAMES = 64

_ROUTE_DIRECT = (0x02, 0x03)          # DIRECT, TRANSPORT_DIRECT
PENDING, DROPPED = -1, -2


class DmFrameMatcher:

    def __init__(self, clock):
        """``clock``: () -> unix seconds (the domain reads no clock itself)."""
        self._clock = clock
        self._frames: List[Dict] = []
        # payload -> (dm_id, until); dm_id PENDING while its DM is being stored
        # (copies heard meanwhile wait in _held), DROPPED for one never stored
        self._known: Dict[str, Tuple[int, float]] = {}
        self._held: Dict[str, List[Dict]] = {}

    def clear(self) -> None:
        """The link went down: what was heard before cannot be told apart."""
        self._frames.clear()

    def _prune(self, now: float) -> None:
        self._frames = [f for f in self._frames if now - f['at'] <= WINDOW][-MAX_FRAMES:]
        self._known = {p: v for p, v in self._known.items() if v[1] >= now}
        self._held = {p: v for p, v in self._held.items() if p in self._known}

    def add(self, frame: Dict) -> Optional[int]:
        """A heard TXT_MSG frame addressed to us: {payload, path, path_len_raw,
        route_type, snr, rssi, hash_size, transport_codes}. Returns the DM to
        store it with when that is known; otherwise it waits (for its DM, or
        for the DM being stored) or is dropped."""
        now = self._clock()
        self._prune(now)
        known = self._known.get(frame['payload'])
        if known is None:
            self._frames.append({**frame, 'at': now})
            return None
        if known[0] == PENDING:
            self._held.setdefault(frame['payload'], []).append(frame)
            return None
        return None if known[0] == DROPPED else known[0]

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
        self._known[hit['payload']] = (PENDING, now + KNOWN_FOR)
        return copies

    def remember(self, payload: str, dm_id: int) -> List[Dict]:
        """The DM is stored: later copies go with it. The copies heard while it
        was being stored, to be stored too."""
        self._known[payload] = (dm_id, self._clock() + KNOWN_FOR)
        return self._held.pop(payload, [])

    def forget(self, payload: str) -> None:
        """The DM was not stored (a CLI reply, a dropped retry): its copies go."""
        self._known[payload] = (DROPPED, self._clock() + KNOWN_FOR)
        self._held.pop(payload, None)
