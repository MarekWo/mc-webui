"""Shared plumbing for services that talk to the radio (stage 3, R7)."""
import concurrent.futures
import logging
import threading
import time

from app.radio.commands import NotConnected, RadioError, RadioTimeout
from app.services.operations import OperationCancelled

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

    def _call(self, label: str, command, timeout: float, op=None):
        """Like _run, for a coroutine that only waits on the mesh (trace,
        discovery, telemetry...), never for a send with side effects: the
        wait can be cancelled through ``op`` and a timeout cancels the task
        on the loop instead of leaving it running (R15)."""
        submit = getattr(self._radio, 'submit', None)
        if submit is None:
            return self._run(label, command, timeout)
        if op is not None:
            op.check_cancelled()
        future = submit(command())
        if op is not None:
            op.on_cancel(future.cancel)
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.CancelledError:
            raise OperationCancelled(f'{label} cancelled') from None
        except RadioTimeout as e:
            # The command gave up by itself and says on what. It is also a
            # TimeoutError: caught below it would read as our outer timeout.
            self._log.error(f"{label} failed: {e}")
            raise
        except concurrent.futures.TimeoutError:
            future.cancel()
            self._log.error(f"{label} failed: no answer within {timeout:g}s")
            raise RadioTimeout(f'{label}: no answer within {timeout:g}s', timeout=timeout) from None
        except Exception as e:
            self._log.error(f"{label} failed: {e}")
            raise


class RadioBusy(RadioError):
    """The radio's one pending-request slot is held by another request."""


class RequestSlot:
    """The companion keeps ONE pending request (clearPendingReqs() on login,
    status, path discovery, telemetry and binary requests), so every request
    that waits for a reply from another node shares this lock (R15)."""

    def __init__(self, lock=None):
        self.lock = lock or threading.Lock()

    def acquire(self, wait: float, op=None, what: str = 'request') -> None:
        deadline = time.monotonic() + wait
        while True:
            if op is not None:
                op.check_cancelled()
            if self.lock.acquire(timeout=min(1.0, max(0.0, deadline - time.monotonic()))):
                return
            if time.monotonic() >= deadline:
                raise RadioBusy(f'Radio busy with another {what}; try again')

    def release(self) -> None:
        self.lock.release()
