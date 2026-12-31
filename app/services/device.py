"""The connected companion itself: identity cache, settings, statistics (stage 3, R7).

Moved from app/device_manager.py. The state the rest of the facade reads
(``self_info``, ``fw_ver_code``, ``max_channels``, ``path_hash_mode``,
``consecutive_stats_failures``) lives here; DeviceManager keeps its old
``_self_info`` etc. names as properties.

``get_param``, ``set_param`` and ``run_device_cli`` are the console's
``get`` / ``set`` / ``cli`` interpreters, also used by the settings routes.
They keep the 2.x result dicts; /api/v1 gets typed setters (R16).
"""
import asyncio
import logging
import threading
import time
from time import monotonic as _monotonic
from typing import Dict, Optional

from app.domain.device import kept_device_info
from app.radio.commands import (RadioError, RadioTimeout, _event_error_text, _event_failed,
                                check)
from app.redact import redact_command
from app.services.base import RadioService, NOT_CONNECTED

logger = logging.getLogger(__name__)

# CMD_RUN_CLI_COMMAND arrived with companion firmware 1.18 (FIRMWARE_VER_CODE 14)
MIN_FW_VER_DEVICE_CLI = 14
# Background battery read while connected (get_bat: local, nothing on air), for
# viewers of GET /api/v1/device/stats; a send in the way retries sooner.
BATTERY_REFRESH_SEC = 300
BATTERY_BUSY_RETRY_SEC = 30

# CLI settings mc-webui also caches go through set_param so the cache
# follows; a bare CLI `set name` would bring back the stale-sender-name
# bug fixed in 2.18.1.
DEVICE_CLI_SET_VIA_PARAM = {'name': 'name', 'path.hash.mode': 'path_hash_mode'}


# A contact frame this long ago and no end of the list: it is over (or a single
# contact was asked for)
DOWNLOAD_QUIET = 2.0
DOWNLOAD_WAIT = 3.0             # how long a setting waits for a contact list on its way

# set_param's parameters that are one block on the radio: one command sets them
# all. The library's setters of one read SELF_INFO (APP_START) first.
BLOCK_PARAMS = ('telemetry_mode_base', 'telemetry_mode_loc', 'telemetry_mode_env',
                'advert_loc_policy', 'manual_add_contacts', 'multi_acks')


class ContactsOnTheirWay(RadioTimeout):
    """Nothing was sent: the radio sends its contacts and must not be asked."""


class ContactDownload:
    """Whether the radio is sending its contact list. APP_START makes the
    firmware stop in the middle of it, so nothing that can wait sends one then."""

    def __init__(self):
        self._over = threading.Event()
        self._over.set()
        self._at = 0.0
        self._held = False

    def hold(self, held: bool) -> None:
        """The whole first download of a connection (which has silent parts)."""
        self._held = held
        if held:
            self._over.clear()
        else:
            self.end()

    def frame(self) -> None:
        self._at = _monotonic()
        self._over.clear()

    def end(self) -> None:
        if not self._held:
            self._over.set()

    @property
    def running(self) -> bool:
        if self._over.is_set():
            return False
        return self._held or _monotonic() - self._at < DOWNLOAD_QUIET

    def over(self, wait: Optional[float] = None) -> bool:
        """Wait for its end (request threads only); False when it goes on."""
        for _ in range(round((DOWNLOAD_WAIT if wait is None else wait) / 0.1)):
            if not self.running:
                return True
            self._over.wait(0.1)
        return not self.running


def stored_self_info(db) -> Dict:
    """What is stored of the radio's SELF_INFO, {} when there is none."""
    import json
    try:
        info = json.loads((db.get_device_info() or {}).get('self_info') or '{}')
    except (TypeError, ValueError, AttributeError):
        return {}
    return info if isinstance(info, dict) else {}


