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

from app.radio.commands import failure_kind

logger = logging.getLogger(__name__)

# The liveness watcher (serial and TCP), in seconds
CHECK_INTERVAL_SEC = 60
PROBE_AFTER_SEC = 45            # silence after which the radio is asked for its time
PROBE_TIMEOUT_SEC = 10          # per question; two without an answer: reconnect
STALE_THRESHOLD_SEC = 300       # mirrors HEALTH_STRICT_MAX_RX_STALE_SEC


class RadioGateway:
    def __init__(self, on_loop_start: Optional[Callable[[], Awaitable]] = None,
                 connect: Optional[Callable[[], Awaitable]] = None,
                 publish: Optional[Callable[..., None]] = None,
                 config_source: Optional[Callable[[], Any]] = None,
                 send_lock: Optional[threading.Lock] = None):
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
        self.stopping = False   # set once by stop(); never cleared

        self._ble_keepalive_task = None   # asyncio.Task for BLE keepalive
        self._ble_permanently_failed = False  # True when all reconnect attempts exhausted
        self._liveness_task = None        # asyncio.Task for periodic rx-stale check
        # Liveness telemetry for /health/strict and the watchdog
        self._last_rx_at: float = 0.0     # unix ts of last RX_LOG_DATA / event from device

        # When the radio last answered the watcher. Apart from _last_rx_at, so
        # that /health/strict still tells how long the mesh has been silent.
        self._last_answer_at: float = 0.0
        self._send_lock = send_lock     # held while a command is on its way

        # In-place reconnect (heals degraded long-lived TCP without container restart)
        self._reconnect_lock = threading.Lock()  # prevents concurrent force_reconnect calls
        self._last_force_reconnect_at: float = 0.0
        self._force_reconnect_cooldown_sec = 30.0  # cap reconnect attempts under fire
        self._force_disconnect_timeout_sec = 5.0   # bound mc.disconnect() on a dead socket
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
            # A task, not run_until_complete(): stop() may end the loop while
            # the startup connect is still retrying.
            self.loop.create_task(self.on_loop_start())
        try:
            self.loop.run_forever()
        finally:
            try:
                self.loop.run_until_complete(self.loop.shutdown_asyncgens())
            except Exception:
                pass
            self.loop.close()

    def execute(self, coro, timeout: float = 30) -> Any:
        """Run ``coro`` on the loop from another thread and wait for its result."""
        if self.stopping or not self.loop or not self.loop.is_running():
            coro.close()
            from app.radio.commands import NotConnected
            raise NotConnected("DeviceManager event loop not running")
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return future.result(timeout=timeout)

    def submit(self, coro) -> 'concurrent.futures.Future':
        """Schedule ``coro`` on the loop and return its future at once (R15).
        The caller may wait with a timeout and cancel(): cancelling the
        future cancels the task on the loop."""
        from app.radio.commands import NotConnected, WrongThread
        if self.stopping or not self.loop or not self.loop.is_running():
            coro.close()
            raise NotConnected("DeviceManager event loop not running")
        if threading.current_thread() is self.thread:
            coro.close()
            raise WrongThread("submit() called on the radio loop thread")
        return asyncio.run_coroutine_threadsafe(coro, self.loop)

    def stop(self, timeout: float = 6.0, extra_tasks=()) -> bool:
        """Shut the radio down within ``timeout`` seconds. Idempotent.

        Sets ``stopping`` first, so execute() refuses new work and neither the
        DISCONNECTED backoff nor the liveness watcher reconnects. Then, on the
        loop thread: cancel the keepalive, the watcher and ``extra_tasks``,
        disconnect the radio (3 s at most), cancel whatever else is still
        running. Finally stop the loop and join the thread. Returns True when
        all of that finished in time; a wedged loop (a blocking call on it)
        returns False, and the daemon thread does not keep the process alive.
        """
        if self.stopping:
            return True
        self.stopping = True
        deadline = time.monotonic() + timeout
        clean = True

        loop = self.loop
        if loop and loop.is_running():
            future = asyncio.run_coroutine_threadsafe(self._shutdown_on_loop(list(extra_tasks)), loop)
            try:
                future.result(timeout=max(0.0, deadline - time.monotonic()))
            except Exception as e:
                clean = False
                logger.warning(f"Radio shutdown did not finish cleanly: {e!r}")
            loop.call_soon_threadsafe(loop.stop)

        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=max(0.0, deadline - time.monotonic()))
            if self.thread.is_alive():
                clean = False
                logger.warning("Radio loop thread did not end in time")

        self.connected = False
        self.mc = None
        return clean

    async def _shutdown_on_loop(self, extra_tasks):
        current = asyncio.current_task()
        for task in [self._ble_keepalive_task, self._liveness_task, *extra_tasks]:
            if task is not None and task is not current and not task.done():
                task.cancel()
        self._ble_keepalive_task = None
        self._liveness_task = None

        mc = self.mc
        if mc is not None:
            self._intentional_disconnect = True
            try:
                await asyncio.wait_for(mc.disconnect(), 3.0)
            except Exception as e:
                logger.warning(f"Error during disconnect: {e!r}")

        others = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
        for t in others:
            t.cancel()
        if others:
            await asyncio.wait(others, timeout=1.0)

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
        if self._intentional_disconnect or self.stopping:
            logger.debug("Device disconnected (intentional — force_reconnect or shutdown)")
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
            if self.stopping:
                return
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
                    # A dead socket can make disconnect() hang; don't let it
                    # eat the caller's whole timeout before we even reconnect.
                    await asyncio.wait_for(self.mc.disconnect(),
                                           self._force_disconnect_timeout_sec)
                except asyncio.TimeoutError:
                    logger.debug("disconnect() during force-reconnect timed out")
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
        release_now = True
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
                # The coroutine keeps running on the loop after we stop
                # waiting. Keep the lock until it really ends, or the
                # disconnect handler's backoff connects in parallel and the
                # two connections tear each other down.
                logger.error(f"force_reconnect did not complete within {timeout}s "
                             f"(still running; other reconnects wait for it)")
                release_now = False
                future.add_done_callback(lambda _f: self._reconnect_lock.release())
                return False
        finally:
            if release_now:
                self._reconnect_lock.release()

    async def _radio_answers(self) -> Optional[bool]:
        """Ask the radio for its time. True: it answered (a refusal counts), or
        something else came in meanwhile. False: silence, twice. None: not
        asked, because another command is on its way."""
        mc, heard = self.mc, self._last_rx_at
        if mc is None:
            return None
        for _ in range(2):
            # Never waits for the lock: this runs on the radio loop
            if self._send_lock is not None and not self._send_lock.acquire(blocking=False):
                return None
            try:
                event = await asyncio.wait_for(mc.commands.get_time(), PROBE_TIMEOUT_SEC)
                answered = event is not None and (
                    getattr(event.type, 'name', None) != 'ERROR' or failure_kind(event) == 'device')
            except Exception as e:      # a timeout, or the transport failed
                logger.debug(f"Liveness probe: {type(e).__name__}")
                answered = False
            finally:
                if self._send_lock is not None:
                    self._send_lock.release()
            if answered or self._last_rx_at != heard:
                return True
            if self.mc is not mc or not self.connected:
                return None             # reconnected meanwhile by someone else
        return False

    async def _liveness_watcher_loop(self):
        """Watch for a dead link and self-heal via force_reconnect().

        A TCP socket can stay ESTABLISHED while nothing comes through (seen
        over Tailscale, T38). So a radio that has been silent for a while is
        asked for its time; no answer, twice, means the link is dead. One that
        answers sits in a quiet mesh and is left alone. The rule of 300 s
        without anything stays for when it could not be asked.

        The /health/strict endpoint surfaces the same signal for an external
        watchdog, but nothing in the host setup actually polls it — so the DM
        also acts on the signal itself. BLE is excluded (handled by its own
        keepalive + permanent-fail path).
        """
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
                if not self._last_rx_at:
                    continue
                silent = time.time() - self._last_rx_at
                if silent < PROBE_AFTER_SEC:
                    continue
                answers = await self._radio_answers()
                if answers:
                    self._last_answer_at = time.time()
                stale = time.time() - max(self._last_rx_at, self._last_answer_at)
                if answers is False or stale > STALE_THRESHOLD_SEC:
                    logger.warning(
                        f"Liveness watcher: nothing received for {int(silent)}s and "
                        f"{'no answer from the radio' if answers is False else 'it is busy'}"
                        f" — forcing reconnect"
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
