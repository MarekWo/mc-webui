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
import time
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)


class RadioGateway:
    def __init__(self, on_loop_start: Optional[Callable[[], Awaitable]] = None,
                 connect: Optional[Callable[[], Awaitable]] = None,
                 publish: Optional[Callable[..., None]] = None,
                 config_source: Optional[Callable[[], Any]] = None):
        # Hooks into the owner (DeviceManager), all called late so the owner
        # and tests can replace them after construction:
        #   on_loop_start() - coroutine run first on the new loop;
        #   connect()       - one full connect attempt (transport + session);
        #   publish(t, p)   - announce device_status; None publishes nothing;
        #   config_source() - the current config (use_ble).
        self.on_loop_start = on_loop_start
        self.connect = connect
        self.publish = publish
        self._config_source = config_source
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.thread: Optional[threading.Thread] = None
        self.mc = None              # meshcore.MeshCore instance
        self.connected = False

        self._ble_keepalive_task = None   # asyncio.Task for BLE keepalive
        self._ble_permanently_failed = False  # True when all reconnect attempts exhausted
        self._liveness_task = None        # asyncio.Task for periodic rx-stale check
        # Liveness telemetry for /health/strict and the watchdog
        self._last_rx_at: float = 0.0     # unix ts of last RX_LOG_DATA / event from device

        # In-place reconnect (heals degraded long-lived TCP without container restart)
        self._reconnect_lock = threading.Lock()  # prevents concurrent force_reconnect calls
        self._last_force_reconnect_at: float = 0.0
        self._force_reconnect_cooldown_sec = 30.0  # cap reconnect attempts under fire
        # mc.disconnect() fires DISCONNECTED; our handler runs its own
        # reconnect loop, which would race with _force_reconnect_async().
        # Flip this before the manual disconnect to suppress the race.
        self._intentional_disconnect: bool = False

    @property
    def config(self):
        return self._config_source() if self._config_source else None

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

    # -- reconnect and liveness (moved verbatim from DeviceManager, R3) ------

    def touch(self) -> None:
        """Record that the device just sent something (the liveness clock)."""
        self._last_rx_at = time.time()

    async def connect_with_retry(self, max_retries: int = 10, base_delay: float = 5.0):
        """Try to connect to device, retrying on failure."""
        for attempt in range(1, max_retries + 1):
            try:
                await self.connect()
                if self.connected:
                    return  # success
            except Exception as e:
                logger.error(f"Connection attempt {attempt}/{max_retries} failed: {e}")

            if attempt < max_retries:
                delay = min(base_delay * attempt, 30.0)
                logger.info(f"Retrying in {delay:.0f}s...")
                await asyncio.sleep(delay)

        logger.error(f"Failed to connect after {max_retries} attempts")
        if self.config.use_ble:
            self._ble_permanently_failed = True
            return
        # Serial/TCP: keep trying. The liveness watcher normally starts only
        # after the first successful connection, and it is what retries after
        # a lost one; a radio that was down when the app started would
        # otherwise stay disconnected until the container is restarted.
        logger.warning("Will keep trying to connect every 60s")
        if not self._liveness_task or self._liveness_task.done():
            self._liveness_task = asyncio.ensure_future(self._liveness_watcher_loop())

    async def _ble_keepalive_loop(self):
        """Periodically send a lightweight command to detect BLE zombie connections.

        BLE connections can enter a state where notifications (reads) still
        arrive but writes silently fail.  A periodic write detects this early
        and triggers reconnection before the user encounters the problem.
        """
        BLE_KEEPALIVE_INTERVAL = 60  # seconds
        while True:
            await asyncio.sleep(BLE_KEEPALIVE_INTERVAL)
            if not self.connected or not self.mc:
                return  # stop if disconnected by other means
            try:
                await asyncio.wait_for(
                    self.mc.commands.get_bat(),
                    timeout=10,
                )
                logger.debug("BLE keepalive OK")
            except Exception as e:
                logger.warning(f"BLE keepalive failed: {e} — marking for restart")
                self.connected = False
                self._ble_permanently_failed = True
                if self.publish:
                    self.publish('device_status', {
                        'connected': False,
                    })
                return

    async def on_disconnected(self, event):
        """Handle device disconnection with auto-reconnect."""
        if self._intentional_disconnect:
            logger.debug("Device disconnected (intentional — force_reconnect in progress)")
            self.connected = False
            return
        logger.warning("Device disconnected")
        self.connected = False

        # Cancel BLE keepalive task
        if self._ble_keepalive_task and not self._ble_keepalive_task.done():
            self._ble_keepalive_task.cancel()
            self._ble_keepalive_task = None

        if self.publish:
            self.publish('device_status', {
                'connected': False,
            })

        # BLE: reconnection from inside a running container is unreliable
        # because bleak leaves stale GATT notification handles that block
        # new connections ('Notify acquired' error).  Mark as permanently
        # failed so the health check returns 503 and Docker restarts the
        # container, which gives us a clean BLE state.
        if self.config.use_ble:
            logger.error("BLE disconnected — marking permanently failed "
                         "(container restart required for clean BLE state)")
            self._ble_permanently_failed = True
            return

        # Serial/TCP: simple reconnect with backoff
        for attempt in range(1, 4):
            delay = 5 * attempt
            logger.info(f"Reconnecting in {delay}s (attempt {attempt}/3)...")
            await asyncio.sleep(delay)
            # One reconnect owner at a time (audit 10.1): the liveness watcher
            # or a route's force_reconnect may have run while we slept.
            if self.connected:
                logger.info("Already reconnected by another path; backoff stops")
                return
            if not self._reconnect_lock.acquire(blocking=False):
                logger.info("A forced reconnect is in progress; skipping this attempt")
                continue
            try:
                await self.connect()
                if self.connected:
                    logger.info("Reconnected successfully")
                    if self.publish:
                        self.publish('device_status', {
                            'connected': True,
                        })
                    return
            except Exception as e:
                logger.error(f"Reconnect attempt {attempt} failed: {e}")
            finally:
                self._reconnect_lock.release()

        logger.error("Failed to reconnect after 3 attempts")

    async def _force_reconnect_async(self) -> bool:
        """Close the current mc cleanly and run _connect() again. Returns True on success."""
        self._intentional_disconnect = True
        try:
            if self.mc:
                try:
                    await self.mc.disconnect()
                except Exception as e:
                    logger.debug(f"disconnect() during force-reconnect raised: {e}")
            self.mc = None
            self.connected = False
            if self.publish:
                self.publish('device_status', {'connected': False})
            await self.connect()
            if self.connected and self.publish:
                self.publish('device_status', {'connected': True})
            return self.connected
        except Exception as e:
            logger.error(f"Force reconnect failed: {e}")
            return False
        finally:
            self._intentional_disconnect = False

    def force_reconnect(self, timeout: float = 20.0) -> bool:
        """Force an in-place reconnect from a sync (Flask) context.

        Used when commands time out while the socket still looks alive (a
        degraded long-lived TCP we've seen against the meshcore-proxy). A
        cooldown caps how often we'll churn the connection if the device
        is truly wedged. Returns True only if the device is connected
        again when the call returns.
        """
        if not self.loop or not self.loop.is_running():
            return False
        if not self._reconnect_lock.acquire(blocking=False):
            logger.debug("force_reconnect skipped — another reconnect is in progress")
            return False
        try:
            now = time.time()
            since_last = now - self._last_force_reconnect_at
            if since_last < self._force_reconnect_cooldown_sec:
                logger.info(
                    f"force_reconnect skipped — cooldown active "
                    f"({since_last:.1f}s < {self._force_reconnect_cooldown_sec}s)"
                )
                return self.connected
            self._last_force_reconnect_at = now
            logger.warning("Forcing in-place reconnect (degraded connection detected)")
            future = asyncio.run_coroutine_threadsafe(self._force_reconnect_async(), self.loop)
            try:
                return bool(future.result(timeout=timeout))
            except FuturesTimeoutError:
                logger.error(f"force_reconnect did not complete within {timeout}s")
                return False
        finally:
            self._reconnect_lock.release()

    async def _liveness_watcher_loop(self):
        """Watch for stale RX and self-heal via force_reconnect().

        The /health/strict endpoint surfaces the same signal for an external
        watchdog, but nothing in the host setup actually polls it — so the DM
        also acts on the signal itself. BLE is excluded (handled by its own
        keepalive + permanent-fail path).
        """
        STALE_THRESHOLD_SEC = 300  # mirrors HEALTH_STRICT_MAX_RX_STALE_SEC
        CHECK_INTERVAL_SEC = 60
        try:
            while True:
                await asyncio.sleep(CHECK_INTERVAL_SEC)
                if self.config.use_ble:
                    continue
                if not self.connected:
                    # A previous force_reconnect() attempt (this one or a prior
                    # iteration's) left us fully disconnected with no other
                    # retry path active — keep trying instead of going quiet
                    # forever. _connect()'s self_info-empty case in particular
                    # returns without raising, so callers must poll _connected
                    # rather than rely on an exception to know it failed.
                    logger.warning("Liveness watcher: device not connected — forcing reconnect")
                    await asyncio.get_event_loop().run_in_executor(
                        None, self.force_reconnect
                    )
                    continue
                stale = time.time() - (self._last_rx_at or 0.0)
                if self._last_rx_at and stale > STALE_THRESHOLD_SEC:
                    logger.warning(
                        f"Liveness watcher: no RX for {int(stale)}s "
                        f"(> {STALE_THRESHOLD_SEC}s) — forcing reconnect"
                    )
                    # force_reconnect() blocks on the same loop we're on, so
                    # delegate to a thread to avoid deadlocking ourselves.
                    await asyncio.get_event_loop().run_in_executor(
                        None, self.force_reconnect
                    )
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Liveness watcher crashed: {e}")
