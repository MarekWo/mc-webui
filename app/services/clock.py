"""The companion's clock: hourly sync from the host, console get/set (stage 3, R7).

Moved from app/device_manager.py. ``loop()`` runs as a task on the radio
loop, started on every (re)connect by ``start()``; the rest is called from
request threads.
"""
import asyncio
import logging
import time
from typing import Dict

from app.radio.commands import RadioError, _event_failed, check
from app.services.base import RadioService

logger = logging.getLogger(__name__)

# Below this, a set_time round-trip costs more than the drift it fixes.
DRIFT_THRESHOLD_SEC = 30
SYNC_INTERVAL_SEC = 3600


class ClockService(RadioService):

    def __init__(self, radio):
        super().__init__(radio, logger)
        self.task = None   # asyncio.Task of loop(), on the radio loop

    # -- on the radio loop -------------------------------------------------

    def start(self) -> None:
        """(Re)start the sync task. Call on the radio loop, after a connect."""
        if self.task and not self.task.done():
            self.task.cancel()
        self.task = asyncio.ensure_future(self.loop())

    async def sync_once(self) -> None:
        """Set the device RTC from the host clock when it has drifted.

        The companion RTC free-runs between manual sets and drifts badly on
        boards without a 32 kHz crystal (~1 hour per few weeks observed).
        Everything the device stamps itself inherits that error — most visibly
        the sender_timestamp on repeater CLI packets, which the firmware's
        `clock sync` copies straight into the repeater's RTC.

        One-way only: CMD_SET_DEVICE_TIME is rejected by the firmware when the
        new value is older than the current one, so a device running *fast*
        cannot be corrected from here at all. A reboot rarely helps: at boot the
        companion sets its clock to the newest lastmod of its contacts plus 1 s
        (bootstrapRTCfromContacts), and every advert, message or path received
        while the clock was ahead has stamped a contact with the future time.
        That case is logged loudly rather than retried silently every hour.
        """
        try:
            event = await asyncio.wait_for(self.mc.commands.get_time(), timeout=10)
        except Exception as e:
            logger.warning(f"Clock sync: could not read device time: {e}")
            return
        if _event_failed(event):
            logger.warning("Clock sync: device refused the time query")
            return

        device_ts = int((getattr(event, 'payload', None) or {}).get('time') or 0)
        if device_ts <= 0:
            logger.warning("Clock sync: device returned no time value")
            return
        host_ts = int(time.time())
        drift = device_ts - host_ts
        if abs(drift) <= DRIFT_THRESHOLD_SEC:
            logger.debug(f"Clock sync: device within {drift:+d}s of host — leaving it alone")
            return
        if drift > 0:
            logger.warning(
                f"Device clock is {drift}s AHEAD of the host. The firmware never moves "
                f"it backwards, and a reboot usually does not help: the radio starts "
                f"again from the newest change time of its contacts. It stays ahead "
                f"until real time catches up; see docs/troubleshooting.md."
            )
            return

        try:
            res = await asyncio.wait_for(self.mc.commands.set_time(host_ts), timeout=10)
        except Exception as e:
            logger.warning(f"Clock sync: set_time failed: {e}")
            return
        if _event_failed(res):
            logger.warning(f"Clock sync: device rejected set_time({host_ts})")
            return
        logger.info(f"Device clock was {-drift}s behind — synced to host time ({host_ts})")

    async def loop(self) -> None:
        """Sync the device clock on connect, then hourly."""
        try:
            while True:
                if self._radio.is_connected:
                    await self.sync_once()
                await asyncio.sleep(SYNC_INTERVAL_SEC)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Clock sync loop crashed: {e}")

    # -- from request threads ---------------------------------------------

    def get(self) -> Dict:
        """The device's CURRENT_TIME payload ({'time': epoch})."""
        self._require_connected()
        event = check(self._run('get_clock', lambda: self.mc.commands.get_time(), 5))
        if event and hasattr(event, 'payload'):
            return event.payload
        raise RadioError('No time response')

    def set(self, epoch: int) -> None:
        self._require_connected()
        check(self._run('set_clock', lambda: self.mc.commands.set_time(epoch), 5))
