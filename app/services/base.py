"""Shared plumbing for services that talk to the radio (stage 3, R7)."""
import logging

from app.radio.commands import NotConnected

logger = logging.getLogger(__name__)

NOT_CONNECTED = 'Device not connected'


class RadioService:
    """Base for a service that sends commands through the radio facade.

    ``radio`` is read at call time (see app/services/__init__.py), so a
    reconnect, or a test that replaces ``radio.execute``, is seen at once.
    """

    def __init__(self, radio, log=None):
        self._radio = radio
        self._log = log or logger

    @property
    def mc(self):
        return self._radio.mc

    def _require_connected(self) -> None:
        if not self._radio.is_connected:
            raise NotConnected(NOT_CONNECTED)

    def _run(self, label: str, command, timeout: float):
        """Execute ``command()`` (a coroutine factory) on the radio loop.

        An exception is logged as ``"<label> failed: <e>"``, as the old
        DeviceManager methods did, and re-raised.
        """
        try:
            return self._radio.execute(command(), timeout=timeout)
        except Exception as e:
            self._log.error(f"{label} failed: {e}")
            raise
