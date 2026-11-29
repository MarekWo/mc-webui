"""Telemetry: the companion's own sensors, and requests to remote nodes (stage 3, R7).

Moved from app/device_manager.py. Repeater status/telemetry for logged-in
repeaters is the repeater service's (R8); this is the console's
``self_telemetry``, ``telemetry <name>`` and ``neighbors <name>``.
"""
import logging
from typing import Any, Dict

from app.radio.commands import RadioError, RadioTimeout, check
from app.services.base import RadioService

logger = logging.getLogger(__name__)


class TelemetryService(RadioService):

    def __init__(self, radio, slot=None):
        super().__init__(radio, logger)
        # The companion's single pending-request slot (R15; set by the facade).
        self._slot = slot

    def self_telemetry(self) -> Dict:
        """The companion's own TELEMETRY_RESPONSE payload ({'lpp': [...]} etc.)."""
        self._require_connected()
        event = check(self._run('get_self_telemetry', lambda: self.mc.commands.get_self_telemetry(), 5))
        if event and hasattr(event, 'payload'):
            return event.payload
        raise RadioError('No telemetry response')

    def _contact(self, contact_name: str):
        """By name first (2.x), then by key or key prefix (R15)."""
        self._require_connected()
        contact = self.mc.get_contact_by_name(contact_name)
        if not contact and hasattr(self._radio, 'find_contact'):
            contact, _ = self._radio.find_contact(contact_name)
        if not contact:
            raise LookupError(f"Contact '{contact_name}' not found")
        return contact

    def _request(self, label, command, op, slot_wait):
        if self._slot is not None:
            self._slot.acquire(slot_wait, op, 'mesh request')
        try:
            return self._call(label, command, timeout=30, op=op)
        finally:
            if self._slot is not None:
                self._slot.release()

    def request(self, contact_name: str, op=None, slot_wait: float = 180.0) -> Any:
        """Telemetry of a remote node: the LPP sensor list.

        meshcore's ``req_telemetry_sync`` returns the data itself (or None),
        not an Event. Until R7 it was read as an Event, so every answer was
        reported as "no response". Holds the request slot (R15).
        """
        contact = self._contact(contact_name)
        data = self._request('Telemetry request',
                             lambda: self.mc.commands.req_telemetry_sync(contact), op, slot_wait)
        if data is None:
            raise RadioTimeout('No telemetry response (timeout)')
        return data

    def neighbours(self, contact_name: str, op=None, slot_wait: float = 180.0) -> Any:
        """Neighbour table of a remote node (``req_neighbours_sync`` data, or None)."""
        contact = self._contact(contact_name)
        data = self._request('Neighbors request',
                             lambda: self.mc.commands.req_neighbours_sync(contact), op, slot_wait)
        if data is None:
            raise RadioTimeout('No neighbors response (timeout)')
        return data