class DeviceService(RadioService):
    """Identity, settings and statistics of the connected companion."""

    def __init__(self, radio, *, send_lock, on_name_adopted, store=None, on_read=None,
                 on_hash_mode=None):
        super().__init__(radio, logger)
        # A rename waits for a channel send in flight (it reads the name
        # under the same lock), see rename().
        self._send_lock = send_lock
        # callable(name, self_info, public_key): adopt the name that radio reports
        self._on_name_adopted = on_name_adopted
        # callable(public_key, self_info, device_info): merge into the stored
        # row of that radio (device.changed). Never called on the radio loop.
        self._store = store or (lambda *a: None)
        # callable(public_key, self_info): the radio just said this. As _store.
        self._on_read = on_read or (lambda *a: None)
        # callable(public_key): someone chose the path hash size. As _store.
        self._on_hash_mode = on_hash_mode or (lambda *a: None)
        self.download = ContactDownload()
        self._stats: Optional[dict] = None      # last known, see keep_stats()
        # Last battery answer with its own time: {'key', 'battery', 'read_at'}.
        # Fed by every get_bat (battery_loop() below, the web UI, the owner's
        # stats op), so GET /api/v1/device/stats can say how old it is.
        self._battery: Optional[dict] = None
        self.battery_task = None    # asyncio.Task of battery_loop(), on the radio loop

        # Public key of the radio on the line, '' when it is not known: set
        # with every SELF_INFO, forgotten when the connection goes. The cache
        # below may be dropped at any time; that makes it no other radio.
        self.radio_key = ''
        # An answer that was on its way while a setting was written may be
        # older than that setting: counted, see read_self_info()
        self._info_lock = threading.RLock()
        self._remembered = 0
        self._block_known = True        # False: the radio's own CLI changed something
        self._self_info: Optional[dict] = None
        self.max_channels = 8          # updated from DEVICE_INFO at connect
        self.fw_ver_code = None        # FIRMWARE_VER_CODE; gates feature support
        self.path_hash_mode = 0        # 0=1B, 1=2B, 2=3B per hop hash
        # Liveness telemetry for /health/strict and the watchdog
        self.consecutive_stats_failures = 0

    # -- identity --------------------------------------------------------

    @property
    def self_info(self) -> Optional[dict]:
        return self._self_info

    @self_info.setter
    def self_info(self, value: Optional[dict]) -> None:
        self._self_info = value
        key = value.get('public_key') if isinstance(value, dict) else None
        if key:
            self.radio_key = str(key).lower()
            self._block_known = True

    def info(self) -> Dict:
        """SELF_INFO, from the cache or asked for. {} when there is none."""
        if self.self_info:
            return dict(self.self_info)
        if not self._radio.is_connected:
            return {}
        if self.download.running:
            return self.known_info(self.radio_key)
        return self.read_self_info()

    def read_self_info(self, timeout: float = 30) -> Dict:
        """Ask the device for SELF_INFO and cache it. Returns {} without an answer."""
        remembered = self._remembered
        try:
            event = self._radio.execute(self.mc.commands.send_appstart(), timeout=timeout)
        except Exception as e:
            logger.error(f"Failed to get device info: {str(e) or type(e).__name__}")
            return {}
        payload = getattr(event, 'payload', None)
        # An ERROR event carries a payload too ({'reason': 'no_event_received'}
        # when the reply was lost). Cached, it blanked the name and position in
        # Settings until the next set_param.
        if not isinstance(payload, dict) or not payload.get('public_key'):
            return {}
        with self._info_lock:
            if remembered == self._remembered:
                self.adopt(payload)
        return dict(payload)

    def adopt(self, info: Dict) -> None:
        """A SELF_INFO the radio just sent: cached, and stored when it is news (J5)."""
        with self._info_lock:
            self.self_info = info
            self._store(self.radio_key, dict(info), None)
            self._on_read(self.radio_key, dict(info))

    def adopt_device_info(self, info: Dict) -> None:
        """A DEVICE_INFO the radio just sent (allowed fields only)."""
        mode = info.get('path_hash_mode')
        if isinstance(mode, int) and mode >= 0:
            self.path_hash_mode = mode
        self._store(self.radio_key, None, dict(info))

    def name_adopted(self, name: str, info: Dict, radio: str) -> bool:
        return self._on_name_adopted(name, info, radio)

    def known_info(self, radio: str) -> Dict:
        """SELF_INFO of that radio without asking it: what it last said and
        what it took since. {} when that is not known."""
        if not self._block_known:
            return {}
        info = dict(self._self_info or stored_self_info(getattr(self._radio, 'db', None)))
        same = radio and str(info.get('public_key') or '').lower() == radio
        return info if same and 'telemetry_mode_base' in info else {}

    def write_block(self, commands, changes: Dict, radio: str, execute, read) -> None:
        """Change some of the parameters the radio takes as one block (in
        SELF_INFO's names), the others as they are: for /api/v1 and 2.x. While
        the radio sends its contacts they are what it last said, else
        ``read()``. Call under the send lock: what it took is remembered
        before another write looks at the block."""
        info = (self.known_info(radio) if self.download.running else {}) or read()
        execute(commands.set_other_params_from_infos({**info, **changes}))
        self.remember(changes, radio)

    def set_params(self, changes: Dict, library, timeout: float = 30) -> None:
        """The 2.x form: the library's own setter (``library()``), or while the
        radio sends its contacts the block alone. Waits for their end first,
        once and not under the lock."""
        def execute(command):
            return check(self._radio.execute(command, timeout=timeout))

        def cannot_read():
            raise ContactsOnTheirWay('the radio is sending its contacts: try again')
        self.download.over()
        with self._send_lock:
            if self.download.running:
                self.write_block(self.mc.commands, changes, self.radio_key, execute, cannot_read)
            else:
                execute(library())
                self.remember(changes)

    def remember(self, changes: Dict, radio: Optional[str] = None) -> None:
        """Settings the radio took, in SELF_INFO's names: the stored row
        follows. Under the send lock of the write, so the block of the next
        one has them."""
        changes = dict(changes)
        mode = changes.pop('path_hash_mode', None)
        radio = radio or self.radio_key
        with self._info_lock:
            self._remembered += 1
            if mode is not None:
                if radio == self.radio_key:
                    self.path_hash_mode = mode
                self._store(radio, None, {'path_hash_mode': mode})
                self._on_hash_mode(radio)
            if changes:
                if radio == self.radio_key and self._self_info:
                    self._self_info = {**self._self_info, **changes}
                self._store(radio, changes, None)

    def refresh(self, wait: bool = True) -> None:
        """After a setting was changed (and remembered): read what the radio
        has now. Request threads only; never raises. While the radio sends its
        contacts it is not asked."""
        if self.download.over() if wait else not self.download.running:
            self.read_self_info(timeout=5)

    def query(self) -> Dict:
        """DEVICE_INFO (firmware version, hardware)."""
        self._require_connected()
        event = check(self._run('query_device', lambda: self.mc.commands.send_device_query(), 5))
        if event and hasattr(event, 'payload'):
            kept = kept_device_info(event.payload)
            if kept:
                self.adopt_device_info(kept)
            return event.payload
        raise RadioError('No device query response')

    def rename(self, value: str) -> str:
        """Rename the device; returns the name it reports back.

        Our copy has to match the device's name byte for byte (see
        DeviceManager._set_device_name), so it is read back rather than
        assumed. That goes for a refused or unanswered command too: a lost
        reply says nothing about whether the device took the name.
        """
        from concurrent.futures import TimeoutError as FuturesTimeoutError

        # The firmware keeps 31 bytes of a name and cuts wherever that lands,
        # inside a character too, which the lib then drops on read-back. Cut
        # on a character boundary first, so the device holds what we sent.
        name = value.strip().encode('utf-8')[:31].decode('utf-8', 'ignore')
        if not name:
            raise ValueError('Name cannot be empty')

        error = None
        key = self.radio_key
        self.download.over()
        # A message in flight finishes under the name it went out with:
        # send_channel_message reads the name under the same lock
        with self._send_lock:
            try:
                event = self._radio.execute(self.mc.commands.set_name(name), timeout=5)
                if _event_failed(event):
                    error = _event_error_text(event)
            except FuturesTimeoutError:
                error = 'no response from device'
            info = {} if self.download.running else self.read_self_info(timeout=5)

        answered = str(info.get('public_key') or '').lower()
        if key and (answered or self.radio_key) != key:
            raise RadioError('Name not set: the radio changed meanwhile')
        # Without a read-back, a name the device accepted is the one it holds
        adopted = info.get('name') or (name if error is None else None)
        if adopted:
            self._on_name_adopted(adopted, info, answered or key)
            if not info:
                self.remember({'name': adopted}, key)

        if error:
            logger.warning(f"set name {name!r} failed: {error}")
            raise RadioError(f'Name not set: {error}')
        return adopted

    def reboot(self) -> None:
        """Send the reboot command. The firmware never answers it."""
        self._require_connected()
        self._run('reboot', lambda: self.mc.commands.reboot(), 5)

    # -- statistics ------------------------------------------------------

    def battery(self) -> Optional[Dict]:
        """Battery status, or None (not connected, or no usable answer)."""
        if not self._radio.is_connected:
            return None

        try:
            event = self._radio.execute(self.mc.commands.get_bat(), timeout=5)
            payload = getattr(event, 'payload', None)
            if not _event_failed(event) and payload:
                self.consecutive_stats_failures = 0
                self.keep_battery(payload)
                return payload
        except Exception as e:
            self.consecutive_stats_failures += 1
            logger.error(f"Failed to get battery: {e}")
        return None

    def stats(self) -> Dict:
        """Combined device statistics (core + radio + packets)."""
        if not self._radio.is_connected:
            return {}

        stats, read = {}, {}
        any_success = False
        for key, command in (('core', 'get_stats_core'), ('radio', 'get_stats_radio'),
                             ('packets', 'get_stats_packets')):
            try:
                event = self._radio.execute(getattr(self.mc.commands, command)(), timeout=5)
                if event and hasattr(event, 'payload'):
                    stats[key] = event.payload
                    any_success = True
                    if not _event_failed(event) and isinstance(event.payload, dict):
                        read[key] = dict(event.payload)
            except Exception as e:
                logger.debug(f"{command} failed: {e}")

        if any_success:
            self.consecutive_stats_failures = 0
        else:
            self.consecutive_stats_failures += 1
        if any(read.values()):
            self.keep_stats(read)

        return stats

    def keep_stats(self, parts: Dict) -> None:
        """What GET /api/v1/device/stats shows until the next read: in memory,
        of this radio only."""
        parts = dict(parts)
        battery = parts.pop('battery', None)
        self._stats = {'key': self.radio_key, 'read_at': time.time(), **parts}
        if isinstance(battery, dict) and battery:
            self.keep_battery(battery)

    def keep_battery(self, payload: Dict) -> None:
        if isinstance(payload, dict) and payload:
            self._battery = {'key': self.radio_key, 'battery': dict(payload),
                             'read_at': time.time()}

    def battery_age(self) -> Optional[float]:
        """Seconds since this radio's battery was last read, None if never."""
        kept = self._battery
        if kept is None or kept['key'] != self.radio_key:
            return None
        return max(0.0, time.time() - kept['read_at'])

    def last_stats(self, radio: Optional[str]) -> Optional[Dict]:
        """The kept statistics of ``radio`` with its battery and the time
        that battery was read (``battery_read_at``), or None."""
        key = (radio or '').lower()
        stats = self._stats if self._stats is not None and self._stats['key'] == key else None
        battery = self._battery if self._battery is not None and self._battery['key'] == key \
            else None
        if battery is None:
            return stats
        return {**(stats or {'key': key}), 'battery': battery['battery'],
                'battery_read_at': battery['read_at']}

    # -- background battery read (on the radio loop) ---------------------

    def start_battery_loop(self) -> None:
        """(Re)start battery_loop(). Call on the radio loop, after a connect."""
        if self.battery_task and not self.battery_task.done():
            self.battery_task.cancel()
        self.battery_task = asyncio.ensure_future(self.battery_loop())

    async def refresh_battery_once(self) -> bool:
        """Read get_bat (a local command, nothing goes on air) unless the
        value is fresh, the radio is gone, or a channel send holds the send
        lock (then the next round tries). True when it read."""
        if not self._radio.is_connected or self.mc is None:
            return False
        age = self.battery_age()
        if age is not None and age < BATTERY_REFRESH_SEC - 5:
            return False
        if self._send_lock is not None and self._send_lock.locked():
            return False
        try:
            event = await asyncio.wait_for(self.mc.commands.get_bat(), timeout=10)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.debug(f"Background battery read failed: {e}")
            return False
        payload = getattr(event, 'payload', None)
        if _event_failed(event) or not isinstance(payload, dict) or not payload:
            return False
        self.keep_battery(payload)
        return True

    async def battery_loop(self) -> None:
        """The battery at connect, then every BATTERY_REFRESH_SEC (sooner
        again when a send was in the way), so a viewer's stats are never
        older than that while the radio is connected."""
        try:
            while True:
                read = await self.refresh_battery_once()
                busy = (not read and self._radio.is_connected
                        and self._send_lock is not None and self._send_lock.locked())
                await asyncio.sleep(BATTERY_BUSY_RETRY_SEC if busy else BATTERY_REFRESH_SEC)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Battery loop crashed: {e}")

    # -- 2.x command interpreters (console get / set / cli, settings routes) --

    def rename_result(self, value: str) -> Dict:
        try:
            adopted = self.rename(value)
        except (RadioError, ValueError) as e:
            return {'success': False, 'error': str(e)}
        return {'success': True, 'message': f'Name set to: {adopted}', 'name': adopted}

    def reboot_result(self) -> Dict:
        try:
            self.reboot()
        except Exception as e:
            return {'success': False, 'error': str(e)}
        return {'success': True, 'message': 'Device rebooting...'}

    def get_param(self, param: str) -> Dict:
        """Get a device parameter."""
        if not self._radio.is_connected:
            return {'success': False, 'error': NOT_CONNECTED}
        try:
            info = self.info()
            if param == 'name':
                return {'success': True, 'data': {'name': info.get('name', info.get('adv_name', '?'))}}
            elif param == 'tx':
                return {'success': True, 'data': {'tx': info.get('tx_power', '?')}}
            elif param in ('coords', 'lat', 'lon'):
                return {'success': True, 'data': {'lat': info.get('adv_lat', 0), 'lon': info.get('adv_lon', 0)}}
            elif param == 'bat':
                bat = self.battery()
                return {'success': True, 'data': bat or {}}
            elif param == 'radio':
                return {'success': True, 'data': {
                    'freq': info.get('radio_freq', '?'),
                    'bw': info.get('radio_bw', '?'),
                    'sf': info.get('radio_sf', '?'),
                    'cr': info.get('radio_cr', '?'),
                }}
            elif param == 'stats':
                stats = self.stats()
                return {'success': True, 'data': stats}
            elif param == 'custom':
                event = check(self._radio.execute(self.mc.commands.get_custom_vars(), timeout=5))
                if event and hasattr(event, 'payload'):
                    return {'success': True, 'data': event.payload}
                return {'success': False, 'error': 'No custom vars response'}
            elif param == 'advert_loc_policy':
                return {'success': True, 'data': {'advert_loc_policy': info.get('adv_loc_policy', '?')}}
            elif param == 'path_hash_mode':
                # get_path_hash_mode() returns int, not Event
                value = self._radio.execute(self.mc.commands.get_path_hash_mode(), timeout=5)
                return {'success': True, 'data': {'path_hash_mode': value}}
            elif param == 'help':
                return {'success': True, 'help': 'get'}
            else:
                return {'success': False, 'error': f"Unknown param: {param}. Type 'get help' for list."}
        except Exception as e:
            logger.error(f"get_param failed: {e}")
            return {'success': False, 'error': str(e)}

    def set_param(self, param: str, value: str) -> Dict:
        """Set a device parameter; the stored row follows (J5)."""
        result = self._set_param(param, value)
        if result.get('success') and param not in ('name', 'pin', 'help', 'path_hash_mode'):
            self.refresh(wait=param not in (*BLOCK_PARAMS, 'lat', 'lon'))   # those waited
        return result

    @staticmethod
    def _changes(param: str, value: str) -> Dict:
        """What a successful set_param changed, in SELF_INFO's names."""
        on = str(value).lower() in ('true', '1', 'yes', 'on')
        if param in ('coords', 'radio'):
            names = ('adv_lat', 'adv_lon') if param == 'coords' else \
                ('radio_freq', 'radio_bw', 'radio_sf', 'radio_cr')
            return {n: int(v) if n[-2:] in ('sf', 'cr') else float(v)
                    for n, v in zip(names, value.split(','))}
        return {'tx': lambda: {'tx_power': int(value)},
                'lat': lambda: {'adv_lat': float(value)},
                'lon': lambda: {'adv_lon': float(value)},
                'advert_loc_policy': lambda: {'adv_loc_policy': int(value)},
                'telemetry_mode_base': lambda: {param: int(value)},
                'telemetry_mode_loc': lambda: {param: int(value)},
                'telemetry_mode_env': lambda: {param: int(value)},
                'manual_add_contacts': lambda: {param: on},
                'multi_acks': lambda: {param: int(on)},
                'path_hash_mode': lambda: {param: int(value)}}.get(param, dict)()

    def _set_param(self, param: str, value: str) -> Dict:
        if not self._radio.is_connected:
            return {'success': False, 'error': NOT_CONNECTED}
        commands = self.mc.commands

        def execute(command, timeout):
            # An ERROR reply is a failure, not a success (R7)
            return check(self._radio.execute(command, timeout=timeout))

        def write(make, timeout):
            # Remembered under the lock of the write: write_block()
            try:
                changes = self._changes(param, value)
            except (TypeError, ValueError):
                changes = {}                    # the radio may take it: read back then
            with self._send_lock:
                execute(make(), timeout)
                self.remember(changes)

        def params(new, setter):
            self.set_params(self._changes(param, value), lambda: setter(new), timeout=5)

        def move(axis, other, name):
            # The firmware takes both coordinates at once, so the other one is
            # read back first. Without it there is nothing safe to send: 0
            # would move the node, not keep it where it is.
            place = {axis: float(value)}
            self.download.over()
            with self._send_lock:
                info = self.known_info(self.radio_key) if self.download.running \
                    else self.read_self_info(timeout=10)
                if info.get(other) is None:
                    return {'success': False,
                            'error': f'Could not read the current {name} from the device'}
                place[other] = info[other]
                execute(commands.set_coords(place['adv_lat'], place['adv_lon']), timeout=5)
                self.remember({axis: place[axis]})
            return {'success': True, 'message': f'{param.capitalize()} set to: {value}'}

        # Invalidate cached self_info so next get_param reads fresh data (kept
        # while the radio cannot be asked: refresh())
        if not self.download.running:
            self.self_info = None
        try:
            if param == 'name':
                return self.rename_result(value)
            elif param == 'tx':
                write(lambda: commands.set_tx_power(value), timeout=5)
                return {'success': True, 'message': f'TX power set to: {value}'}
            elif param == 'coords':
                parts = value.split(',')
                if len(parts) != 2:
                    return {'success': False, 'error': 'Format: set coords <lat>,<lon>'}
                lat, lon = float(parts[0].strip()), float(parts[1].strip())
                write(lambda: commands.set_coords(lat, lon), timeout=5)
                return {'success': True, 'message': f'Coords set to: {lat}, {lon}'}
            elif param == 'lat':
                return move('adv_lat', 'adv_lon', 'longitude')
            elif param == 'lon':
                return move('adv_lon', 'adv_lat', 'latitude')
            elif param == 'radio':
                parts = value.split(',')
                if len(parts) != 4:
                    return {'success': False, 'error': 'Format: set radio <freq>,<bw>,<sf>,<cr>'}
                freq, bw = float(parts[0].strip()), float(parts[1].strip())
                sf, cr = int(parts[2].strip()), int(parts[3].strip())
                write(lambda: commands.set_radio(freq, bw, sf, cr), timeout=5)
                return {'success': True, 'message': f'Radio set to: freq={freq}, bw={bw}, sf={sf}, cr={cr}'}
            elif param == 'pin':
                execute(commands.set_devicepin(value), timeout=5)
                return {'success': True, 'message': 'PIN set'}
            elif param == 'telemetry_mode_base':
                params(int(value), commands.set_telemetry_mode_base)
                return {'success': True, 'message': f'Telemetry mode base set to: {value}'}
            elif param == 'telemetry_mode_loc':
                params(int(value), commands.set_telemetry_mode_loc)
                return {'success': True, 'message': f'Telemetry mode loc set to: {value}'}
            elif param == 'telemetry_mode_env':
                params(int(value), commands.set_telemetry_mode_env)
                return {'success': True, 'message': f'Telemetry mode env set to: {value}'}
            elif param == 'advert_loc_policy':
                params(int(value), commands.set_advert_loc_policy)
                return {'success': True, 'message': f'Advert loc policy set to: {value}'}
            elif param == 'manual_add_contacts':
                enabled = value.lower() in ('true', '1', 'yes', 'on')
                params(enabled, commands.set_manual_add_contacts)
                return {'success': True, 'message': f'Manual add contacts: {enabled}'}
            elif param == 'multi_acks':
                enabled = value.lower() in ('true', '1', 'yes', 'on')
                params(enabled, commands.set_multi_acks)
                return {'success': True, 'message': f'Multi acks: {enabled}'}
            elif param == 'path_hash_mode':
                # Lib's internal default_timeout is 15s; give the outer wrapper
                # enough headroom so we don't surface a bare TimeoutError when
                # the device just needs a moment to acknowledge.
                phm = int(value)
                write(lambda: commands.set_path_hash_mode(phm), timeout=20)
                # Keep cache in sync so subsequent raw_packet snapshots use
                # the new hash size without needing a reconnect.
                self.path_hash_mode = phm
                return {'success': True, 'message': f'Path hash mode set to: {value}'}
            elif param == 'help':
                return {'success': True, 'help': 'set'}
            else:
                # Try as custom variable
                execute(commands.set_custom_var(param, value), timeout=20)
                return {'success': True, 'message': f'Custom var {param} set to: {value}'}
        except Exception as e:
            # TimeoutError on the outer asyncio future has an empty str(e);
            # surface the type so the log isn't blank.
            err_msg = str(e) or type(e).__name__
            logger.error(f"set_param({param}={value}) failed: {err_msg}")
            return {'success': False, 'error': err_msg}

    def run_device_cli(self, command: str) -> Dict:
        """Run a CLI command on the connected companion (CMD_RUN_CLI_COMMAND).

        Firmware 1.18 serves its own CLI over the app link, which reaches
        settings that had no protocol command before (cad, int.thresh,
        txdelay, af, tz.offset, Wi-Fi on Wi-Fi builds).
        """
        if not self._radio.is_connected:
            return {'success': False, 'error': NOT_CONNECTED}
        if (self.fw_ver_code or 0) < MIN_FW_VER_DEVICE_CLI:
            return {'success': False,
                    'error': 'Needs companion firmware 1.18 or newer '
                             f'(device reports fw_ver_code={self.fw_ver_code})'}
        if not hasattr(self.mc.commands, 'run_cli_command'):
            return {'success': False,
                    'error': 'The installed meshcore library is too old (needs 2.3.9 or newer)'}

        command = command.strip()
        parts = command.split(None, 2)
        if len(command) < 2:  # the firmware rejects shorter frames as an unknown command code
            return {'success': False, 'error': 'Command too short'}
        verb = parts[0].lower()
        if verb in ('poweroff', 'shutdown'):
            return {'success': False,
                    'error': f"'{verb}' is refused here: it switches the radio off "
                             "and only physical access brings it back"}
        if verb == 'reboot':
            return self.reboot_result()  # the CLI reboot never replies
        if verb == 'set' and len(parts) == 3 and parts[1].lower() in DEVICE_CLI_SET_VIA_PARAM:
            return self.set_param(DEVICE_CLI_SET_VIA_PARAM[parts[1].lower()], parts[2])

        try:
            event = self._radio.execute(self.mc.commands.run_cli_command(command), timeout=20)
        except Exception as e:
            logger.error(f"device CLI '{redact_command(command)}' failed: {e}")
            return {'success': False, 'error': str(e)}
        if _event_failed(event):
            return {'success': False, 'error': _event_error_text(event)}
        if verb == 'set':
            self.self_info = None  # cached device settings may have changed
            self._block_known = False
            self.refresh()
        return {'success': True, 'reply': (event.payload or {}).get('text', '')}
