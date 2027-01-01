"""
DeviceManager — manages MeshCore device connection for mc-webui v2.

Runs the meshcore async event loop in a dedicated background thread.
Flask routes call sync command methods that bridge to the async loop.
Event handlers capture incoming data, write to Database and publish events
(app.events.bus; the web layer forwards them to Socket.IO).
"""

import asyncio
import hashlib
import json
import logging
import threading
import time
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Optional, Any, Dict, List, Tuple

from app.domain.packets import (
    GRP_TXT_TYPE_BYTE,
    _PAYLOAD_TYPE_GRP_TXT,
    _PAYLOAD_TYPE_TXT_MSG,
    _ROUTE_TYPE_TRANSPORT_DIRECT,
    _ROUTE_TYPE_TRANSPORT_FLOOD,
    _build_grp_txt_raw_packet,
    compute_pkt_payload,
    _payload_from_raw_packet,
    decode_path_len,
    pack_path_len,
)
from app.domain.dm_frames import DmFrameMatcher
from app.radio.gateway import RadioGateway
from app.radio.commands import (
    NotConnected, RadioError, RadioRejected, RadioTimeout,
    _event_error_text, _event_failed, _reply_was_lost, check, failure_kind,
)
from app.redact import redact_command
from app.services.clock import ClockService
from app.services.device import DeviceService
from app.services.device_admin import DeviceAdmin
from app.services.regions import RegionsService
from app.services.telemetry import TelemetryService
from app.services.probes import ProbeService
from app.services.base import RequestSlot
from app.services.operations import OperationRegistry
from app.services.repeater_admin import RepeaterAdmin
from app.services.repeaters import (
    BUSY_ERROR, RegionMoveRefused, RepeaterBusy, RepeaterRefused, RepeaterService,
)
from app.services.legacy import failure
from app.domain.contacts import (  # noqa: F401  (re-exported: app.main, tests)
    CONTACT_FLAG_BITS, CONTACT_FLAG_REMOTE_CLI, TXT_TYPE_CLI_COMMAND, _to_str,
    _device_contact_name, _device_contact_record, describe_contact_flags, parse_meshcore_uri,
)
from app.domain.contacts import is_chat_type
from app.domain.device import kept_device_info
from app.events.bus import OWNER_ONLY
from app.services.contact_admin import ContactAdmin
from app.services.contact_cleanup import ContactCleanup
from app.services.contacts import ContactsService
from app.services.paths import PathsService
from app.services.messaging import ChannelMessagingService
from app.services.direct import DirectMessagingService
from app.services.rooms import RoomService

# Forced to DEBUG by app.main.configure_logging() at startup, not here at import.
logger = logging.getLogger(__name__)

# Setting: the key of a radio this server met for the first time, until the
# size of its path hashes was seen to (B19)
NEW_RADIO_HASH_SIZE = 'new_radio_hash_size'



def _room_author(db, room_key: str, prefix: Optional[str]) -> Optional[str]:
    """The name of a room post's author (R18): 'system' for the room's own
    prefix, else the contact pick_author settles on, else None."""
    from app.domain.rooms import pick_author
    if not prefix:
        return None
    if room_key[:8] == prefix:
        return 'system'
    match = pick_author((db.contacts_by_prefixes([prefix]) or {}).get(prefix))
    return (match.get('name') or None) if match else None


