"""RadioGateway: the single owner of the radio's asyncio loop and bridge.

Runs one asyncio loop in a background thread (named ``device-manager``, as
before) and bridges blocking callers onto it with execute(). It holds the
MeshCore connection object and the connected flag. DeviceManager is the facade
routes still talk to; it delegates these pieces here (stage 3 R3).

Thread rules: start(), execute() and stop() are called from other threads,
never from the loop itself.
"""

import asyncio
import logging
import threading
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)


class RadioGateway:
    def __init__(self, on_loop_start: Optional[Callable[[], Awaitable]] = None):
        # Coroutine factory run first on the new loop (the connect sequence).
        # Called when the loop starts, so callers can late-bind it.
        self.on_loop_start = on_loop_start
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self.mc = None              # meshcore.MeshCore instance
        self.connected = False

    def start(self) -> None:
        """Start the loop thread; the loop first runs on_loop_start()."""
        if self.thread and self.thread.is_alive():
            logger.warning("DeviceManager already running")
            return

        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(
            target=self._run_loop, daemon=True, name="device-manager"
        )
        self.thread.start()
        logger.info("DeviceManager background thread started")

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self.loop)
        if self.on_loop_start is not None:
            self.loop.run_until_complete(self.on_loop_start())
        self.loop.run_forever()

    def execute(self, coro, timeout: float = 30) -> Any:
        """Run ``coro`` on the loop from another thread and wait for its result."""
        if not self.loop or not self.loop.is_running():
            raise RuntimeError("DeviceManager event loop not running")
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return future.result(timeout=timeout)

    def disconnect_and_stop(self) -> None:
        """Disconnect the radio, stop the loop, join the thread (bounded)."""
        if self.mc and self.loop and self.loop.is_running():
            try:
                future = asyncio.run_coroutine_threadsafe(
                    self.mc.disconnect(), self.loop
                )
                future.result(timeout=5)
            except Exception as e:
                logger.warning(f"Error during disconnect: {e}")

        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.loop.stop)

        if self.thread:
            self.thread.join(timeout=5)

        self.connected = False
        self.mc = None
