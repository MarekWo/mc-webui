"""Probes of the mesh: trace, zero-hop ping, node discovery (R15).

None of these uses the companion's single pending-request slot: a trace is
matched by its tag and node discovery is zero-hop control data with a tag.
All of them only wait, so they are cancellable (RadioService._call).

Ping: the protocol has no echo. A one-hop trace to a direct neighbour's key
prefix is the closest thing: it goes out once, the neighbour forwards it back
with the SNR it heard, and we time the round trip. Repeaters, room servers
and sensors forward unless forwarding is disabled; a companion forwards only
with client repeat on, so most companions cannot be pinged.
"""
import logging
import re
import time
from typing import Dict, Optional

from app.radio import mesh
from app.services.base import RadioService

logger = logging.getLogger(__name__)

# Trace hop hash sizes allowed by the trace packet (flags & 3: 1, 2, 4, 8 bytes).
TRACE_HASH_HEX = (2, 4, 8, 16)

# Node discovery type filter: a bitmask of 1 << ADV_TYPE (firmware tests
# filter & (1 << type)); 0xFF = every type. Only repeaters and sensors answer
# (firmware 1.19), so only those are offered to users; com and room stay accepted
# because published versions of mc-app send them.
NODE_TYPES = {'com': 1, 'chat': 1, 'rep': 2, 'repeater': 2, 'room': 3,
              'sensor': 4, 'sens': 4}


def parse_trace_path(path: str) -> str:
    """'5e,d1,e7' -> '5e,d1,e7' validated: hex hops, all one allowed size."""
    if not isinstance(path, str) or not path.strip():
        raise ValueError('Trace path is empty')
    hops = [h.strip().lower() for h in path.split(',')]
    if not all(re.fullmatch(r'[0-9a-f]+', h or '') for h in hops):
        raise ValueError('Trace path must be comma-separated hex hashes')
    sizes = {len(h) for h in hops}
    if len(sizes) != 1 or next(iter(sizes)) not in TRACE_HASH_HEX:
        raise ValueError('Every hop must have the same size: 1, 2, 4 or 8 bytes')
    if len(hops) > 64:
        raise ValueError('Trace path is too long')
    return ','.join(hops)


def node_type_mask(type_filter: Optional[str]) -> int:
    if not type_filter:
        return 0xFF
    t = NODE_TYPES.get(type_filter.lower())
    if t is None:
        raise ValueError(f'Unknown node type {type_filter!r} (rep, sensor)')
    return 1 << t


class ProbeService(RadioService):

    def __init__(self, radio, find_contact=None, hash_size=None):
        super().__init__(radio, logger)
        self._find_contact = find_contact
        self._hash_size = hash_size or (lambda: 1)

    def trace(self, path: str, op=None) -> Dict:
        """Trace along ``path``; the TRACE_DATA payload (``path`` = hops with SNR)."""
        path = parse_trace_path(path)
        self._require_connected()
        return self._call('Trace', lambda: mesh.trace(self.mc, path), timeout=120, op=op)

    def ping(self, name_or_key: str, op=None) -> Dict:
        """One-hop trace to a direct neighbour: SNR there and back, round trip."""
        self._require_connected()
        contact = self._find_contact(name_or_key) if self._find_contact else None
        if not contact:
            raise LookupError(f"Contact '{name_or_key}' not found")
        key = contact.get('public_key') or ''
        size = {1: 1, 2: 2, 3: 4}.get(self._hash_size(), 1)
        prefix = key[:size * 2]
        flags = {1: 0, 2: 1, 4: 2}[size]
        started = time.monotonic()
        try:
            data = self._call('Ping', lambda: mesh.trace(self.mc, prefix, flags=flags),
                              timeout=20, op=op)
        except TimeoutError as e:
            if str(e) == mesh.RADIO_SILENT:
                raise                              # says nothing about the neighbour
            raise type(e)(f"No answer from {contact.get('adv_name') or key[:12]}: not a direct "
                          f"neighbour, or it does not forward (companions forward only with "
                          f"client repeat on)") from None
        rtt_ms = int((time.monotonic() - started) * 1000)
        hops = data.get('path') or []
        return {
            'target': key, 'name': contact.get('adv_name'), 'hash': prefix,
            'snr_there': hops[0].get('snr') if hops else None,
            'snr_back': hops[-1].get('snr') if len(hops) > 1 else None,
            'rtt_ms': rtt_ms,
        }

    def discover_nodes(self, type_filter: Optional[str] = None, op=None) -> list:
        """Zero-hop node discovery; the DISCOVER_RESPONSE payloads."""
        mask = node_type_mask(type_filter)
        self._require_connected()
        return self._call('Node discovery', lambda: mesh.discover_nodes(self.mc, mask),
                          timeout=45, op=op)