class DeviceManager:
    """
    Manages MeshCore device connection.

    Usage:
        dm = DeviceManager(config, db, events)
        dm.start()  # spawns background thread, connects to device
        ...
        dm.stop()   # disconnect and stop background thread
    """

    def __init__(self, config, db, events=None, observer=None, diagnostics=None):
        self.config = config
        self.db = db
        self.events = events            # app.events.bus.EventBus, or None
        self.observer = observer    # ObserverManager (packet capture -> MQTT)
        self.diagnostics = diagnostics  # DiagnosticsManager (support capture; usually idle)
        # callable(public_key), run at connect before anything is written to
        # the database. main.py uses it to pick the file that belongs to this radio.
        # True when the server has seen that radio before.
        self.on_device_identity = None
        # Loop, thread, bridge and connection live in the gateway (R3); the
        # properties below keep the old attribute names working.
        self._send_lock = threading.Lock()  # serialize set-scope + send-channel-message pair (used in PR #4)
        self._gateway = RadioGateway(
            on_loop_start=lambda: self._connect_with_retry(),
            connect=lambda: self._connect(),
            publish=self._publish_status,
            config_source=lambda: self.config,
            send_lock=self._send_lock,
        )
        self._device_name = None
        self._name_lock = threading.RLock()     # the name and whose it is
        self._subscriptions = []    # active event subscriptions

        # Repeater administration (My Repeaters panel + console commands).
        # The companion firmware tracks a single pending remote request, so
        # concurrent repeater operations would corrupt each other's matching.
        # The lock, sessions and CLI waiter live in RepeaterService (R8).

        # Services (stage 3, R7+). They reach the radio through this facade,
        # so tests that swap dm.mc or dm.execute reach them too.
        self.device = DeviceService(self, send_lock=self._send_lock,
                                    on_name_adopted=self._adopt_renamed,
                                    store=self._store_device,
                                    on_read=lambda *a: self.contacts.settle_manual_add(*a),
                                    on_hash_mode=self._hash_size_settled)
        self.device_admin = DeviceAdmin(self, lambda: self.db)        # /api/v1 (G5)
        self.clock = ClockService(self)
        self.regions = RegionsService(self, lambda: self.db)
        self.telemetry = TelemetryService(self)
        self.contacts = ContactsService(self, lambda: self.db)
        self.contact_admin = ContactAdmin(self, lambda: self.db)      # /api/v1 (G4)
        self.contact_cleanup = ContactCleanup(self, lambda: self.db)  # T30
        self.paths = PathsService(self, lambda: self.db, slot=None)
        self.dm_frames = DmFrameMatcher(clock=lambda: time.time())     # T23
        self.messaging = ChannelMessagingService(
            self, lambda: self.db, run_db=lambda fn, *a, **k: self._db(fn, *a, **k),
            send_lock=self._send_lock)
        self.direct = DirectMessagingService(
            self, lambda: self.db, run_db=lambda fn, *a, **k: self._db(fn, *a, **k))
        self.operations = OperationRegistry(publish=self._publish)
        # Submitted (/api/v1) operations leave an operation.finished row in
        # the sync log, so an offline client learns they ended (R15). Off
        # the caller's thread; a failure is logged, never raised.
        self.operations.on_finished = self._journal_operation
        self.repeaters = RepeaterService(self, find_contact=lambda key: self.find_contact(key))
        self.probes = ProbeService(self, find_contact=lambda key: self.find_contact(key)[0],
                                   hash_size=lambda: self.path_hash_size)
        # One pending-request slot on the companion (R15): repeater requests,
        # path discovery and remote telemetry all wait on the same lock.
        self.request_slot = RequestSlot(self.repeaters.lock)
        from app.services.capabilities import CapabilityCatalogue
        self.capabilities = CapabilityCatalogue(self)
        self.paths._slot = self.request_slot
        self.telemetry._slot = self.request_slot
        # Room servers (R18): logins share the repeater sessions and lock
        self.rooms = RoomService(self, self.repeaters, lambda: self.db)
        self.repeater_admin = RepeaterAdmin(self, self.repeaters, lambda: self.db,
                                            self.rooms)                   # /api/v1 (G9)


    # -- state owned by the gateway, under the old names ---------------------

    @property
    def mc(self):
        return self._gateway.mc

    @mc.setter
    def mc(self, value):
        self._gateway.mc = value

    @property
    def _loop(self):
        return self._gateway.loop

    @_loop.setter
    def _loop(self, value):
        self._gateway.loop = value

    @property
    def _thread(self):
        return self._gateway.thread

    @_thread.setter
    def _thread(self, value):
        self._gateway.thread = value

    @property
    def _connected(self) -> bool:
        return self._gateway.connected

    @_connected.setter
    def _connected(self, value: bool):
        self._gateway.connected = value

    @property
    def _ble_keepalive_task(self):
        return self._gateway._ble_keepalive_task

    @_ble_keepalive_task.setter
    def _ble_keepalive_task(self, value):
        self._gateway._ble_keepalive_task = value

    @property
    def _ble_permanently_failed(self):
        return self._gateway._ble_permanently_failed

    @_ble_permanently_failed.setter
    def _ble_permanently_failed(self, value):
        self._gateway._ble_permanently_failed = value

    @property
    def _liveness_task(self):
        return self._gateway._liveness_task

    @_liveness_task.setter
    def _liveness_task(self, value):
        self._gateway._liveness_task = value

    @property
    def _last_rx_at(self):
        return self._gateway._last_rx_at

    @_last_rx_at.setter
    def _last_rx_at(self, value):
        self._gateway._last_rx_at = value

    @property
    def _reconnect_lock(self):
        return self._gateway._reconnect_lock

    @_reconnect_lock.setter
    def _reconnect_lock(self, value):
        self._gateway._reconnect_lock = value

    @property
    def _last_force_reconnect_at(self):
        return self._gateway._last_force_reconnect_at

    @_last_force_reconnect_at.setter
    def _last_force_reconnect_at(self, value):
        self._gateway._last_force_reconnect_at = value

    @property
    def _force_reconnect_cooldown_sec(self):
        return self._gateway._force_reconnect_cooldown_sec

    @_force_reconnect_cooldown_sec.setter
    def _force_reconnect_cooldown_sec(self, value):
        self._gateway._force_reconnect_cooldown_sec = value

    @property
    def _intentional_disconnect(self):
        return self._gateway._intentional_disconnect

    @_intentional_disconnect.setter
    def _intentional_disconnect(self, value):
        self._gateway._intentional_disconnect = value

    # -- state owned by services, under the old names ----------------------

    @property
    def _self_info(self):
        return self.device.self_info

    @_self_info.setter
    def _self_info(self, value):
        self.device.self_info = value

    @property
    def _max_channels(self):
        return self.device.max_channels

    @_max_channels.setter
    def _max_channels(self, value):
        self.device.max_channels = value

    @property
    def _fw_ver_code(self):
        return self.device.fw_ver_code

    @_fw_ver_code.setter
    def _fw_ver_code(self, value):
        self.device.fw_ver_code = value

    @property
    def _path_hash_mode(self):
        return self.device.path_hash_mode

    @_path_hash_mode.setter
    def _path_hash_mode(self, value):
        self.device.path_hash_mode = value

    @property
    def _consecutive_stats_failures(self):
        return self.device.consecutive_stats_failures

    @_consecutive_stats_failures.setter
    def _consecutive_stats_failures(self, value):
        self.device.consecutive_stats_failures = value

    @property
    def _repeater_lock(self):
        return self.repeaters.lock

    @property
    def _repeater_sessions(self):
        return self.repeaters.sessions

    @_repeater_sessions.setter
    def _repeater_sessions(self, value):
        self.repeaters.sessions = value

    @property
    def _cli_waiter(self):
        return self.repeaters.cli_waiter

    @_cli_waiter.setter
    def _cli_waiter(self, value):
        self.repeaters.cli_waiter = value

    @property
    def _channel_secrets(self):
        return self.messaging._channel_secrets

    @_channel_secrets.setter
    def _channel_secrets(self, value):
        self.messaging._channel_secrets = value

    @property
    def _pending_echoes(self):
        return self.messaging._pending_echoes

    @_pending_echoes.setter
    def _pending_echoes(self, value):
        self.messaging._pending_echoes = value

    @property
    def _echo_lock(self):
        return self.messaging._echo_lock

    @property
    def _pending_acks(self):
        return self.direct._pending_acks

    @_pending_acks.setter
    def _pending_acks(self, value):
        self.direct._pending_acks = value

    @property
    def _retry_tasks(self):
        return self.direct._retry_tasks

    @_retry_tasks.setter
    def _retry_tasks(self, value):
        self.direct._retry_tasks = value

    @property
    def _retry_context(self):
        return self.direct._retry_context

    @_retry_context.setter
    def _retry_context(self, value):
        self.direct._retry_context = value

    @property
    def _clock_sync_task(self):
        return self.clock.task

    @_clock_sync_task.setter
    def _clock_sync_task(self, value):
        self.clock.task = value

    @property
    def is_connected(self) -> bool:
        return self._connected and self.mc is not None

    @property
    def device_name(self) -> str:
        return self._device_name or self.config.MC_DEVICE_NAME

    @property
    def self_info(self) -> Optional[dict]:
        return self._self_info

    @property
    def radio_key(self) -> str:
        """Public key of the radio on the line, '' when it is not known."""
        return self.device.radio_key

    def _publish(self, topic: str, payload=None) -> None:
        """The one place DeviceManager announces a change (app.events.bus)."""
        if self.events:
            self.events.publish(topic, payload)

    def _publish_status(self, topic: str, payload=None) -> None:
        """Gateway hook: publish only when there is a bus (as the guards did)."""
        if self.events:
            self._publish(topic, payload)

    def _set_device_name(self, name: str, radio: Optional[str] = None) -> bool:
        """Adopt the name the device reports, wherever we keep a copy of it.
        With ``radio`` (a public key) only while that one is on the line.

        The firmware writes its own name in front of every channel message it
        sends, and our copy is what own messages are stored under and what
        their raw_packet snapshot and echo candidates are built from. A copy
        left stale by a rename made Resend broadcast a second packet under the
        old name. Open pages read the name once at load, so they are told too.
        """
        from app.config import runtime_config
        # A connect knows its radio's key before it sets the name, so under the
        # lock an earlier rename either comes first or sees the other key
        with self._name_lock:
            if radio and self.radio_key != radio:
                return False
            self._device_name = name
            runtime_config.set_device_name(name, "device")
            if self.events:
                try:
                    self._publish('device_name', {'name': name})
                except Exception as e:
                    # _connect calls this and must not fail over a page update
                    logger.warning(f"Could not announce the device name: {e}")
            return True

    # ================================================================
    # Lifecycle
    # ================================================================

    def start(self):
        """Start the device manager background thread and connect."""
        self._gateway.start()

    async def _connect_with_retry(self, *args, **kwargs):
        """Startup connect loop; owned by the gateway (R3)."""
        return await self._gateway.connect_with_retry(*args, **kwargs)

    def _detect_serial_port(self) -> str:
        """Auto-detect serial port when configured as 'auto'."""
        port = self.config.MC_SERIAL_PORT
        if port.lower() != 'auto':
            return port

        from pathlib import Path
        by_id = Path('/dev/serial/by-id')
        if by_id.exists():
            devices = list(by_id.iterdir())
            if len(devices) == 1:
                resolved = str(devices[0].resolve())
                logger.info(f"Auto-detected serial port: {resolved}")
                return resolved
            elif len(devices) > 1:
                logger.warning(f"Multiple serial devices found: {[d.name for d in devices]}")
            else:
                logger.warning("No serial devices found in /dev/serial/by-id")

        # Fallback: try common paths
        for candidate in ['/dev/ttyUSB0', '/dev/ttyACM0', '/dev/ttyUSB1', '/dev/ttyACM1']:
            if Path(candidate).exists():
                logger.info(f"Auto-detected serial port (fallback): {candidate}")
                return candidate

        raise RuntimeError("No serial port detected. Set MC_SERIAL_PORT explicitly.")

    @staticmethod
    async def _ble_force_disconnect(address: str):
        """Force-disconnect a BLE device via D-Bus if BlueZ still holds a stale connection.

        BlueZ auto-reconnects trusted devices, which prevents bleak from
        establishing a new GATT session after a container restart.
        """
        try:
            import subprocess
            dbus_path = '/org/bluez/hci0/dev_' + address.replace(':', '_')
            result = subprocess.run(
                ['dbus-send', '--system', '--print-reply', '--dest=org.bluez',
                 dbus_path, 'org.freedesktop.DBus.Properties.Get',
                 'string:org.bluez.Device1', 'string:Connected'],
                capture_output=True, text=True, timeout=5
            )
            if 'boolean true' in result.stdout:
                logger.info(f"BLE device {address} has stale BlueZ connection, disconnecting...")
                subprocess.run(
                    ['dbus-send', '--system', '--print-reply', '--dest=org.bluez',
                     dbus_path, 'org.bluez.Device1.Disconnect'],
                    capture_output=True, text=True, timeout=5
                )
                await asyncio.sleep(2)  # Let BlueZ settle
                logger.info("Stale BLE connection cleared")
        except Exception as e:
            logger.debug(f"BLE force-disconnect check skipped: {e}")

    def _store_device_identity(self):
        """Record the connected radio in the database that belongs to it.

        on_device_identity runs first and may point self.db at another file:
        the database opened at startup is simply the newest one on disk, which
        after a radio swap is the previous radio's. Writing this radio's key
        into it first would erase the only evidence of whose history it holds.
        """
        public_key = self._self_info.get('public_key', '')
        known = not public_key
        if self.on_device_identity and public_key:
            try:
                known = bool(self.on_device_identity(public_key))
            except Exception as e:
                known = True        # not certain that it is new: left as it is
                logger.error(f"Database selection for {public_key[:8]} failed: {e}")
        # A file with a device row had a radio before this server kept a registry
        if not known and not getattr(self.db, 'get_device_info', lambda: True)():
            self.db.set_setting_json(NEW_RADIO_HASH_SIZE, public_key.lower())
        self.db.set_device_info(
            public_key=public_key,
            name=self._device_name,
            self_info=json.dumps(self._self_info, default=str)
        )
        self.contacts.settle_manual_add(public_key.lower(), self._self_info)

    def _hash_size_settled(self, radio: str) -> None:
        """The path hashes of that radio are not to be widened any more."""
        db = self.db

        def job():      # on the writer thread, where the file is switched
            if db.get_setting_json(NEW_RADIO_HASH_SIZE) == radio:
                db.set_setting_json(NEW_RADIO_HASH_SIZE, None)
        if hasattr(db, 'submit'):
            db.submit(job).result()

    async def _widen_new_radio_hashes(self, dev_info: dict) -> None:
        """2 bytes per hop in place of 1 for a radio met for the first time (B19).

        A radio cannot say whether 1 byte is its default or a choice, so this
        is done once, and never for a radio known before. Without an answer it
        is tried again at the next connect.
        """
        radio, version = self.radio_key, dev_info.get('fw ver')
        mode = dev_info.get('path_hash_mode')
        get = getattr(self.db, 'get_setting_json', None)
        if get is None or not radio or await self._db(get, NEW_RADIO_HASH_SIZE) != radio:
            return
        if not isinstance(version, int) or (version >= 10 and mode is None):
            return
        if version >= 10 and mode == 0:
            event = await self.mc.commands.set_path_hash_mode(1)
            if not _event_failed(event):
                dev_info['path_hash_mode'] = self._path_hash_mode = 1
                await self._db(self._store_device, radio, None, {'path_hash_mode': 1})
                logger.info(f"New radio {radio[:8]}: path hashes set to 2 bytes per hop")
            elif failure_kind(event) == 'device':
                logger.warning(f"New radio {radio[:8]} refused 2-byte path hashes: "
                               f"{_event_error_text(event)}")
            else:
                logger.warning(f"New radio {radio[:8]} did not answer about its path hashes; "
                               f"trying again at the next connect")
                return
        await self._db(self._hash_size_settled, radio)

    async def _connect(self):
        """Connect to device via BLE, TCP, or serial and subscribe to events."""
        from meshcore import MeshCore

        self.device.radio_key = ''      # until this connection says whose it is
        try:
            if self.config.use_ble:
                logger.info(f"Connecting via BLE: {self.config.MC_BLE_ADDRESS}")
                # Force-disconnect any stale BlueZ connection before connecting.
                # BlueZ auto-reconnects trusted devices, which blocks bleak from
                # establishing a fresh GATT session after a container restart.
                await self._ble_force_disconnect(self.config.MC_BLE_ADDRESS)
                self.mc = await MeshCore.create_ble(
                    address=self.config.MC_BLE_ADDRESS,
                    auto_reconnect=False,
                )
            elif self.config.use_tcp:
                logger.info(f"Connecting via TCP: {self.config.MC_TCP_HOST}:{self.config.MC_TCP_PORT}")
                self.mc = await MeshCore.create_tcp(
                    host=self.config.MC_TCP_HOST,
                    port=self.config.MC_TCP_PORT,
                    # Disable library auto-reconnect — it has a bug where old
                    # connection's close callback triggers infinite reconnect loop.
                    # We handle reconnection ourselves in _on_disconnected().
                    auto_reconnect=False,
                )
            else:
                port = self._detect_serial_port()
                logger.info(f"Connecting via serial: {port}")
                self.mc = await MeshCore.create_serial(
                    port=port,
                    # Disable library auto-reconnect — same bug as TCP.
                    # We handle reconnection ourselves in _on_disconnected().
                    auto_reconnect=False,
                )

            # Read device info
            self._self_info = getattr(self.mc, 'self_info', None)
            if not self._self_info:
                logger.error("Device connected but self_info is empty — device may not be responding")
                self.mc = None
                return
            # Before _connected: main.py's startup thread reads the name as soon
            # as it sees the connection. Also keeps the navbar/templates right
            # when connecting took longer than the startup wait timeout.
            self._set_device_name(self._self_info.get('name', self.config.MC_DEVICE_NAME))

            # Store device info in database. Also before _connected: this may
            # switch or rename the database file, and both the startup thread
            # and request threads start using the database once they see the
            # connection.
            (await self._db(self._store_device_identity))
            self.direct.drop_foreign()      # DM retries of the radio that was here before
            if self.repeaters.radio_is(self.radio_key):     # its logins too (G9)
                self.rooms.radio_changed()
            self.repeaters.mark_stale()
            (await self._db(self.contacts.pending_reset))
            self._connected = True

            # Fetch device_info for max_channels and FIRMWARE_VER_CODE.
            # fw_ver_code gates feature support: CMD_SEND_RAW_PACKET needs ≥13
            # (companion-v1.16.0), set_path_hash_mode needs ≥10, etc.
            dev_info = {}
            try:
                dev_info_event = await self.mc.commands.send_device_query()
                if dev_info_event and hasattr(dev_info_event, 'payload'):
                    dev_info = dev_info_event.payload or {}
                    self._max_channels = dev_info.get('max_channels', 8)
                    self._fw_ver_code = dev_info.get('fw ver')
                    # path_hash_mode in DEVICE_INFO requires fw_ver_code >= 10
                    # (companion-v1.14+); older firmware omits it, leaving 0
                    # (= 1-byte hashes) which is also the legacy default.
                    phm = dev_info.get('path_hash_mode')
                    if isinstance(phm, int) and phm >= 0:
                        self._path_hash_mode = phm
                    kept = kept_device_info(dev_info)
                    if kept:
                        await self._db(self._store_device, self.radio_key, None, kept)
                    logger.info(f"Device max_channels={self._max_channels}, "
                                f"fw_ver_code={self._fw_ver_code}, "
                                f"path_hash_mode={self._path_hash_mode}")
            except Exception as e:
                logger.warning(f"Could not fetch device_info: {e}")
            try:
                await self._widen_new_radio_hashes(dev_info)
            except Exception as e:
                logger.warning(f"Path hashes of a new radio not set: {e}")

            # Hand device identity to the observer and start it if enabled
            if self.observer:
                try:
                    self.observer.set_identity(
                        self._device_name,
                        self._self_info.get('public_key', ''),
                        self_info=self._self_info,
                        device_info=dev_info,
                    )
                    self.observer.ensure_started()
                except Exception as e:
                    logger.warning(f"Observer start failed (non-fatal): {e}")

            # Workaround: meshcore lib 2.2.21 has a bug where list.extend()
            # return value (None) corrupts reader.channels for idx >= 20.
            # Pre-allocate the channels list to max_channels to avoid this.
            reader = getattr(self.mc, '_reader', None)
            if reader and hasattr(reader, 'channels'):
                current = reader.channels or []
                if len(current) < self._max_channels:
                    reader.channels = current + [{} for _ in range(self._max_channels - len(current))]
                    logger.debug(f"Pre-allocated reader.channels to {len(reader.channels)} slots")

            logger.info(f"Connected to device: {self._device_name} "
                        f"(key: {self._self_info.get('public_key', '?')[:8]}...)")

            # Subscribe to events
            await self._subscribe_events()

            # Enable auto-refresh of contacts on adverts/path updates
            # Keep auto_update_contacts OFF to avoid serial blocking on every
            # ADVERTISEMENT event (324 contacts = several seconds of serial I/O).
            # We sync contacts at startup and handle NEW_CONTACT events individually.
            self.mc.auto_update_contacts = False

            # Fetch initial contacts from device
            await self._load_initial_contacts()

            # Close DM retries a previous process left behind (R11)
            try:
                await self.direct.sweep()
            except Exception as e:
                logger.warning(f"DM retry sweep failed: {e}")

            # Echo checks (T25) a previous process left running end as failed
            try:
                await self._db(self.messaging.sweep_echo_states)
            except Exception as e:
                logger.warning(f"Echo state sweep failed: {e}")

            # Cache channel secrets for pkt_payload computation
            await self._load_channel_secrets()

            # Start auto message fetching (events fire on new messages)
            await self.mc.start_auto_message_fetching()

            # Start BLE keepalive to detect zombie connections
            if self.config.use_ble:
                if self._ble_keepalive_task and not self._ble_keepalive_task.done():
                    self._ble_keepalive_task.cancel()
                self._ble_keepalive_task = asyncio.ensure_future(self._gateway._ble_keepalive_loop())
                self._ble_permanently_failed = False

            # Seed liveness so the rx-stale watcher doesn't reconnect us
            # immediately on a quiet mesh.
            self._last_rx_at = time.time()

            # Start periodic liveness watcher — heals degraded long-lived
            # connections (TCP especially) without waiting for an external
            # watchdog. Restart cleanly across reconnects.
            if self._liveness_task and not self._liveness_task.done():
                self._liveness_task.cancel()
            self._liveness_task = asyncio.ensure_future(self._gateway._liveness_watcher_loop())

            # Pin the device RTC to the host clock — runs once immediately, then
            # hourly. Restarted on every reconnect, same as the watcher above.
            self.clock.start()
            # Battery for viewers' stats, every 5 minutes (services/device.py)
            self.device.start_battery_loop()

            # Room servers (R18): earlier sessions are stale; auto-login rooms
            # are logged in again on a worker thread
            try:
                self.rooms.on_connected()
            except Exception as e:
                logger.warning(f"Room re-login not started: {e}")

        except Exception as e:
            logger.error(f"Device connection failed: {e}")
            self._connected = False

    # -- channel messaging and echoes (ChannelMessagingService, R10) -------

    _ECHO_MATCH_TTL = ChannelMessagingService._ECHO_MATCH_TTL
    _ECHO_FALLBACK_TTL = ChannelMessagingService._ECHO_FALLBACK_TTL
    _MAX_PENDING_ECHOES = ChannelMessagingService._MAX_PENDING_ECHOES

    async def _load_channel_secrets(self):
        return await self.messaging._load_channel_secrets()

    def _refresh_channel_secret(self, channel_idx: int):
        return self.messaging.refresh_channel_secret(channel_idx)

    async def _on_channel_message(self, event):
        return await self.messaging._on_channel_message(event)

    def _refresh_raw_packet_if_drifted(self, pe: dict, actual_pkt_payload: str):
        return self.messaging._refresh_raw_packet_if_drifted(pe, actual_pkt_payload)

    def _get_channel_hash(self, channel_idx: int):
        return self.messaging._get_channel_hash(channel_idx)

    def _register_pending_echo(self, msg_id: int, channel_idx: int,
                               pkt_payload: str = None,
                               expected_payloads=None,
                               guess_pkt_payload: str = None):
        return self.messaging._register_pending_echo(msg_id, channel_idx, pkt_payload, expected_payloads, guess_pkt_payload)

    def _process_echo(self, pkt_payload: str, path: str, snr: float = None,
                       hash_size: int = 1, transport_codes: str = None, rssi: int = None):
        return self.messaging._process_echo(pkt_payload, path, snr, hash_size, transport_codes,
                                            rssi=rssi)

    def send_channel_message(self, channel_idx: int, text: str, expect=None):
        return self.messaging.send_channel_message(channel_idx, text, expect=expect)

    def resend_channel_message(self, msg_id: int):
        return self.messaging.resend_channel_message(msg_id)

    # The startup contact fetch. meshcore's get_contacts() stops waiting at the
    # first ERROR event or after 5 s without a contact frame. Seen on the BLE
    # demo after a restart: it returned with nothing while the radio was still
    # streaming the list, and a second CMD_GET_CONTACTS during that stream only
    # gets ERR_CODE_BAD_STATE (companion MyMesh.cpp: iterator busy). So the
    # app waits for the list that is already on its way before asking again.
    _INITIAL_CONTACTS_WAIT = 30      # seconds to wait for a list in flight
    _INITIAL_CONTACTS_TIMEOUT = 15   # timeout of the one fresh request after it

    async def _load_initial_contacts(self):
        """Load the device's contacts at connect time and sync them to the DB.

        If they are still missing afterwards, the DB is synced when the list
        finally arrives (_on_contacts_list) rather than on the next restart.
        """
        self.device.download.hold(True)
        try:
            await self._fetch_initial_contacts()
        finally:
            self.device.download.hold(False)

    async def _fetch_initial_contacts(self):
        from meshcore.events import EventType

        self._contacts_sync_pending = False
        await self.mc.ensure_contacts()
        if not self.mc.contacts:
            logger.warning("No contacts from the first fetch; waiting for the "
                           "device's contact list")
            try:
                await self.mc.wait_for_event(EventType.CONTACTS,
                                             timeout=self._INITIAL_CONTACTS_WAIT)
            except Exception as e:
                logger.warning(f"Waiting for contacts failed: {e}")
            await asyncio.sleep(0)   # let meshcore's own CONTACTS handler run
        if not self.mc.contacts:
            try:
                await self.mc.commands.get_contacts(
                    lastmod=0, timeout=self._INITIAL_CONTACTS_TIMEOUT)
            except Exception as e:
                logger.warning(f"Contacts fetch failed: {e}")
            await asyncio.sleep(0)
        if self.mc.contacts:
            await self._db(self._sync_contacts_to_db, dict(self.mc.contacts))
        else:
            self._contacts_sync_pending = True
            logger.warning("Device returned no contacts at startup; they are "
                           "synced to the database when the list arrives")

    async def _on_contact_frame(self, event):
        self.device.download.frame()

    async def _on_contacts_list(self, event):
        """A full contact list arrived: sync the DB if startup could not."""
        self.device.download.end()
        if not getattr(self, '_contacts_sync_pending', False):
            return
        await asyncio.sleep(0)       # meshcore merges the list in its own handler
        if self.mc and self.mc.contacts:
            self._contacts_sync_pending = False
            logger.info("Contacts arrived from device after startup")
            await self._db(self._sync_contacts_to_db, dict(self.mc.contacts))

    async def _db(self, fn, *args, **kwargs):
        """Run database work as a job on the writer thread and await it (R6).

        The radio loop never blocks on SQLite. shield(): a job that was
        submitted lands even if the awaiting task is cancelled, as a direct
        call would have. A stand-in database without a writer (tests) runs
        inline, as before.
        """
        submit = getattr(self.db, 'submit', None)
        if submit is None:
            return fn(*args, **kwargs)
        return await self._no_cancel_point(asyncio.wrap_future(submit(fn, *args, **kwargs)))

    async def _no_cancel_point(self, aw):
        """Await ``aw`` without making this await a cancellation point.

        Database work used to be a synchronous call: a cancel() aimed at the
        task (e.g. _on_ack cancelling a retry task) landed at the task's next
        real suspension, after that work and whatever followed it up to the
        next radio await. To keep that, a cancel arriving here lets ``aw``
        finish, then is requested again so it lands at the next suspension.
        """
        fut = asyncio.ensure_future(aw)
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(fut)
                break
            except asyncio.CancelledError:
                if fut.cancelled():
                    raise
                cancelled = True
        if cancelled:
            asyncio.current_task().cancel()
        return result

    def _moves_liveness_clock(self, handler):
        """Any push from the device proves the link is alive, not only RX_LOG_DATA."""
        async def handle(event):
            self._gateway.touch()
            return await handler(event)
        return handle

    async def _subscribe_events(self):
        """Subscribe to all relevant device events."""
        from meshcore.events import EventType

        handlers = [
            (EventType.CHANNEL_MSG_RECV, self._on_channel_message),
            (EventType.CONTACT_MSG_RECV, self._on_dm_received),
            (EventType.ACK, self._on_ack),
            (EventType.ADVERTISEMENT, self._on_advertisement),
            (EventType.PATH_UPDATE, self._on_path_update),
            (EventType.NEW_CONTACT, self._on_new_contact),
            (EventType.RX_LOG_DATA, self._on_rx_log_data),
            (EventType.DISCONNECTED, self._on_disconnected),
            (EventType.CONTACTS, self._on_contacts_list),
            (EventType.NEXT_CONTACT, self._on_contact_frame),
        ]

        for event_type, handler in handlers:
            if event_type != EventType.DISCONNECTED:
                handler = self._moves_liveness_clock(handler)
            sub = self.mc.subscribe(event_type, handler)
            self._subscriptions.append(sub)
            logger.debug(f"Subscribed to {event_type.value}")

    def _sync_contacts_to_db(self, contacts=None):
        """Sync device contacts to database (bidirectional).

        - Upserts device contacts with source='device'
        - Downgrades DB contacts marked 'device' that are no longer on device to 'advert'

        ``contacts``: a snapshot of mc.contacts, for a caller that runs this on
        the writer thread while the loop may change the library's dict (R6).
        """
        if contacts is None:
            if not self.mc or not self.mc.contacts:
                return
            contacts = self.mc.contacts
        if not contacts:
            return

        device_keys = set()
        for pubkey, contact in contacts.items():
            # last_advert from meshcore is Unix timestamp (int) or None
            last_adv = contact.get('last_advert')
            last_advert_val = str(int(last_adv)) if last_adv and isinstance(last_adv, (int, float)) and last_adv > 0 else None

            self.db.upsert_contact(
                public_key=pubkey,
                name=contact.get('adv_name', ''),
                type=contact.get('type', 0),
                flags=contact.get('flags', 0),
                out_path=contact.get('out_path', ''),
                out_path_len=contact.get('out_path_len'),
                last_advert=last_advert_val,
                adv_lat=contact.get('adv_lat'),
                adv_lon=contact.get('adv_lon'),
                source='device',
                heard=False,  # a sync is not hearing it (T1)
            )
            device_keys.add(pubkey.lower())

        # Incoming DMs stored while their sender's key was unknown
        self.db.relink_orphaned_incoming_dms(device_keys)

        # Downgrade stale 'device' contacts to 'advert' (cache-only)
        stale = self.db.downgrade_stale_device_contacts(device_keys)
        if stale:
            logger.info(f"Downgraded {stale} stale device contacts to cache")
        logger.info(f"Synced {len(device_keys)} contacts from device to database")

    def execute(self, coro, timeout: float = 30) -> Any:
        """
        Execute an async coroutine from sync Flask context.
        Blocks until the coroutine completes and returns the result.
        """
        return self._gateway.execute(coro, timeout)

    def submit(self, coro):
        """Schedule ``coro`` on the radio loop; returns a cancellable future (R15)."""
        return self._gateway.submit(coro)

    def stop(self) -> bool:
        """Disconnect from device and stop the background thread (bounded, R3)."""
        logger.info("Stopping DeviceManager...")
        self.rooms.stop()
        clean = self._gateway.stop(extra_tasks=[self._clock_sync_task, self.device.battery_task])
        self._clock_sync_task = None
        self.device.battery_task = None
        self._subscriptions.clear()
        logger.info("DeviceManager stopped" if clean else "DeviceManager stopped (not cleanly)")
        return clean

    # ================================================================
    # Event Handlers (async — run in device manager thread)
    # ================================================================

    async def _resolve_dm_sender(self, key: str):
        """(full public key, name) for an incoming DM's sender key or prefix.

        Tries the device contacts, then the DB cache, then refreshes the
        device contacts once: mc.contacts can lag behind the firmware (a
        contact it added on its own), and the firmware decrypts only DMs from
        contacts it holds. Returns the key unchanged when nothing resolves it.
        """
        if not key:
            return '', ''
        if len(key) == 64:
            contact = (self.mc.contacts or {}).get(key) or {} if self.mc else {}
            return key, _device_contact_name(contact)
        matches = self._match_contact_key(key)
        if len(matches) == 1:
            return matches[0]['public_key'].lower(), _device_contact_name(matches[0])
        if matches:
            logger.warning(f"DM sender prefix {key} matches {len(matches)} contacts")
            return key, ''
        db_contact = (await self._db(self.db.get_contact_by_prefix, key))
        if db_contact and len(db_contact['public_key']) == 64:
            return db_contact['public_key'], db_contact.get('name', '')
        if self.mc:
            try:
                await self.mc.commands.get_contacts(lastmod=getattr(self.mc, '_lastmod', 0))
            except Exception as e:
                logger.warning(f"Contacts refresh for DM sender {key} failed: {e}")
            matches = self._match_contact_key(key)
            if len(matches) == 1:
                logger.info(f"DM sender {key} resolved after a contacts refresh")
                return matches[0]['public_key'].lower(), _device_contact_name(matches[0])
        return key, ''

    async def _on_dm_received(self, event):
        """Handle incoming direct message."""
        frames, stored_frames = [], False
        try:
            data = getattr(event, 'payload', {})
            # Its packet as heard (T23): taken before any await or early
            # return, so a CLI reply's or a dropped retry's frames go too
            frames = self.dm_frames.take(data.get('pubkey_prefix') or data.get('public_key'),
                                         pack_path_len(data), data.get('SNR', data.get('snr')))

            # Repeater CLI replies (txt_type=1 CLI_DATA) awaited by
            # repeater_cmd_wait() are consumed here and never stored as
            # chat DMs. Unmatched CLI replies (e.g. console fire-and-forget
            # `cmd`) keep the legacy behavior and land in the DM panel.
            if data.get('txt_type') == 1 and self.repeaters.offer_cli_reply(
                    data.get('pubkey_prefix'), data.get('text', '')):
                return

            ts = data.get('timestamp', int(time.time()))
            content = data.get('text', '')
            raw_sender = (data.get('public_key') or data.get('pubkey_prefix') or '').lower()

            # Resolve the sender (usually a 6-byte prefix) to a full public key
            sender_key, sender_name = await self._resolve_dm_sender(raw_sender)
            # Never key a contact by a bare prefix. The firmware decrypts only
            # DMs from contacts it holds, so an unresolved sender means even the
            # contacts refresh in _resolve_dm_sender failed. The DM is then
            # stored without a contact, its raw_json keeping the prefix, and is
            # attached once the key is known (relink_orphaned_incoming_dms).
            orphan = len(sender_key) != 64

            # A DM carries no type or flags: take them from the device
            # contact; without one (None) upsert_contact keeps the stored
            # ones, so a repeater does not turn into a plain contact. Read
            # here, on the loop, which owns mc.contacts.
            on_device = {}
            if not orphan:
                on_device = ((self.mc.contacts or {}).get(sender_key) if self.mc else None) or {}
            sender_ts = data.get('sender_timestamp')
            txt_type = data.get('txt_type') or 0
            # A room server's stored post (R18): txt_type 2, the author's
            # 4-byte key prefix in 'signature'
            author_prefix = None
            if txt_type == 2 and isinstance(data.get('signature'), str):
                author_prefix = data['signature'].lower() or None

            def _store():
                # One writer job from the duplicate check to the insert (R6):
                # copies of a retried DM are handled concurrently, and the
                # check must see the first copy's row before the next inserts.
                # Receiver-side dedup: skip duplicate retries
                if raw_sender and content:
                    dedup_key = None if orphan else sender_key
                    if sender_ts:
                        existing = self.db.find_dm_duplicate(dedup_key, content,
                                                             sender_timestamp=sender_ts,
                                                             orphan_prefix=raw_sender)
                    else:
                        existing = self.db.find_dm_duplicate(dedup_key, content,
                                                             window_seconds=300,
                                                             orphan_prefix=raw_sender)
                    if existing:
                        logger.info(f"DM dedup: skipping retry from {raw_sender[:8]}...")
                        return None

                # Check if sender is blocked
                is_blocked = not orphan and self.db.is_contact_blocked(sender_key)

                if not orphan:
                    self.db.upsert_contact(
                        public_key=sender_key,
                        name=sender_name,  # empty string won't overwrite existing name
                        type=on_device.get('type'),
                        flags=on_device.get('flags'),
                        source='message',
                    )
                    # Earlier DMs from this sender, stored while its key was unknown
                    self.db.relink_orphaned_incoming_dms([sender_key])

                dm_id = self.db.insert_direct_message(
                    contact_pubkey=None if orphan else sender_key,
                    direction='in',
                    content=content,
                    timestamp=ts,
                    sender_timestamp=data.get('sender_timestamp'),
                    txt_type=txt_type,
                    snr=data.get('SNR', data.get('snr')),
                    path_len=pack_path_len(data),
                    pkt_payload=data.get('pkt_payload'),
                    raw_json=json.dumps(data, default=str),
                    author_prefix=author_prefix,
                )
                # The sender's type: the device's, else the stored one
                sender_type = on_device.get('type')
                if sender_type is None and not orphan:
                    sender_type = (self.db.get_contact(sender_key) or {}).get('type')
                # A room's settings (R18; no row = hidden) and the post's author.
                # Shared with viewers only when the stored contact is a room
                # too: the read model (SHARED_ROOM) goes by contacts.type
                room = None
                author = None
                if sender_type == 3 and not orphan:
                    room = dict(self.db.get_room(sender_key) or {'viewers': 'hidden'})
                    stored_type = (self.db.get_contact(sender_key) or {}).get('type')
                    room['stored_room'] = stored_type == 3
                    author = _room_author(self.db, sender_key, author_prefix)
                return dm_id, is_blocked, sender_type, room, author

            stored = await self._db(_store)
            if stored is None:
                return
            dm_id, is_blocked, sender_type, room, author = stored
            room_viewers = (room or {}).get('viewers')
            try:
                stored_frames = True
                await self._store_dm_frames(dm_id, frames)
            except Exception as e:
                logger.warning(f"DM #{dm_id}: heard copies not stored: {e}")

            if orphan:
                logger.warning(f"DM #{dm_id} from unknown sender {raw_sender or '(no key)'}: "
                               f"stored without a contact until its key is known")
                return

            if sender_type == 3:
                # The room still pushes to us (session last heard, R18)
                self.rooms.heard(sender_key)

            if txt_type == TXT_TYPE_CLI_COMMAND:
                # The companion hands these over only when it refused to run
                # them, so this is someone trying to drive our node remotely.
                logger.warning(f"DM #{dm_id}: remote CLI command from "
                               f"{sender_name or sender_key[:12]} (not executed): "
                               f"{redact_command(content)!r}")
            else:
                logger.info(f"DM #{dm_id} from {sender_name or sender_key[:12]}")

            if is_blocked:
                logger.debug(f"Blocked DM from {sender_key[:12]}, stored but not emitted")
                return

            if self.events:
                payload = {
                    'type': 'dm',
                    'contact_pubkey': sender_key,
                    'sender': sender_name or sender_key[:12],
                    'content': content,
                    'timestamp': ts,
                    'id': dm_id,
                    'txt_type': txt_type,
                    # A DM from a repeater, room server or sensor (a CLI reply,
                    # say) reaches owners only: viewers DM chat contacts only
                    # and do not see the other DM threads (socketio_bridge)
                    # ... and so does a CLI command or reply from anyone.
                    OWNER_ONLY: not is_chat_type(sender_type) or bool(txt_type),
                }
                if sender_type == 3:
                    # R18: room DMs stay owner-only on Socket.IO (the 2.x DM
                    # routes keep rooms owner-only). room_shared says whether
                    # viewers may see this one (posts and plain texts of a room
                    # shared 'read'/'post'): the /api/v1/ws notify path and
                    # the read model follow it.
                    payload['room'] = True
                    payload['author_prefix'] = author_prefix
                    payload['author'] = author
                    # For the notification decision (R18): a muted room, and
                    # the backlog the room re-sends right after a login
                    payload['room_muted'] = bool((room or {}).get('muted'))
                    payload['backlog'] = self.rooms.is_backlog(
                        sender_key, sender_ts, (room or {}).get('last_login_server_ts'))
                    payload['room_shared'] = bool(
                        (room or {}).get('stored_room') and room_viewers in ('read', 'post')
                        and txt_type in (0, 2))
                    payload[OWNER_ONLY] = True
                self._publish('new_message', payload)

        except Exception as e:
            logger.error(f"Error handling DM: {e}")
        finally:
            # A DM not stored (CLI reply, dropped retry, failure): its copies go
            if frames and not stored_frames:
                self.dm_frames.forget(frames[0]['payload'])

    async def _on_ack(self, event):
        """Handle ACK (delivery confirmation for DM)."""
        try:
            data = getattr(event, 'payload', {})
            # FIX: ACK event payload uses 'code', not 'expected_ack'
            ack_code = _to_str(data.get('code', data.get('expected_ack')))

            if not ack_code:
                return

            await self.direct.on_ack(ack_code, data)

        except Exception as e:
            logger.error(f"Error handling ACK: {e}")

    async def _on_advertisement(self, event):
        """Handle received advertisement from another node.

        ADVERTISEMENT payload only contains {'public_key': '...'}.
        Full contact details (name, type, lat/lon) must be looked up
        from mc.contacts which is refreshed from device when dirty.
        If the contact is unknown (new auto-add by firmware), refresh contacts.
        """
        try:
            data = getattr(event, 'payload', {})
            pubkey = data.get('public_key', '')

            if not pubkey:
                return

            # Refresh contacts from device if dirty (e.g., contact renamed).
            # The meshcore library sets contacts_dirty=True on every advert,
            # but with auto_update_contacts=False we must refresh manually.
            # Uses incremental fetch (lastmod) so only changed contacts are read.
            if self.mc.contacts_dirty:
                await self.mc.ensure_contacts(follow=True)

            # Look up full contact details from meshcore's contact list
            contact = (self.mc.contacts or {}).get(pubkey, {})
            name = contact.get('adv_name', contact.get('name', ''))

            # Also check pending contacts (manual approval mode)
            if not name:
                pending = (self.mc.pending_contacts or {}).get(pubkey, {})
                if pending:
                    name = pending.get('adv_name', pending.get('name', ''))
                    if not contact:
                        contact = pending

            # If contact is still unknown, firmware may have just auto-added it.
            if not name and pubkey not in (self.mc.contacts or {}):
                logger.info(f"Unknown advert from {pubkey[:8]}..., refreshing contacts")
                await self.mc.ensure_contacts(follow=True)
                contact = (self.mc.contacts or {}).get(pubkey, {})
                name = contact.get('adv_name', contact.get('name', ''))

            # None when neither the device nor the advert names the type
            known_type = contact.get('type', data.get('adv_type'))
            adv_type = known_type if known_type is not None else 0
            adv_lat = contact.get('adv_lat', data.get('adv_lat'))
            adv_lon = contact.get('adv_lon', data.get('adv_lon'))

            (await self._db(self.db.insert_advertisement, 
                public_key=pubkey,
                name=name,
                type=adv_type,
                lat=adv_lat,
                lon=adv_lon,
                timestamp=int(time.time()),
                snr=data.get('snr'),
            ))

            # Upsert to contacts with last_advert timestamp. Flags come only
            # from the device contact; a missing type (None) or missing flags
            # leave the stored values in place.
            (await self._db(self.db.upsert_contact, 
                public_key=pubkey,
                name=name,
                type=known_type,
                flags=contact.get('flags'),
                adv_lat=adv_lat,
                adv_lon=adv_lon,
                last_advert=str(int(time.time())),
                source='advert',
            ))

            # If manual mode: add cache-only contacts to pending list
            # (meshcore may fire ADVERTISEMENT instead of NEW_CONTACT for
            # contacts already in mc.pending_contacts or after restart)
            if ((await self._db(self._is_manual_approval_enabled))
                    and pubkey not in (self.mc.contacts or {})
                    and pubkey not in (self.mc.pending_contacts or {})
                    and not (await self._db(self.db.is_contact_ignored, pubkey))
                    and not (await self._db(self.db.is_contact_blocked, pubkey))):
                # Add to pending_contacts so it shows in pending list
                if self.mc.pending_contacts is None:
                    self.mc.pending_contacts = {}
                self.mc.pending_contacts[pubkey] = {
                    'public_key': pubkey,
                    'adv_name': name,
                    'name': name,
                    'type': adv_type,
                    'adv_lat': adv_lat,
                    'adv_lon': adv_lon,
                    'last_advert': int(time.time()),
                }
                logger.info(f"Cache contact added to pending (advert): {name} ({pubkey[:8]}...)")
                await self._note_pending(pubkey)
                if self.events:
                    self._publish('pending_contact', {
                        'public_key': pubkey,
                        'name': name,
                        'type': adv_type,
                    })

            logger.info(f"Advert from '{name}' ({pubkey[:8]}...) type={adv_type}")

        except Exception as e:
            logger.error(f"Error handling advertisement: {e}")

    async def _on_path_update(self, event):
        """Handle path update for a contact.

        Also serves as backup delivery confirmation: when firmware sends
        piggybacked ACK via flood, it fires both ACK and PATH_UPDATE events.
        If the ACK event was missed, PATH_UPDATE can confirm delivery.
        """
        try:
            data = getattr(event, 'payload', {})
            pubkey = data.get('public_key', '')

            if not pubkey:
                return

            # Store path record (existing behavior)
            await self._db(
                self.db.insert_path,
                contact_pubkey=pubkey,
                path=data.get('path', ''),
                snr=data.get('snr'),
                path_len=pack_path_len(data),
            )
            logger.debug(f"Path update for {pubkey[:8]}...")

            # Refresh mc.contacts from device so API returns fresh path data.
            # PATH_UPDATE events are rare (only on path discovery), so the
            # serial I/O cost is acceptable (unlike advertisements).
            try:
                await self.mc.ensure_contacts(follow=True)
            except Exception as e:
                logger.warning(f"Failed to refresh contacts after path update: {e}")

            contact = (self.mc.contacts or {}).get(pubkey)
            if contact:
                await self._db(self.paths.store_device_path, pubkey,
                               contact.get('out_path', ''), contact.get('out_path_len'))

            # Invalidate contacts cache so UI gets fresh path data
            self._publish('contacts.changed')

            # Notify UI about path change
            if self.events:
                self._publish('path_changed', {
                    'public_key': pubkey,
                })

            # Backup delivery confirmation (DirectMessagingService, R11)
            await self.direct.confirm_by_path(pubkey, data)

            # Update delivery_path for recently-delivered DMs where _on_ack
            # stored empty path (FLOOD mode) before PATH_UPDATE could provide it
            discovered_path = data.get('path', '')
            # Derive hash_size from PATH event's path_hash_mode
            backfill_hash_size = 1
            backfill_hash_mode = data.get('path_hash_mode')
            if isinstance(backfill_hash_mode, int) and backfill_hash_mode >= 0:
                backfill_hash_size = backfill_hash_mode + 1
            if pubkey:
                if discovered_path:
                    def _backfill_path():
                        # One writer job (R6): find and update together
                        recent = self.db.get_recent_delivered_dm_with_empty_path(pubkey)
                        if recent:
                            self.db.update_dm_delivery_info(
                                recent['id'], recent['delivery_attempt'],
                                recent['delivery_max_attempts'], discovered_path,
                                backfill_hash_size)
                        return recent
                    recent = await self._db(_backfill_path)
                    if recent:
                        if self.events:
                            self._publish('dm_delivered_info', {
                                'dm_id': recent['id'],
                                'attempt': recent['delivery_attempt'],
                                'max_attempts': recent['delivery_max_attempts'],
                                'path': discovered_path,
                                'hash_size': backfill_hash_size,
                            })
                        logger.debug(f"Updated delivery path for dm_id={recent['id']} "
                                     f"with discovered path {discovered_path[:16]}")
                else:
                    # PATH event had no path data — schedule delayed read from device
                    recent = await self._db(self.db.get_recent_delivered_dm_with_empty_path, pubkey)
                    if recent:
                        asyncio.ensure_future(
                            self._delayed_path_backfill(recent['id'], pubkey))

        except Exception as e:
            logger.error(f"Error handling path update: {e}")

    async def _on_rx_log_data(self, event):
        """Handle RX_LOG_DATA — RF log containing echoed/repeated packets.

        Firmware sends LOG_DATA (0x88) packets for every repeated radio frame.
        Payload format: header(1) [transport_code(4)] path_len(1) path(N) pkt_payload(rest)
        Every packet is handed to the observer (MQTT capture) when active;
        only GRP_TXT (payload_type=0x05) continues into echo detection.
        """
        try:
            import io
            self._last_rx_at = time.time()
            data = getattr(event, 'payload', {})
            payload_hex = data.get('payload', '')
            logger.debug(f"RX_LOG_DATA received: {len(payload_hex)//2} bytes, snr={data.get('snr')}")

            # Deliberately ahead of the empty-payload guard: a capture's frame
            # count is compared against the device's own packets.recv counter,
            # so it has to count every frame that arrived, degenerate ones
            # included. Skipping any here would fake a smaller loss.
            diag = self.diagnostics
            if diag is not None and diag.recording:
                diag.record('rx_log', hex=payload_hex, snr=data.get('snr'),
                            rssi=data.get('rssi'),
                            plen=data.get('payload_length'))

            if not payload_hex:
                return

            if self.observer:
                try:
                    self.observer.handle_raw_packet(
                        payload_hex, snr=data.get('snr'),
                        rssi=data.get('rssi'),
                        payload_length=data.get('payload_length'))
                except Exception:
                    logger.debug("Observer packet handling failed", exc_info=True)

            pkt = bytes.fromhex(payload_hex)
            pbuf = io.BytesIO(pkt)

            header = pbuf.read(1)[0]
            route_type = header & 0x03
            payload_type = (header & 0x3C) >> 2

            # TRANSPORT_FLOOD (0) and TRANSPORT_DIRECT (3) carry 4 bytes of
            # transport codes: the sender's region-scope stamp, then a reply
            # code the companion firmware leaves at zero. Kept with the echo so
            # the message can be attributed to a region later (the name itself
            # is not in the packet — see api._resolve_message_region).
            transport_codes = None
            if route_type in (_ROUTE_TYPE_TRANSPORT_FLOOD, _ROUTE_TYPE_TRANSPORT_DIRECT):
                transport_codes = pbuf.read(4).hex()

            path_len_raw = pbuf.read(1)[0]
            hop_count, hash_size, path_byte_len = decode_path_len(path_len_raw)
            path = pbuf.read(path_byte_len).hex()
            pkt_payload = pbuf.read().hex()

            if payload_type == _PAYLOAD_TYPE_TXT_MSG and len(pkt_payload) >= 4:
                await self._on_dm_frame(pkt_payload, path, path_len_raw, route_type, hash_size,
                                        transport_codes, data.get('snr'), data.get('rssi'))
                return

            # Only process GRP_TXT channel message echoes
            if payload_type != _PAYLOAD_TYPE_GRP_TXT:
                return

            if not pkt_payload:
                return

            snr = data.get('snr')
            (await self._db(self._process_echo, pkt_payload, path, snr, hash_size=hash_size,
                               transport_codes=transport_codes, rssi=data.get('rssi')))

        except Exception as e:
            logger.error(f"Error handling RX_LOG_DATA: {e}")

    async def _on_dm_frame(self, pkt_payload, path, path_len_raw, route_type, hash_size,
                           transport_codes, snr, rssi):
        """A TXT_MSG frame (T23): a copy of a DM already stored is stored with
        it; one addressed to us waits for its DM (DmFrameMatcher). Added to
        the buffer before any await, so the DM event that follows finds it."""
        own_key = ((self._self_info or {}).get('public_key') or '').lower()
        echo = {'path': path, 'snr': snr, 'rssi': rssi, 'hash_size': hash_size,
                'transport_codes': transport_codes}
        if own_key[:2] != pkt_payload[:2]:
            return                  # someone else's (or not ours to tell)
        dm_id = self.dm_frames.add({**echo, 'payload': pkt_payload,
                                    'path_len_raw': path_len_raw, 'route_type': route_type})
        if dm_id is not None:
            await self._db(self.db.insert_echo, pkt_payload, dm_id=dm_id, **echo)

    async def _store_dm_frames(self, dm_id: int, frames) -> None:
        """The heard copies of a DM just stored: its payload, then the copies."""
        if not frames:
            return
        payload = frames[0]['payload']
        frames = list(frames) + self.dm_frames.remember(payload, dm_id)

        def store():
            self.db.set_dm_pkt_payload(dm_id, payload)
            for f in frames:
                self.db.insert_echo(payload, dm_id=dm_id, path=f['path'], snr=f['snr'],
                                    rssi=f['rssi'], hash_size=f['hash_size'],
                                    transport_codes=f['transport_codes'])
        await self._db(store)

    def _is_manual_approval_enabled(self) -> bool:
        """Check if manual contact approval is enabled (from database)."""
        try:
            return bool(self.db.get_setting_json('manual_add_contacts', False))
        except Exception:
            pass
        return False

    def _is_auto_ignore_new_adverts_enabled(self) -> bool:
        """Check if new adverts should be auto-marked as Ignored (from database)."""
        try:
            return bool(self.db.get_setting_json('auto_ignore_new_adverts', False))
        except Exception:
            pass
        return False

    async def _note_pending(self, pubkey: str) -> None:
        """Log that a contact became pending (sync feed), once."""
        if self.contacts.became_pending(pubkey):
            await self._db(self.contacts.pending_changed, [pubkey])

    async def _on_new_contact(self, event):
        """Handle new contact discovered.

        When manual approval is enabled, contacts go to pending list only.
        When manual approval is off, contacts are auto-added to DB.
        """
        try:
            data = getattr(event, 'payload', {})
            pubkey = data.get('public_key', '')
            name = data.get('adv_name', data.get('name', ''))

            if not pubkey:
                return

            # Ignored/blocked: still update cache but don't add to pending or device
            if (await self._db(self.db.is_contact_ignored, pubkey)) or (await self._db(self.db.is_contact_blocked, pubkey)):
                last_adv = data.get('last_advert')
                last_advert_val = (
                    str(int(last_adv))
                    if last_adv and isinstance(last_adv, (int, float)) and last_adv > 0
                    else str(int(time.time()))
                )
                (await self._db(self.db.upsert_contact, 
                    public_key=pubkey,
                    name=name,
                    type=data.get('type', data.get('adv_type', 0)),
                    adv_lat=data.get('adv_lat'),
                    adv_lon=data.get('adv_lon'),
                    last_advert=last_advert_val,
                    source='advert',
                ))
                logger.info(f"Ignored/blocked contact advert: {name} ({pubkey[:8]}...)")
                return

            if (await self._db(self._is_manual_approval_enabled)):
                # Check if contact already exists on the device (firmware edge case:
                # firmware may fire NEW_CONTACT for a contact that was previously
                # on the device but got removed by firmware-level cleanup)
                if pubkey in (self.mc.contacts or {}):
                    logger.warning(
                        f"NEW_CONTACT fired for contact already on device: {name} ({pubkey[:8]}...) "
                        f"— skipping pending, updating DB cache only"
                    )
                    # Just update cache, don't add to pending
                    last_adv = data.get('last_advert')
                    last_advert_val = (
                        str(int(last_adv))
                        if last_adv and isinstance(last_adv, (int, float)) and last_adv > 0
                        else str(int(time.time()))
                    )
                    # Flags and path from the device's own record: in manual
                    # mode the frame comes from the advert, not from it
                    on_device = self.mc.contacts[pubkey] or {}
                    (await self._db(self.db.upsert_contact, 
                        public_key=pubkey,
                        name=name,
                        type=data.get('type', data.get('adv_type', 0)),
                        flags=on_device.get('flags'),
                        out_path=on_device.get('out_path', ''),
                        out_path_len=on_device.get('out_path_len'),
                        adv_lat=data.get('adv_lat'),
                        adv_lon=data.get('adv_lon'),
                        last_advert=last_advert_val,
                        source='device',
                    ))
                    return

                # Check if contact was previously known (in DB cache)
                existing = (await self._db(self.db.get_contact, pubkey))
                if existing:
                    logger.info(
                        f"Pending contact (manual mode): {name} ({pubkey[:8]}...) "
                        f"— previously known (source={existing['source']}, "
                        f"protected={existing['is_protected']})"
                    )
                else:
                    logger.info(f"Pending contact (manual mode): {name} ({pubkey[:8]}...) — first time seen")

                # Manual mode: meshcore puts it in mc.pending_contacts for approval

                # Also add to DB cache for @mentions and Cache filter
                last_adv = data.get('last_advert')
                last_advert_val = (
                    str(int(last_adv))
                    if last_adv and isinstance(last_adv, (int, float)) and last_adv > 0
                    else str(int(time.time()))
                )
                (await self._db(self.db.upsert_contact, 
                    public_key=pubkey,
                    name=name,
                    type=data.get('type', data.get('adv_type', 0)),
                    adv_lat=data.get('adv_lat'),
                    adv_lon=data.get('adv_lon'),
                    last_advert=last_advert_val,
                    source='advert',  # cache-only until approved
                ))

                # Auto-ignore: mark as ignored so it never shows up as pending
                if (await self._db(self._is_auto_ignore_new_adverts_enabled)):
                    try:
                        (await self._db(self.db.set_contact_ignored, pubkey, True))
                        logger.info(f"Auto-ignored new advert: {name} ({pubkey[:8]}...)")
                    except Exception as e:
                        logger.warning(f"Failed to auto-ignore {pubkey[:8]}: {e}")
                    return  # no socket emit -> no badge -> no notification

                await self._note_pending(pubkey)
                if self.events:
                    self._publish('pending_contact', {
                        'public_key': pubkey,
                        'name': name,
                        'type': data.get('type', data.get('adv_type', 0)),
                    })
                return

            # Auto mode: add to DB immediately
            last_adv = data.get('last_advert')
            last_advert_val = (
                str(int(last_adv))
                if last_adv and isinstance(last_adv, (int, float)) and last_adv > 0
                else str(int(time.time()))
            )
            # The firmware has already added it: the frame is the device's
            # own record, flags and path included
            (await self._db(self.db.upsert_contact, 
                public_key=pubkey,
                name=name,
                type=data.get('type', data.get('adv_type', 0)),
                flags=data.get('flags'),
                out_path=data.get('out_path', ''),
                out_path_len=data.get('out_path_len'),
                adv_lat=data.get('adv_lat'),
                adv_lon=data.get('adv_lon'),
                last_advert=last_advert_val,
                source='device',
            ))
            logger.info(f"New contact (auto-add): {name} ({pubkey[:8]}...)")
            await self._note_pending(pubkey)

        except Exception as e:
            logger.error(f"Error handling new contact: {e}")

    async def _on_disconnected(self, event):
        """DISCONNECTED handler; the reconnect policy lives in the gateway (R3)."""
        if not self._intentional_disconnect:
            self.device.radio_key = ''
        self.dm_frames.clear()          # DMs queued meanwhile come without a frame (T23)
        try:
            self.repeaters.mark_stale()
            self.rooms.mark_stale()
        except Exception as e:      # never in the way of the reconnect
            logger.warning(f"Room sessions not marked stale: {e}")
        return await self._gateway.on_disconnected(event)

    def force_reconnect(self, timeout: float = 20.0) -> bool:
        """Force an in-place reconnect from a sync (Flask) context (gateway, R3)."""
        return self._gateway.force_reconnect(timeout)

    async def _sync_device_clock(self):
        await self.clock.sync_once()

    async def _clock_sync_loop(self):
        await self.clock.loop()

    # ================================================================
    # Command Methods (sync — called from Flask routes)
    # ================================================================

    # CMD_SEND_RAW_PACKET (firmware MyMesh.cpp:1976) — companion command 0x41.
    # Frame: [cmd=0x41, priority(1), raw_packet_bytes...]. Firmware parses
    # the packet via Packet::readFrom and queues it through sendPacket(),
    # bypassing the higher-level sendFlood path (no MSG_SENT event, just OK/ERR).
    _CMD_SEND_RAW_PACKET = 0x41
    # FIRMWARE_VER_CODE bumped to 13 in companion-v1.16.0 alongside the new
    # CMD_SEND_RAW_PACKET. 1.14 → 10, 1.15 → 11, 1.16 → 13.
    _MIN_FW_VER_RAW_RESEND = 13

    @property
    def supports_raw_resend(self) -> bool:
        return (self._fw_ver_code or 0) >= self._MIN_FW_VER_RAW_RESEND

    @property
    def path_hash_size(self) -> int:
        """Bytes per path-hop hash, derived from cached _path_hash_mode.

        Matches firmware's `_prefs.path_hash_mode + 1` used by sendFlood —
        so raw_packet snapshots have the same path_len byte the firmware
        would have produced, and post-resend repeater echoes use the same
        hash size as the original (no mixed 1B/2B entries on the badge).
        """
        return max(1, (self._path_hash_mode or 0) + 1)

    def _match_contact_key(self, key: str):
        """Device contacts for a full public key or a key prefix.

        Returns a list: [contact] for an exact key or a unique prefix, every
        match for an ambiguous prefix, [] when nothing matches. Unlike
        mc.get_contact_by_key_prefix(), which returns the first match, the
        caller sees the ambiguity and can refuse it, so a command never goes
        to a guessed contact.
        """
        key = (key or '').strip().lower()
        if not key or not self.mc:
            return []
        contacts = self.mc.contacts or {}
        contact = contacts.get(key)
        if contact and contact.get('public_key'):
            return [contact]
        return [c for c in contacts.values()
                if (c.get('public_key') or '').lower().startswith(key)]

    @staticmethod
    def _ambiguous_prefix_error(key: str, count: int) -> str:
        return (f'Key prefix {(key or "").strip().lower()} matches {count} contacts. '
                f'Use a longer prefix or the full public key.')

    # -- direct messages (DirectMessagingService, R11) ---------------------

    def _resolve_dm_recipient(self, key: str):
        return self.direct._resolve_dm_recipient(key)

    def send_dm(self, recipient_pubkey: str, text: str, timestamp: Optional[int] = None,
                expect=None):
        if timestamp is None:
            # A room server (R18 review M2): its replay guard wants the post
            # timestamp RoomService computes, also from the 2.x DM route
            try:
                timestamp = self.rooms.timestamp_for_recipient(recipient_pubkey)
            except Exception as e:
                logger.debug(f"Room timestamp not computed: {e}")
                timestamp = None
        if timestamp is None:
            return self.direct.send_dm(recipient_pubkey, text, expect=expect)
        return self.direct.send_dm(recipient_pubkey, text, timestamp=timestamp, expect=expect)

    def cancel_dm_retry(self, dm_id: int) -> Dict:
        """Cancel a DM's running retries (DirectMessagingService, R11)."""
        try:
            self.direct.cancel_retry(dm_id)
        except LookupError as e:
            return {'success': False, 'error': str(e), 'error_kind': 'not_found'}
        return {'success': True, 'message': 'Retry cancelled', 'id': dm_id}

    async def _change_path_async(self, contact, path_hex: str, hash_size: int = 1) -> Any:
        return await self.direct._change_path_async(contact, path_hex, hash_size)

    async def _restore_primary_path(self, contact, contact_pubkey: str):
        return await self.direct._restore_primary_path(contact, contact_pubkey)

    async def _dm_retry_send_and_wait(self, contact, text, timestamp, attempt, dm_id, suggested_timeout, min_wait):
        return await self.direct._dm_retry_send_and_wait(contact, text, timestamp, attempt, dm_id, suggested_timeout, min_wait)

    def _emit_retry_status(self, dm_id: int, expected_ack: str, attempt: int, max_attempts: int):
        return self.direct._emit_retry_status(dm_id, expected_ack, attempt, max_attempts)

    def _emit_retry_failed(self, dm_id: int, expected_ack: str, attempt: int = 0, max_attempts: int = 0):
        return self.direct._emit_retry_failed(dm_id, expected_ack, attempt, max_attempts)

    @staticmethod
    def _paths_match(contact_out_path: str, contact_out_path_len: int, contact_out_path_hash_mode: int, configured_path: dict):
        return DirectMessagingService._paths_match(contact_out_path, contact_out_path_len, contact_out_path_hash_mode, configured_path)

    @staticmethod
    def _extract_path_hex(out_path: str, out_path_len: int, out_path_hash_mode: int = 0):
        return DirectMessagingService._extract_path_hex(out_path, out_path_len, out_path_hash_mode)

    async def _delayed_path_backfill(self, dm_id: int, pubkey: str, delay: float = 3.0):
        return await self.direct.delayed_path_backfill(dm_id, pubkey, delay)

    async def _dm_retry_task(self, dm_id: int, contact, text: str, timestamp: int, initial_ack: str, suggested_timeout: int):
        return await self.direct.dm_retry_task(dm_id, contact, text, timestamp, initial_ack, suggested_timeout)

    async def _confirm_delivery(self, dm_id: int, ack_code: str, ack_event):
        return await self.direct._confirm_delivery(dm_id, ack_code, ack_event)

    # -- contacts and paths (ContactsService, PathsService; R9) ------------

    def get_contacts_from_device(self):
        return self.contacts.get_contacts_from_device()

    def delete_contact(self, pubkey: str):
        return self.contacts.delete_contact(pubkey)

    def delete_cached_contact(self, pubkey: str):
        return self.contacts.delete_cached_contact(pubkey)

    def push_to_device(self, pubkey: str):
        return self.contacts.push_to_device(pubkey)

    def move_to_cache(self, pubkey: str):
        return self.contacts.move_to_cache(pubkey)

    def reset_path(self, pubkey: str):
        return self.contacts.reset_path(pubkey)

    def send_advert(self, flood: bool = False):
        return self.contacts.send_advert(flood)

    def set_manual_add_contacts(self, enabled: bool):
        return self.contacts.set_manual_add_contacts(enabled)

    def get_pending_contacts(self):
        return self.contacts.get_pending_contacts()

    def approve_contact(self, pubkey: str):
        return self.contacts.approve_contact(pubkey)

    def add_contact_manual(self, name: str, public_key: str, contact_type: int = 1):
        return self.contacts.add_contact_manual(name, public_key, contact_type)

    def reject_contact(self, pubkey: str):
        return self.contacts.reject_contact(pubkey)

    def clear_pending_contacts(self):
        return self.contacts.clear_pending_contacts()

    def contact_info(self, name_or_key: str):
        return self.paths.contact_info(name_or_key)

    def contact_path(self, name_or_key: str):
        return self.paths.contact_path(name_or_key)

    def discover_path(self, name_or_key: str):
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        return self._op('path.discover', name_or_key,
                        lambda op: self.paths.discover(name_or_key, op),
                        lambda data: {'success': True, 'data': data}, cancellable=True)

    def change_path(self, name_or_key: str, path: str, hash_size: int = 1):
        return self.paths.change_path(name_or_key, path, hash_size)

    def advert_path(self, name_or_key: str):
        return self.paths.advert_path(name_or_key)

    def share_contact(self, name_or_key: str):
        return self.paths.share_contact(name_or_key)

    def export_contact(self, name_or_key: str):
        return self.paths.export_contact(name_or_key)

    def import_contact_uri(self, uri: str):
        return self.paths.import_contact_uri(uri)

    def change_contact_flags(self, name_or_key: str, flags: int):
        return self.paths.change_contact_flags(name_or_key, flags)

    def get_device_info(self) -> Dict:
        """Get device info. Returns info dict or empty dict (DeviceService)."""
        return self.device.info()

    def _read_self_info(self, timeout: float = 30) -> Dict:
        return self.device.read_self_info(timeout)

    def get_channel_info(self, idx: int, timeout: float = 3) -> Optional[Dict]:
        """Get info for a specific channel.

        Short default timeout (3 s) means iterating empty slots stays cheap
        even when the device is sluggish. Returns None on any failure —
        callers iterating over slots can't distinguish "empty" from "stalled"
        and need the loop to keep moving regardless.
        """
        if not self.is_connected:
            return None

        try:
            event = self.execute(self.mc.commands.get_channel(idx), timeout=timeout)
            try:
                check(event)
            except RadioError as e:
                # An ERROR reply is a failed read, not an empty slot (audit
                # 10.2): empty slots come back as a CHANNEL_INFO without a name.
                logger.warning(f"get_channel({idx}) failed: {e!r}")
                return None
            if event:
                data = getattr(event, 'payload', None) or getattr(event, 'data', None)
                if data and isinstance(data, dict):
                    if data.get('channel_idx') != idx:
                        # A late reply to an earlier question
                        logger.warning(f"get_channel({idx}): an answer about another slot")
                        return None
                    # Normalize keys: channel_name -> name, channel_secret -> secret
                    secret = data.get('channel_secret', data.get('secret', ''))
                    if isinstance(secret, bytes):
                        secret = secret.hex()
                    name = data.get('channel_name', data.get('name', ''))
                    if isinstance(name, str):
                        name = name.strip('\x00').strip()
                    return {
                        'name': name,
                        'secret': secret,
                        'channel_idx': idx,
                    }
        except Exception as e:
            logger.error(f"Failed to get channel {idx}: {e}")
        return None

    def set_channel(self, idx: int, name: str, secret: bytes = None) -> Dict:
        """Set/create a channel on the device."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        # A named slot with an all-zero key catches every foreign packet sent
        # with a null key and shows it as this channel's traffic (firmware
        # 1.18 protocol docs: never write one). With secret=None the library
        # derives sha256(name) instead, so only an explicit key can do this.
        if name and secret is not None and not any(secret):
            return {'success': False, 'error': 'An all-zero channel key is not allowed'}

        try:
            # Under the send lock: a message on air is stored before its slot
            # gets another channel
            with self._send_lock:
                self.messaging.note_write(idx)
                self.execute(self.mc.commands.set_channel(idx, name, secret))
                self.messaging.note_write(idx)
                self.db.upsert_channel(idx, name, secret.hex() if secret else None)

            # Read back the actual secret from device (firmware may have
            # generated it for # channels) and update in-memory cache + DB.
            self._refresh_channel_secret(idx)

            return {'success': True, 'message': f'Channel {idx} set'}
        except Exception as e:
            logger.error(f"Failed to set channel: {e}")
            return {'success': False, 'error': str(e)}

    def remove_channel(self, idx: int, history: bool = False) -> Dict:
        """Remove a channel from the device, with ``history`` its messages too."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            with self._send_lock:
                self.messaging.note_write(idx)
                # Set channel with empty name removes it
                event = self.execute(self.mc.commands.set_channel(idx, '', None))
                if _event_failed(event):
                    reason = _event_error_text(event) if event is not None else 'no reply'
                    logger.error(f"Device did not remove channel {idx}: {reason}")
                    return {'success': False,
                            'error': f'Device did not remove the channel: {reason}'}
                self.messaging.note_write(idx)
                if history:
                    self.db.delete_channel_and_messages(idx)
                else:
                    self.db.delete_channel(idx)
                self._channel_secrets.pop(idx, None)
            return {'success': True, 'message': f'Channel {idx} removed'}
        except Exception as e:
            logger.error(f"Failed to remove channel: {e}")
            return {'success': False, 'error': str(e)}

    def get_battery(self) -> Optional[Dict]:
        """Get battery status (DeviceService)."""
        return self.device.battery()

    def get_device_stats(self) -> Dict:
        """Get combined device statistics (DeviceService)."""
        return self.device.stats()

    def request_telemetry(self, contact_name: str) -> Optional[Dict]:
        """Request telemetry from a remote node (TelemetryService).

        None when not connected, {'error': ...} on failure. The sensor list
        comes back as {'lpp': [...]}, the shape of the companion's own
        telemetry.
        """
        return self._remote_result('contact.telemetry', self.telemetry.request,
                                   contact_name, wrap='lpp')

    def request_neighbors(self, contact_name: str) -> Optional[Dict]:
        """Request the neighbour list of a remote node (TelemetryService)."""
        return self._remote_result('contact.neighbours', self.telemetry.neighbours, contact_name)

    def _remote_result(self, kind, request, contact_name, wrap=None):
        """One cancellable operation (R15) with the 2.x console result."""
        try:
            data = self.operations.run(kind, contact_name, lambda op: request(contact_name, op),
                                       cancellable=True)
        except NotConnected:
            return None
        except Exception as e:
            return {'error': str(e)}
        if wrap and not isinstance(data, dict):
            return {wrap: data}
        return data

    def _journal_operation(self, public: dict) -> None:
        db = self.db
        if db is None or not hasattr(db, 'record_operation_finished'):
            return
        try:
            db.submit(db.record_operation_finished, public)
        except Exception as e:
            logger.warning(f"Could not log operation.finished: {e}")

    def _op(self, kind: str, target, fn, ok, cancellable: bool = False) -> Dict:
        """One operation (R15) behind a 2.x dict-returning facade method."""
        try:
            result = self.operations.run(kind, target, fn, cancellable=cancellable)
        except Exception as e:
            return failure(e)
        return ok(result)

    def send_trace(self, path: str) -> Dict:
        """Send a trace packet and wait for its trace data (ProbeService, R15)."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        return self._op('path.trace', path, lambda op: self.probes.trace(path, op),
                        lambda data: {'success': True, 'data': data}, cancellable=True)

    def ping(self, name_or_key: str) -> Dict:
        """Zero-hop ping: a one-hop trace to a direct neighbour (R15)."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        return self._op('node.ping', name_or_key, lambda op: self.probes.ping(name_or_key, op),
                        lambda data: {'success': True, 'data': data}, cancellable=True)

    def find_contact(self, name_or_key: str):
        """Resolve a device contact by name, full public key or unique key prefix.

        Returns (contact, None) or (None, error). A name is tried first (the
        first contact with that name, as before); a key prefix that matches
        more than one contact is refused rather than sent to the first one.
        """
        not_found = f"Contact not found: {name_or_key}"
        if not self.is_connected or not self.mc or not name_or_key:
            return None, not_found
        contact = self.mc.get_contact_by_name(name_or_key)
        if contact:
            return contact, None
        matches = self._match_contact_key(name_or_key)
        if len(matches) == 1:
            return matches[0], None
        if matches:
            return None, self._ambiguous_prefix_error(name_or_key, len(matches))
        return None, not_found

    # ── Repeater Management ──────────────────────────────────────────

    REPEATER_BUSY_ERROR = BUSY_ERROR

    # Each call is one operation (R8: id, bus events); the 2.x dicts are built here.

    def _repeater_op(self, kind: str, target: str, fn, ok, timeout_flag: bool = False) -> Dict:
        try:
            result = self.operations.run(f'repeater.{kind}', target, lambda op: fn())
        except Exception as e:
            return self.repeater_failure(e, timeout_flag)
        return ok(result)

    @staticmethod
    def repeater_failure(e: Exception, timeout_flag: bool = True) -> Dict:
        """The 2.x failure dict of a repeater call (routes map it to a status)."""
        out = failure(e)
        if isinstance(e, RepeaterBusy):
            out['busy'] = True
        elif isinstance(e, RadioTimeout) and timeout_flag:
            out['timeout'] = True
        elif isinstance(e, RepeaterRefused):
            out['refused'] = True
        elif isinstance(e, RegionMoveRefused):
            out['invalid'] = True
        return out

    def repeater_login(self, name_or_key: str, password: str) -> Dict:
        """Log into a repeater and capture the granted role (RepeaterService)."""
        return self._repeater_op(
            'login', name_or_key, lambda: self.repeaters.login(name_or_key, password),
            lambda r: {'success': True, **r}, timeout_flag=True)

    def get_repeater_session(self, public_key: str) -> Optional[Dict]:
        """Return the in-memory login session for a repeater, if any."""
        return self.repeaters.session(public_key)

    def repeater_logout(self, name_or_key: str) -> Dict:
        return self._repeater_op(
            'logout', name_or_key, lambda: self.repeaters.logout(name_or_key),
            lambda name: {'success': True, 'message': f'Logged out of {name}'})

    def repeater_cmd(self, name_or_key: str, cmd: str) -> Dict:
        """Send a command to a repeater (fire-and-forget; reply arrives as a DM)."""
        return self._repeater_op(
            'cmd', name_or_key, lambda: self.repeaters.send_cmd(name_or_key, cmd),
            lambda name: {'success': True, 'message': f'Command sent to {name}: {cmd}'})

    def repeater_cmd_wait(self, name_or_key: str, cmd: str, timeout: float = 45.0) -> Dict:
        """Send a CLI command to a repeater and wait for its text reply."""
        return self._repeater_op(
            'cli', name_or_key, lambda: self.repeaters.cli(name_or_key, cmd, timeout),
            lambda r: {'success': True, **r}, timeout_flag=True)

    def _repeater_req(self, kind: str, name_or_key: str, *args) -> Dict:
        # No 'timeout' flag on a missing answer: the routes answer 500 (pinned
        # new-repeater-timeout-500, fixed with /api/v1).
        return self._repeater_op(
            kind, name_or_key, lambda: self.repeaters.request(name_or_key, kind, *args),
            lambda data: {'success': True, 'data': data})

    def repeater_req_status(self, name_or_key: str) -> Dict:
        return self._repeater_req('status', name_or_key)

    def repeater_req_regions(self, name_or_key: str) -> Dict:
        return self._repeater_req('regions', name_or_key)

    def repeater_req_owner(self, name_or_key: str) -> Dict:
        return self._repeater_req('owner', name_or_key)

    def repeater_req_acl(self, name_or_key: str) -> Dict:
        return self._repeater_req('acl', name_or_key)

    def repeater_req_clock(self, name_or_key: str) -> Dict:
        return self._repeater_req('clock', name_or_key)

    def repeater_req_mma(self, name_or_key: str, from_secs: int, to_secs: int) -> Dict:
        return self._repeater_req('mma', name_or_key, from_secs, to_secs)

    def repeater_req_telemetry(self, name_or_key: str) -> Dict:
        return self._repeater_req('telemetry', name_or_key)

    def repeater_req_neighbours(self, name_or_key: str) -> Dict:
        return self._repeater_req('neighbours', name_or_key)

    def repeater_settings_read(self, name_or_key: str, fields) -> Dict:
        return self._repeater_op(
            'settings.read', name_or_key, lambda: self.repeaters.read_settings(name_or_key, fields),
            lambda r: {'success': True, **r})

    def repeater_settings_apply(self, name_or_key: str, values: Dict) -> Dict:
        return self._repeater_op(
            'settings.apply', name_or_key, lambda: self.repeaters.apply_settings(name_or_key, values),
            lambda r: {'success': True, 'results': r})

    def repeater_regions_read(self, name_or_key: str) -> Dict:
        return self._repeater_op(
            'regions.read', name_or_key, lambda: self.repeaters.read_regions(name_or_key),
            lambda r: {'success': True, **r}, timeout_flag=True)

    def repeater_region_move(self, name_or_key: str, name: str, parent: str) -> Dict:
        return self._repeater_op(
            'regions.move', name_or_key,
            lambda: self.repeaters.move_region(name_or_key, name, parent),
            lambda r: {'success': True, **r}, timeout_flag=True)

    def resolve_contact_name(self, pubkey_prefix: str) -> str:
        """Resolve a contact name from pubkey prefix using device memory and DB cache."""
        if self.mc:
            contact = self.mc.get_contact_by_key_prefix(pubkey_prefix)
            if contact:
                return contact.get('adv_name', '') or contact.get('name', '')
        db_contact = self.db.get_contact_by_prefix(pubkey_prefix)
        if db_contact:
            return db_contact.get('name', '')
        return ''

    # ── Contact Management (extended) ────────────────────────────

    def query_device(self) -> Dict:
        """Query device for firmware version and hardware info (DeviceService)."""
        try:
            return {'success': True, 'data': self.device.query()}
        except Exception as e:
            return failure(e)

    def get_clock(self) -> Dict:
        """Get device clock time (ClockService)."""
        try:
            return {'success': True, 'data': self.clock.get()}
        except Exception as e:
            return failure(e)

    def set_clock(self, epoch: int) -> Dict:
        """Set device clock to given epoch timestamp (ClockService)."""
        try:
            self.clock.set(epoch)
        except Exception as e:
            return failure(e)
        return {'success': True, 'message': f'Clock set to {epoch}'}

    def reboot_device(self) -> Dict:
        """Reboot the device (DeviceService)."""
        return self.device.reboot_result()

    def run_device_cli(self, command: str) -> Dict:
        """Run a CLI command on the connected companion (DeviceService)."""
        return self.device.run_device_cli(command)

    def set_flood_scope(self, scope: str) -> Dict:
        """Set flood message scope (RegionsService)."""
        try:
            self.regions.set_flood_scope(scope)
        except Exception as e:
            return failure(e)
        return {'success': True, 'message': f'Scope set to: {scope}'}

    def set_flood_scope_key(self, key_hex: Optional[str]) -> Dict:
        """Set the volatile per-send flood scope by raw key (RegionsService).

        ``{'timed_out': True}`` on a lost reply, so the channel send can
        recover via force_reconnect() instead of surfacing an empty error.
        """
        try:
            self.regions.set_flood_scope_key(key_hex)
        except RadioTimeout as e:
            return {'success': False, 'error': str(e), 'timed_out': True}
        except NotConnected as e:
            return {**failure(e), 'not_connected': True}
        except Exception as e:
            return failure(e)
        return {'success': True}

    def set_default_flood_scope(self, name: str, key_hex: str) -> Dict:
        """Set the firmware's persistent default flood scope (RegionsService)."""
        try:
            self.regions.set_default_flood_scope(name, key_hex)
        except Exception as e:
            return failure(e)
        return {'success': True, 'message': f'Default scope set to: {name or "(cleared)"}'}

    def get_self_telemetry(self) -> Dict:
        """Get own telemetry data (TelemetryService)."""
        try:
            return {'success': True, 'data': self.telemetry.self_telemetry()}
        except Exception as e:
            return failure(e)

    def get_param(self, param: str) -> Dict:
        """Get a device parameter (DeviceService)."""
        return self.device.get_param(param)

    def _store_device(self, public_key: str, self_info: Optional[dict],
                      device_info: Optional[dict]) -> None:
        """DeviceService hook: the stored row of that radio follows (J5)."""
        update = getattr(self.db, 'update_device_info', None)
        if update is None or not public_key:
            return
        try:
            update(public_key, self_info=self_info, device_info=device_info)
        except Exception as e:
            logger.warning(f"Could not store the device settings: {e}")

    def _adopt_renamed(self, adopted: str, info: Dict, radio: str) -> bool:
        """DeviceService.rename hook: adopt the name the radio ``radio`` (its
        key) reports, here and in its database; nothing when another one is on
        the line meanwhile."""
        if not self._set_device_name(adopted, radio or None):
            logger.warning('A name is not adopted: its radio is gone')
            return False
        if info.get('public_key'):
            key = info['public_key']

            def job():
                # On the writer thread, where the file is switched: the open
                # one is still that radio's, or nothing is written
                row = getattr(self.db, 'get_device_info', lambda: None)()
                if row and (row.get('public_key') or '').lower() != key.lower():
                    return False
                self.db.set_device_info(public_key=key, name=adopted,
                                        self_info=json.dumps(info, default=str))
                return True
            try:
                submit = getattr(self.db, 'submit', None)
                stored = job() if submit is None else submit(job).result()
                if stored and self.observer:
                    self.observer.set_identity(adopted, key)
            except Exception as e:
                logger.warning(f"Could not record the new device name: {e}")
        return True

    def _rename_device(self, value: str) -> Dict:
        return self.device.rename_result(value)

    def set_param(self, param: str, value: str) -> Dict:
        """Set a device parameter (DeviceService)."""
        return self.device.set_param(param, value)

    def node_discover(self, type_filter: str = None) -> Dict:
        """Discover nodes on the mesh (ProbeService, R15: the type filter is a
        bitmask, as the firmware reads it, and only replies to our tag count)."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        return self._op('mesh.discover', type_filter,
                        lambda op: self.probes.discover_nodes(type_filter, op),
                        lambda data: {'success': True, 'data': data}, cancellable=True)
