"""Channel slots: list, create, join, remove (stage 3, R9; grows with R10/R12).

Moved from app/meshcore/cli.py. The device commands (``get_channel_info``,
``set_channel``, ``remove_channel``) are still on the facade; this owns the
rules on top (free-slot search, slot 0 is Public).
"""
import logging
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)


class ChannelsService:

    def __init__(self, radio, db):
        self._radio = radio
        self._db = db   # callable -> Database

    def list(self) -> List[Dict]:
        """Configured channels from the local cache, by slot.

        The channels table is kept in step with the device by
        _load_channel_secrets() on connect, set_channel()/remove_channel() and
        the per-send refresh. Iterating device slots here used to cost 40 USB
        round-trips per /api/channels hit and returned only "Public" when the
        firmware stalled mid-iteration. The DB is the authoritative cache.
        """
        channels = [
            {'index': row['idx'], 'name': row['name'] or '', 'key': row['secret'] or ''}
            for row in self._db().get_channels()
            if row.get('name')
        ]
        channels.sort(key=lambda c: c['index'])
        return channels

    def create(self, name: str) -> Tuple[bool, str]:
        """Create a channel in the first free slot (1+; slot 0 is Public)."""
        dm = self._radio
        for idx in range(1, dm._max_channels):
            info = dm.get_channel_info(idx)
            if not info or not info.get('name'):
                result = dm.set_channel(idx, name)
                if result['success']:
                    return True, f"Channel '{name}' created at slot {idx}"
                return False, result.get('error', 'Failed')
        return False, "No free channel slots available"

    def join(self, index: int, name: str, key: Optional[str] = None) -> Dict:
        secret = bytes.fromhex(key) if key else None
        return self._radio.set_channel(index, name, secret)

    def remove(self, index: int) -> Dict:
        if index == 0:
            return {'success': False, 'error': "Cannot remove Public channel (channel 0)"}
        return self._radio.remove_channel(index)
