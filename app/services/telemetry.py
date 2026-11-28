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

    def __init__(self, radio):
        super().__init__(radio, logger)

    def self_telemetry(self) -> Dict:
        """The companion's own TELEMETRY_RESPONSE payload ({'lpp': [...]} etc.)."""
        self._require_connected()
        event = check(self._run('get_self_telemetry', lambda: self.mc.commands.get_self_telemetry(), 5))
        if event and hasattr(event, 'payload'):
            return event.payload
        raise RadioError('No telemetry response')

    def _contact(self, contact_name: str):
        self._require_connected()
        contact = self.mc.get_contact_by_name(contact_name)
        if not contact:
            raise LookupError(f"Contact '{contact_name}' not found")
        return contact

    def request(self, contact_name: str) -> Any:
        """Telemetry of a remote node: the LPP sensor list.

        meshcore's ``req_telemetry_sync`` returns the data itself (or None),
        not an Event. Until R7 it was read as an Event, so every answer was
        reported as "no response".
        """
        contact = self._contact(contact_name)
        try:
            data = self._radio.execute(self.mc.commands.req_telemetry_sync(contact), timeout=30)
        except Exception as e:
            logger.error(f"Telemetry request failed: {e}")
            raise
        if data is None:
            raise RadioTimeout('No telemetry response (timeout)')
        return data

    def neighbours(self, contact_name: str) -> Any:
        """Neighbour table of a remote node (``req_neighbours_sync`` data, or None)."""
        contact = self._contact(contact_name)
        try:
            data = self._radio.execute(self.mc.commands.req_neighbours_sync(contact), timeout=30)
        except Exception as e:
            logger.error(f"Neighbors request failed: {e}")
            raise
        if data is None:
            raise RadioTimeout('No neighbors response (timeout)')
        return data
