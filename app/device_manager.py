"""
DeviceManager — manages MeshCore device connection for mc-webui v2.

Runs the meshcore async event loop in a dedicated background thread.
Flask routes call sync command methods that bridge to the async loop.
Event handlers capture incoming data and write to Database + emit SocketIO.
"""

import asyncio
import hashlib
import hmac as hmac_mod
import json
import logging
import struct
import threading
import time
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Optional, Any, Dict, List, Tuple
from urllib.parse import urlparse, parse_qs

from app.meshcore.regions import PAYLOAD_TYPE_GRP_TXT, calc_transport_code
from app.redact import redact_command
from app import demo_guard

from Crypto.Cipher import AES

GRP_TXT_TYPE_BYTE = 0x05

logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)


def decode_path_len(path_len_raw: int) -> tuple:
    """Decode the path_len byte (MeshCore v1.14+ encoding).

    Bits 7-6: hash_size - 1  (00=1B, 01=2B, 10=3B, 11=reserved/direct)
    Bits 5-0: hop_count       (0-63)

    Special case: 0xFF = direct routing (not flood) — returns (0, 1, 0).

    Returns:
        (hop_count, hash_size, path_byte_len)
    """
    if path_len_raw == 0xFF:
        return 0, 1, 0
    hash_size = (path_len_raw >> 6) + 1
    hop_count = path_len_raw & 0x3F
    return hop_count, hash_size, hop_count * hash_size


def pack_path_len(payload: dict):
    """Recombine the meshcore-lib-split path_len + path_hash_mode back into the
    original firmware byte (hop_count in 6 LSB | mode in upper 2 bits).

    Lib 2.x splits the wire byte: payload['path_len'] holds the masked hop
    count (or 0xFF for direct), payload['path_hash_mode'] holds the hash-size
    mode (or -1 for direct). Storing the recombined byte means downstream
    decode_path_len() works unchanged.
    """
    pl = payload.get('path_len')
    if pl is None:
        return None
    if pl == 0xFF:
        return 0xFF
    mode = payload.get('path_hash_mode', 0)
    if not isinstance(mode, int) or mode < 0:
        return pl
    return (pl & 0x3F) | ((mode & 0x03) << 6)


def _to_str(val) -> str:
    """Convert bytes or other types to string. Used for expected_ack, pkt_payload, etc."""
    if val is None:
        return ''
    if isinstance(val, bytes):
        return val.hex()
    return str(val)


def _compute_pkt_payload(channel_secret_hex, sender_timestamp, txt_type, text, attempt=0):
    """Compute pkt_payload from message data + channel secret.

    Reconstructs the encrypted GRP_TXT payload:
      channel_hash(1) + HMAC-MAC(2) + AES-128-ECB(plaintext)
    where plaintext = timestamp(4 LE) + flags(1) + text(UTF-8) [+ null + zero-pad].
    """
    secret = bytes.fromhex(channel_secret_hex)
    flags = ((txt_type & 0x3F) << 2) | (attempt & 0x03)
    core = struct.pack('<I', sender_timestamp) + bytes([flags]) + text.encode('utf-8')
    if len(core) % 16 == 0:
        plaintext = core
    else:
        plaintext = core + b'\x00'
        pad_len = (16 - len(plaintext) % 16) % 16
        plaintext += b'\x00' * pad_len
    cipher = AES.new(secret[:16], AES.MODE_ECB)
    ciphertext = cipher.encrypt(plaintext)
    mac = hmac_mod.new(secret, ciphertext, hashlib.sha256).digest()[:2]
    chan_hash = hashlib.sha256(secret).digest()[0:1]
    return (chan_hash + mac + ciphertext).hex()


# GRP_TXT raw-packet construction for raw resend (CMD_SEND_RAW_PACKET, 0x41).
# Wire layout (Packet::writeTo in MeshCore Core/src/Packet.cpp):
#   header(1) [transport_codes(4) if TRANSPORT_FLOOD] path_len(1) payload(N)
# Packet hash (SHA256 over payload_type||payload) depends only on payload, so
# resending identical bytes lets repeaters dedupe via Mesh::hasSeen.
_PAYLOAD_TYPE_GRP_TXT = PAYLOAD_TYPE_GRP_TXT
_ROUTE_TYPE_FLOOD = 0x01
_ROUTE_TYPE_TRANSPORT_FLOOD = 0x00
_ROUTE_TYPE_TRANSPORT_DIRECT = 0x03


def _build_grp_txt_raw_packet(pkt_payload_hex, scope_key_hex=None, path_hash_size=1):
    """Build raw wire bytes for a GRP_TXT packet, suitable for CMD_SEND_RAW_PACKET.

    With a region scope key the packet goes out as TRANSPORT_FLOOD, stamped
    with the transport code the firmware would compute for that key (see
    calc_transport_code in app.meshcore.regions).

    Returns hex string for storage in channel_messages.raw_packet, or None if
    pkt_payload_hex is missing.
    """
    if not pkt_payload_hex:
        return None
    payload = bytes.fromhex(pkt_payload_hex)
    use_transport = bool(scope_key_hex)
    route_type = _ROUTE_TYPE_TRANSPORT_FLOOD if use_transport else _ROUTE_TYPE_FLOOD
    header = ((_PAYLOAD_TYPE_GRP_TXT & 0x0F) << 2) | (route_type & 0x03)
    path_len_byte = ((path_hash_size - 1) & 0x03) << 6  # hash_count = 0 on fresh send

    out = bytes([header])
    if use_transport:
        code = calc_transport_code(bytes.fromhex(scope_key_hex), _PAYLOAD_TYPE_GRP_TXT, payload)
        out += code + b'\x00\x00'  # transport_codes[1] is always 0 (set by sendFloodScoped)
    out += bytes([path_len_byte])
    out += payload
    return out.hex()


def transport_codes_from_raw_packet(raw_packet_hex) -> Optional[str]:
    """The 4 transport-code bytes (8 hex chars) of a raw packet snapshot.

    None when the packet carries none (plain FLOOD / DIRECT) or cannot be
    parsed. Lets an own message resolve its region without waiting for an
    echo: the snapshot taken at send time already holds the stamp its scope
    key produced.
    """
    if not raw_packet_hex:
        return None
    try:
        raw = raw_packet_hex if isinstance(raw_packet_hex, bytes) else bytes.fromhex(raw_packet_hex)
    except ValueError:
        return None
    if len(raw) < 5:
        return None
    if (raw[0] & 0x03) not in (_ROUTE_TYPE_TRANSPORT_FLOOD, _ROUTE_TYPE_TRANSPORT_DIRECT):
        return None
    return raw[1:5].hex()


def _payload_from_raw_packet(raw_packet_hex) -> Optional[str]:
    """Recover pkt_payload from a raw packet snapshot — inverse of
    _build_grp_txt_raw_packet.

    Strips header(1), the 4 transport-code bytes carried by TRANSPORT_FLOOD
    (and route_type 3), path_len(1) and any path hashes. Lets a resend re-arm
    echo correlation for a message that never caught its own echo: the bytes
    we are about to put back on air are exactly the ones repeaters will echo.

    Returns hex, or None when the buffer is too short to parse.
    """
    if not raw_packet_hex:
        return None
    raw = raw_packet_hex if isinstance(raw_packet_hex, bytes) else bytes.fromhex(raw_packet_hex)
    try:
        route_type = raw[0] & 0x03
        off = 1 + (4 if route_type in (_ROUTE_TYPE_TRANSPORT_FLOOD, _ROUTE_TYPE_TRANSPORT_DIRECT) else 0)
        _, _, path_byte_len = decode_path_len(raw[off])
        payload = raw[off + 1 + path_byte_len:]
    except IndexError:
        return None
    return payload.hex() or None


def _event_error_text(event) -> str:
    """Why a meshcore command failed, from the ERROR event it came back with.

    reader.py wraps a device ERROR frame as {error_code, code_string} (the
    string only for codes it knows, nothing at all for a bare one-byte frame);
    commands.py wraps client-side failures as {reason} or {error}.
    """
    payload = getattr(event, 'payload', None) or {}
    err = payload.get('code_string') or payload.get('reason') or payload.get('error')
    if not err and payload.get('error_code') is not None:
        err = f"error_code={payload['error_code']}"
    return err or 'unknown error'


def _event_failed(event) -> bool:
    """True when a command's reply is not a success.

    meshcore does not raise on a failed command: it returns an Event of type
    ERROR (a device ERR frame, or {'reason': 'no_event_received'} when the
    reply never came). A caller that only catches exceptions therefore reads
    every failure as success.
    """
    if event is None:
        return True
    return getattr(getattr(event, 'type', None), 'name', None) == 'ERROR'


def _reply_was_lost(event) -> bool:
    """True when the failure is a missing reply rather than a refusal."""
    if event is None:
        return True
    payload = getattr(event, 'payload', None) or {}
    return payload.get('reason') in ('no_event_received', 'timeout')


# Contact flag bits (firmware ContactInfo.h). 0x10 is new in firmware 1.18: a
# contact holding it may run ANY companion CLI command on our node over the
# mesh (reboot, radio settings, `get wifi.pwd`), and the app never sees them.
CONTACT_FLAG_REMOTE_CLI = 0x10
CONTACT_FLAG_BITS = (
    (0x01, 'favourite'),
    (0x02, 'telemetry: base'),
    (0x04, 'telemetry: location'),
    (0x08, 'telemetry: environment'),
    (CONTACT_FLAG_REMOTE_CLI, 'remote CLI'),
)

# txt_type of a contact message carrying a CLI command (firmware 1.18,
# TXT_TYPE_CLI_COMMAND). The companion runs it itself for a contact holding
# CONTACT_FLAG_REMOTE_CLI; for anyone else it hands the text to us instead.
TXT_TYPE_CLI_COMMAND = 3

# Companion CLI over the app link (CMD_RUN_CLI_COMMAND) needs firmware 1.18.
_MIN_FW_VER_DEVICE_CLI = 14


def describe_contact_flags(flags: int) -> str:
    """Name the set bits of a contact flags byte, e.g. 'favourite, remote CLI'."""
    names = [name for bit, name in CONTACT_FLAG_BITS if flags & bit]
    known = 0
    for bit, _ in CONTACT_FLAG_BITS:
        known |= bit
    if flags & ~known & 0xFF:
        names.append(f'unknown 0x{flags & ~known & 0xFF:02x}')
    return ', '.join(names) or 'none'


def _device_contact_name(contact: Dict) -> str:
    """Name of an mc.contacts entry: the library stores it as 'adv_name'."""
    return (contact or {}).get('adv_name') or (contact or {}).get('name') or ''


def _device_contact_record(contact: Dict) -> Dict:
    """Complete a contact dict for meshcore's add_contact()/update_contact().

    The library builds CMD_ADD_UPDATE_CONTACT from fixed keys and reads every
    one of them unconditionally, and the firmware overwrites the stored
    contact with whatever arrives. A dict assembled from an advert or from the
    DB has no out_path*/flags, keeps last_advert as text and may carry None
    coordinates, each of which raised before anything reached the device.
    Missing values become those of a freshly added contact: no flags (above
    all no remote CLI permission) and flood routing.
    """
    def num(value, cast, default):
        try:
            return cast(value) if value is not None else default
        except (TypeError, ValueError):
            return default

    record = dict(contact)
    record.update({
        'public_key': contact['public_key'].lower(),
        'adv_name': contact.get('adv_name') or contact.get('name') or '',
        'type': num(contact.get('type', contact.get('adv_type')), int, 0),
        'flags': num(contact.get('flags'), int, 0) & 0xFF,
        'out_path': contact.get('out_path') or '',
        'out_path_len': num(contact.get('out_path_len'), int, -1),
        'out_path_hash_mode': num(contact.get('out_path_hash_mode'), int, 0),
        'last_advert': int(num(contact.get('last_advert'), float, 0)),
        'adv_lat': num(contact.get('adv_lat'), float, 0.0),
        'adv_lon': num(contact.get('adv_lon'), float, 0.0),
    })
    return record


def parse_meshcore_uri(uri: str) -> Optional[Dict]:
    """Parse meshcore://contact/add?name=...&public_key=...&type=... URI.

    Returns dict with 'name', 'public_key', 'type' keys, or None if not a valid mobile-app URI.
    """
    if not uri or not uri.startswith('meshcore://'):
        return None

    try:
        # urlparse needs a scheme it recognizes; meshcore:// works fine
        parsed = urlparse(uri)
        if parsed.netloc != 'contact' or parsed.path != '/add':
            return None

        params = parse_qs(parsed.query)
        public_key = params.get('public_key', [None])[0]
        name = params.get('name', [None])[0]

        if not public_key or not name:
            return None

        # Validate public_key: 64 hex characters
        public_key = public_key.strip().lower()
        if len(public_key) != 64:
            return None
        bytes.fromhex(public_key)  # validate hex

        contact_type = int(params.get('type', ['1'])[0])
        if contact_type not in (1, 2, 3, 4):
            contact_type = 1

        return {
            'name': name.strip(),
            'public_key': public_key,
            'type': contact_type,
        }
    except (ValueError, IndexError, KeyError):
        return None


class DeviceManager:
    """
    Manages MeshCore device connection.

    Usage:
        dm = DeviceManager(config, db, socketio)
        dm.start()  # spawns background thread, connects to device
        ...
        dm.stop()   # disconnect and stop background thread
    """

    def __init__(self, config, db, socketio=None, observer=None, diagnostics=None):
        self.config = config
        self.db = db
        self.socketio = socketio
        self.observer = observer    # ObserverManager (packet capture -> MQTT)
        self.diagnostics = diagnostics  # DiagnosticsManager (support capture; usually idle)
        # callable(public_key), run at connect before anything is written to
        # the database. main.py uses it to pick the file that belongs to this radio.
        self.on_device_identity = None
        self.mc = None              # meshcore.MeshCore instance
        self._loop = None           # asyncio event loop (in background thread)
        self._thread = None         # background thread
        self._connected = False
        self._device_name = None
        self._self_info = None
        self._subscriptions = []    # active event subscriptions
        self._channel_secrets = {}  # {channel_idx: secret_hex} for pkt_payload
        self._max_channels = 8     # updated from device_info at connect
        self._fw_ver_code = None    # FIRMWARE_VER_CODE from DEVICE_INFO; gates feature support
        self._path_hash_mode = 0    # 0=1B, 1=2B, 2=3B per hop hash; refreshed on set_param
        self._pending_echoes = []   # [{'timestamp','channel_idx','msg_id','pkt_payload','expected_payloads','guess_pkt_payload'}]
        self._echo_lock = threading.Lock()
        self._send_lock = threading.Lock()  # serialize set-scope + send-channel-message pair (used in PR #4)
        self._pending_acks = {}     # {ack_code_hex: dm_id} — maps retry acks to DM
        self._retry_tasks = {}      # {dm_id: asyncio.Task} — active retry coroutines
        self._retry_context = {}    # {dm_id: {attempt, max_attempts, path}} — for _on_ack
        self._ble_keepalive_task = None   # asyncio.Task for BLE keepalive
        self._ble_permanently_failed = False  # True when all reconnect attempts exhausted
        self._liveness_task = None        # asyncio.Task for periodic rx-stale check
        self._clock_sync_task = None      # asyncio.Task for periodic device-clock sync

        # Liveness telemetry for /health/strict and the watchdog
        self._last_rx_at: float = 0.0           # unix ts of last RX_LOG_DATA / event from device
        self._consecutive_stats_failures: int = 0  # incremented on get_stats_* / get_bat failures

        # Repeater administration (My Repeaters panel + console commands).
        # The companion firmware tracks a single pending remote request, so
        # concurrent repeater operations would corrupt each other's matching.
        self._repeater_lock = threading.Lock()
        self._repeater_sessions = {}  # {public_key: {is_admin, permissions, logged_in_at}}
        # Single-slot waiter for a repeater CLI text reply (guarded by
        # _repeater_lock: only one remote command is ever in flight).
        self._cli_waiter = None  # {'prefix': 12-hex, 'event': threading.Event, 'reply': str|None}

        # In-place reconnect (heals degraded long-lived TCP without container restart)
        self._reconnect_lock = threading.Lock()  # prevents concurrent force_reconnect calls
        self._last_force_reconnect_at: float = 0.0
        self._force_reconnect_cooldown_sec = 30.0  # cap reconnect attempts under fire
        self._force_disconnect_timeout_sec = 5.0   # bound mc.disconnect() on a dead socket
        # mc.disconnect() fires DISCONNECTED — our handler runs its own
        # reconnect loop, which would race with _force_reconnect_async().
        # Flip this before the manual disconnect to suppress the race.
        self._intentional_disconnect: bool = False

    @property
    def is_connected(self) -> bool:
        return self._connected and self.mc is not None

    @property
    def device_name(self) -> str:
        return self._device_name or self.config.MC_DEVICE_NAME

    @property
    def self_info(self) -> Optional[dict]:
        return self._self_info

    def _set_device_name(self, name: str) -> None:
        """Adopt the name the device reports, wherever we keep a copy of it.

        The firmware writes its own name in front of every channel message it
        sends, and our copy is what own messages are stored under and what
        their raw_packet snapshot and echo candidates are built from. A copy
        left stale by a rename made Resend broadcast a second packet under the
        old name. Open pages read the name once at load, so they are told too.
        """
        from app.config import runtime_config
        self._device_name = name
        runtime_config.set_device_name(name, "device")
        if self.socketio:
            try:
                self.socketio.emit('device_name', {'name': name}, namespace='/chat')
            except Exception as e:
                # _connect calls this and must not fail over a page update
                logger.warning(f"Could not announce the device name: {e}")

    # ================================================================
    # Lifecycle
    # ================================================================

    def start(self):
        """Start the device manager background thread and connect."""
        if self._thread and self._thread.is_alive():
            logger.warning("DeviceManager already running")
            return

        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name="device-manager"
        )
        self._thread.start()
        logger.info("DeviceManager background thread started")

    def _run_loop(self):
        """Run the async event loop in the background thread."""
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._connect_with_retry())
        self._loop.run_forever()

    async def _connect_with_retry(self, max_retries: int = 10, base_delay: float = 5.0):
        """Try to connect to device, retrying on failure."""
        for attempt in range(1, max_retries + 1):
            try:
                await self._connect()
                if self._connected:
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
        if self.on_device_identity and public_key:
            try:
                self.on_device_identity(public_key)
            except Exception as e:
                logger.error(f"Database selection for {public_key[:8]} failed: {e}")
        self.db.set_device_info(
            public_key=public_key,
            name=self._device_name,
            self_info=json.dumps(self._self_info, default=str)
        )

    async def _connect(self):
        """Connect to device via BLE, TCP, or serial and subscribe to events."""
        from meshcore import MeshCore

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
            self._store_device_identity()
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
                    logger.info(f"Device max_channels={self._max_channels}, "
                                f"fw_ver_code={self._fw_ver_code}, "
                                f"path_hash_mode={self._path_hash_mode}")
            except Exception as e:
                logger.warning(f"Could not fetch device_info: {e}")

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

            # Cache channel secrets for pkt_payload computation
            await self._load_channel_secrets()

            # Start auto message fetching (events fire on new messages)
            await self.mc.start_auto_message_fetching()

            # Start BLE keepalive to detect zombie connections
            if self.config.use_ble:
                if self._ble_keepalive_task and not self._ble_keepalive_task.done():
                    self._ble_keepalive_task.cancel()
                self._ble_keepalive_task = asyncio.ensure_future(self._ble_keepalive_loop())
                self._ble_permanently_failed = False

            # Seed liveness so the rx-stale watcher doesn't reconnect us
            # immediately on a quiet mesh.
            self._last_rx_at = time.time()

            # Start periodic liveness watcher — heals degraded long-lived
            # connections (TCP especially) without waiting for an external
            # watchdog. Restart cleanly across reconnects.
            if self._liveness_task and not self._liveness_task.done():
                self._liveness_task.cancel()
            self._liveness_task = asyncio.ensure_future(self._liveness_watcher_loop())

            # Pin the device RTC to the host clock — runs once immediately, then
            # hourly. Restarted on every reconnect, same as the watcher above.
            if self._clock_sync_task and not self._clock_sync_task.done():
                self._clock_sync_task.cancel()
            self._clock_sync_task = asyncio.ensure_future(self._clock_sync_loop())

        except Exception as e:
            logger.error(f"Device connection failed: {e}")
            self._connected = False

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
            self._sync_contacts_to_db()
        else:
            self._contacts_sync_pending = True
            logger.warning("Device returned no contacts at startup; they are "
                           "synced to the database when the list arrives")

    async def _on_contacts_list(self, event):
        """A full contact list arrived: sync the DB if startup could not."""
        if not getattr(self, '_contacts_sync_pending', False):
            return
        await asyncio.sleep(0)       # meshcore merges the list in its own handler
        if self.mc and self.mc.contacts:
            self._contacts_sync_pending = False
            logger.info("Contacts arrived from device after startup")
            self._sync_contacts_to_db()

    async def _load_channel_secrets(self):
        """Load channel secrets from device for pkt_payload computation and persist to DB."""
        # A slot is empty iff firmware returns no name for it. The returned
        # "secret" on an empty slot is not reliable — some firmwares send all
        # zeros, others send SHA256("")[:16] — so we anchor on name presence.
        EMPTY_SECRET = '0' * 32
        # Removing a channel empties its slot in place, so configured channels
        # can sit behind any number of empty slots: every slot is read. Only a
        # run of failed reads (lost replies, a dead link) ends the scan early.
        consecutive_errors = 0
        valid_channel_indices = set()
        empty_indices = set()   # slots the device itself reported as empty
        try:
            for idx in range(self._max_channels):
                try:
                    event = await self.mc.commands.get_channel(idx)
                except Exception:
                    event = None
                if _event_failed(event):
                    consecutive_errors += 1
                    if consecutive_errors >= 3:
                        logger.warning(
                            f"Channel scan stopped at slot {idx} after 3 failed reads")
                        break
                    continue
                consecutive_errors = 0

                data = getattr(event, 'payload', None) or {}
                secret = data.get('channel_secret', data.get('secret', b''))
                if isinstance(secret, bytes):
                    secret = secret.hex()
                name = data.get('channel_name', data.get('name', ''))
                if isinstance(name, str):
                    name = name.strip('\x00').strip()
                secret_valid = (
                    isinstance(secret, str)
                    and len(secret) == 32
                    and secret != EMPTY_SECRET
                )
                if name and secret_valid:
                    self._channel_secrets[idx] = secret
                    # Persist to DB so API endpoints can read without device calls
                    self.db.upsert_channel(idx, name, secret)
                    valid_channel_indices.add(idx)
                elif name:
                    # Channel exists but has no secret (e.g. Public)
                    self.db.upsert_channel(idx, name, None)
                    valid_channel_indices.add(idx)
                else:
                    empty_indices.add(idx)

            # Remove stale channels from DB that no longer exist on the device.
            # Only slots the device answered as empty: a slot that was not
            # read, or whose read failed, says nothing about the channel.
            if valid_channel_indices:
                db_channels = self.db.get_channels()
                for ch in db_channels:
                    if ch['idx'] in empty_indices:
                        self.db.delete_channel(ch['idx'])
                        logger.debug(f"Removed stale channel {ch['idx']} ({ch['name']}) from DB")

            logger.info(f"Cached {len(self._channel_secrets)} channel secrets")
        except Exception as e:
            logger.error(f"Failed to load channel secrets: {e}")

    def _refresh_channel_secret(self, channel_idx: int) -> Optional[str]:
        """Re-read a single channel from the device and update local caches.

        Returns the current secret (hex string) for use in pkt_payload
        computation. Deleting a channel on the device shifts later indices
        down, so the boot-time _channel_secrets cache can map this idx to
        a stale or removed channel; re-querying guarantees we encrypt the
        echo-correlation candidates with the right key.
        """
        if not self.is_connected:
            return self._channel_secrets.get(channel_idx)
        try:
            info = self.get_channel_info(channel_idx)
        except Exception as e:
            logger.warning(f"_refresh_channel_secret({channel_idx}) failed: {e}")
            return self._channel_secrets.get(channel_idx)
        if not info:
            # get_channel_info() returns None for a timeout, a lost reply or an
            # empty payload: the read failed, which says nothing about the
            # slot. Keep the cache and the channels row (an empty slot comes
            # back as a CHANNEL_INFO without a name, never as None).
            logger.warning(f"_refresh_channel_secret({channel_idx}): no reply, "
                           f"keeping the cached secret")
            return self._channel_secrets.get(channel_idx)
        secret = info.get('secret') or ''
        name = info.get('name') or ''
        if not (isinstance(secret, str) and len(secret) == 32 and secret != '0' * 32):
            # Channel slot exists but has no usable secret (e.g. Public)
            return None
        old = self._channel_secrets.get(channel_idx)
        if old != secret:
            self._channel_secrets[channel_idx] = secret
            logger.info(f"Channel idx {channel_idx} ('{name}') secret refreshed (cache was stale)")
            try:
                if name:
                    self.db.upsert_channel(channel_idx, name, secret)
            except Exception as e:
                logger.debug(f"DB upsert for channel {channel_idx} failed: {e}")
        return secret

    async def _subscribe_events(self):
        """Subscribe to all relevant device events."""
        from meshcore.events import EventType

        handlers = [
            (EventType.CHANNEL_MSG_RECV, self._on_channel_message),
            (EventType.CONTACT_MSG_RECV, self._on_dm_received),
            (EventType.MSG_SENT, self._on_msg_sent),
            (EventType.ACK, self._on_ack),
            (EventType.ADVERTISEMENT, self._on_advertisement),
            (EventType.PATH_UPDATE, self._on_path_update),
            (EventType.NEW_CONTACT, self._on_new_contact),
            (EventType.RX_LOG_DATA, self._on_rx_log_data),
            (EventType.DISCONNECTED, self._on_disconnected),
            (EventType.CONTACTS, self._on_contacts_list),
        ]

        for event_type, handler in handlers:
            sub = self.mc.subscribe(event_type, handler)
            self._subscriptions.append(sub)
            logger.debug(f"Subscribed to {event_type.value}")

    async def _ble_keepalive_loop(self):
        """Periodically send a lightweight command to detect BLE zombie connections.

        BLE connections can enter a state where notifications (reads) still
        arrive but writes silently fail.  A periodic write detects this early
        and triggers reconnection before the user encounters the problem.
        """
        BLE_KEEPALIVE_INTERVAL = 60  # seconds
        while True:
            await asyncio.sleep(BLE_KEEPALIVE_INTERVAL)
            if not self._connected or not self.mc:
                return  # stop if disconnected by other means
            try:
                await asyncio.wait_for(
                    self.mc.commands.get_bat(),
                    timeout=10,
                )
                logger.debug("BLE keepalive OK")
            except Exception as e:
                logger.warning(f"BLE keepalive failed: {e} — marking for restart")
                self._connected = False
                self._ble_permanently_failed = True
                if self.socketio:
                    self.socketio.emit('device_status', {
                        'connected': False,
                    }, namespace='/chat')
                return

    def _sync_contacts_to_db(self):
        """Sync device contacts to database (bidirectional).

        - Upserts device contacts with source='device'
        - Downgrades DB contacts marked 'device' that are no longer on device to 'advert'
        """
        if not self.mc or not self.mc.contacts:
            return

        device_keys = set()
        for pubkey, contact in self.mc.contacts.items():
            # last_advert from meshcore is Unix timestamp (int) or None
            last_adv = contact.get('last_advert')
            last_advert_val = str(int(last_adv)) if last_adv and isinstance(last_adv, (int, float)) and last_adv > 0 else None

            self.db.upsert_contact(
                public_key=pubkey,
                name=contact.get('adv_name', ''),
                type=contact.get('type', 0),
                flags=contact.get('flags', 0),
                out_path=contact.get('out_path', ''),
                out_path_len=contact.get('out_path_len', 0),
                last_advert=last_advert_val,
                adv_lat=contact.get('adv_lat'),
                adv_lon=contact.get('adv_lon'),
                source='device',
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
        if not self._loop or not self._loop.is_running():
            raise RuntimeError("DeviceManager event loop not running")
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result(timeout=timeout)

    def stop(self):
        """Disconnect from device and stop the background thread."""
        logger.info("Stopping DeviceManager...")

        # Cancel BLE keepalive
        if self._ble_keepalive_task and not self._ble_keepalive_task.done():
            self._ble_keepalive_task.cancel()
            self._ble_keepalive_task = None

        # Cancel liveness watcher
        if self._liveness_task and not self._liveness_task.done():
            self._liveness_task.cancel()
            self._liveness_task = None

        # Cancel device-clock sync
        if self._clock_sync_task and not self._clock_sync_task.done():
            self._clock_sync_task.cancel()
            self._clock_sync_task = None

        if self.mc and self._loop and self._loop.is_running():
            try:
                future = asyncio.run_coroutine_threadsafe(
                    self.mc.disconnect(), self._loop
                )
                future.result(timeout=5)
            except Exception as e:
                logger.warning(f"Error during disconnect: {e}")

        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)

        if self._thread:
            self._thread.join(timeout=5)

        self._connected = False
        self.mc = None
        self._subscriptions.clear()
        logger.info("DeviceManager stopped")

    # ================================================================
    # Event Handlers (async — run in device manager thread)
    # ================================================================

    async def _on_channel_message(self, event):
        """Handle incoming channel message."""
        try:
            data = getattr(event, 'payload', {})
            ts = data.get('timestamp', int(time.time()))
            raw_text = data.get('text', '')
            channel_idx = data.get('channel_idx', 0)

            # Parse sender from "SenderName: message" format
            if ':' in raw_text:
                sender, content = raw_text.split(':', 1)
                sender = sender.strip()
                content = content.strip()
            else:
                sender = 'Unknown'
                content = raw_text

            # Self-echo guard for raw resends.
            #
            # CMD_SEND_RAW_PACKET (used by /api/messages/<id>/resend) bypasses
            # firmware's sendFlood() and therefore the _tables->hasSeen()
            # self-mark. The 160-entry seen-table is RAM-only and rolls over
            # in minutes on a busy mesh, so a resend issued after the original's
            # hash got evicted comes back via repeater echo, passes hasSeen
            # ("not seen"), and is delivered to companion as RESP_CODE_CHANNEL_MSG_RECV.
            # Without this guard the user sees their own resend pop up as an
            # incoming message from themselves.
            #
            # Compute the same pkt_payload we would have stored for the original
            # send and ask the DB if we already have an own row with that hash.
            # The sender's name is not compared: a message sent before a rename
            # carries the old one, and only our own packet can match anyway.
            sender_ts = data.get('sender_timestamp')
            txt_type = data.get('txt_type', 0)
            if sender_ts:
                try:
                    secret = self._channel_secrets.get(channel_idx)
                    if secret:
                        expected_pkt_payload = _compute_pkt_payload(
                            secret, sender_ts, txt_type, raw_text
                        )
                        if self.db.has_own_channel_message_with_pkt_payload(
                            expected_pkt_payload
                        ):
                            logger.info(
                                f"Self-echo of own ch{channel_idx} msg detected "
                                f"(sender_ts={sender_ts}) — stale resend "
                                f"firmware-loopback. Skipping insertion."
                            )
                            return
                except Exception as e:
                    # Don't let detection failures drop legitimate inbound
                    # messages — fall through to normal handling.
                    logger.debug(f"Self-echo check inconclusive: {e}")

            # Check if sender is blocked (store but don't emit)
            blocked_names = self.db.get_blocked_contact_names()
            is_blocked = sender in blocked_names

            # Recombine masked path_len + path_hash_mode (lib 2.x splits them)
            # so decode_path_len() works downstream.
            path_len_packed = pack_path_len(data)
            msg_id = self.db.insert_channel_message(
                channel_idx=channel_idx,
                sender=sender,
                content=content,
                timestamp=ts,
                sender_timestamp=data.get('sender_timestamp'),
                snr=data.get('SNR', data.get('snr')),
                path_len=path_len_packed,
                pkt_payload=data.get('pkt_payload'),
                raw_json=json.dumps(data, default=str),
            )

            logger.info(f"Channel msg #{msg_id} from {sender} on ch{channel_idx}")

            if is_blocked:
                logger.debug(f"Blocked channel msg from {sender}, stored but not emitted")
                return

            if self.socketio:
                snr = data.get('SNR', data.get('snr'))
                path_len_raw = path_len_packed
                pkt_payload = data.get('pkt_payload')

                # Decode path_len into hop_count and path_hash_size
                hop_count = None
                path_hash_size = 1
                if path_len_raw is not None:
                    hop_count, path_hash_size, _ = decode_path_len(path_len_raw)

                # Compute packet hash from pkt_payload (frontend builds URL)
                packet_hash = None
                if pkt_payload:
                    try:
                        raw = bytes([GRP_TXT_TYPE_BYTE]) + bytes.fromhex(pkt_payload)
                        packet_hash = hashlib.sha256(raw).hexdigest()[:16].upper()
                    except (ValueError, TypeError):
                        pass

                self.socketio.emit('new_message', {
                    'type': 'channel',
                    'channel_idx': channel_idx,
                    'sender': sender,
                    'content': content,
                    'timestamp': ts,
                    'id': msg_id,
                    'snr': snr,
                    'path_len': path_len_raw,
                    'hop_count': hop_count,
                    'path_hash_size': path_hash_size,
                    'pkt_payload': pkt_payload,
                    'packet_hash': packet_hash,
                }, namespace='/chat')
                logger.debug(f"SocketIO emitted new_message for ch{channel_idx} msg #{msg_id}")

        except Exception as e:
            logger.error(f"Error handling channel message: {e}")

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
        db_contact = self.db.get_contact_by_prefix(key)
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
        try:
            data = getattr(event, 'payload', {})

            # Repeater CLI replies (txt_type=1 CLI_DATA) awaited by
            # repeater_cmd_wait() are consumed here and never stored as
            # chat DMs. Unmatched CLI replies (e.g. console fire-and-forget
            # `cmd`) keep the legacy behavior and land in the DM panel.
            if data.get('txt_type') == 1:
                waiter = self._cli_waiter
                prefix = (data.get('pubkey_prefix') or '').lower()
                if waiter and prefix and waiter['prefix'] == prefix:
                    waiter['reply'] = data.get('text', '')
                    waiter['event'].set()
                    logger.debug(f"CLI reply consumed from {prefix}")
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

            # Receiver-side dedup: skip duplicate retries
            sender_ts = data.get('sender_timestamp')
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
                    return

            # Check if sender is blocked
            is_blocked = not orphan and self.db.is_contact_blocked(sender_key)

            if not orphan:
                # A DM carries no type or flags: take them from the device
                # contact; without one (None) upsert_contact keeps the stored
                # ones, so a repeater does not turn into a plain contact
                on_device = ((self.mc.contacts or {}).get(sender_key) if self.mc else None) or {}
                self.db.upsert_contact(
                    public_key=sender_key,
                    name=sender_name,  # empty string won't overwrite existing name
                    type=on_device.get('type'),
                    flags=on_device.get('flags'),
                    source='message',
                )
                # Earlier DMs from this sender, stored while its key was unknown
                self.db.relink_orphaned_incoming_dms([sender_key])

            txt_type = data.get('txt_type') or 0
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
            )

            if orphan:
                logger.warning(f"DM #{dm_id} from unknown sender {raw_sender or '(no key)'}: "
                               f"stored without a contact until its key is known")
                return

            if txt_type == TXT_TYPE_CLI_COMMAND:
                # The companion hands these over only when it refused to run
                # them, so this is someone trying to drive our node remotely.
                logger.warning(f"DM #{dm_id}: remote CLI command from "
                               f"{sender_name or sender_key[:12]} (not executed): {content!r}")
            else:
                logger.info(f"DM #{dm_id} from {sender_name or sender_key[:12]}")

            if is_blocked:
                logger.debug(f"Blocked DM from {sender_key[:12]}, stored but not emitted")
                return

            if self.socketio:
                # Demo mode: a DM from a repeater, room server or sensor (a CLI
                # reply, say) goes to unlocked clients only, never to visitors.
                target = {}
                if demo_guard.is_demo() and not demo_guard.is_chat_type(
                        self.contact_type(sender_key, on_device)):
                    target = {'to': demo_guard.OWNER_ROOM}
                self.socketio.emit('new_message', {
                    'type': 'dm',
                    'contact_pubkey': sender_key,
                    'sender': sender_name or sender_key[:12],
                    'content': content,
                    'timestamp': ts,
                    'id': dm_id,
                    'txt_type': txt_type,
                }, namespace='/chat', **target)

        except Exception as e:
            logger.error(f"Error handling DM: {e}")

    async def _on_msg_sent(self, event):
        """Handle confirmation that our message was sent."""
        try:
            data = getattr(event, 'payload', {})
            expected_ack = _to_str(data.get('expected_ack'))
            msg_type = data.get('txt_type', 0)

            # txt_type 0 = DM, 1 = channel
            if msg_type == 0 and expected_ack:
                # DM sent confirmation — store expected_ack for delivery tracking
                logger.debug(f"DM sent, expected_ack={expected_ack}")

        except Exception as e:
            logger.error(f"Error handling msg_sent: {e}")

    async def _on_ack(self, event):
        """Handle ACK (delivery confirmation for DM)."""
        try:
            data = getattr(event, 'payload', {})
            # FIX: ACK event payload uses 'code', not 'expected_ack'
            ack_code = _to_str(data.get('code', data.get('expected_ack')))

            if not ack_code:
                return

            # Check if this ACK belongs to a pending DM retry
            dm_id = self._pending_acks.get(ack_code)

            # Only store if not already stored (retry task may have handled it)
            existing = self.db.get_ack_for_dm(ack_code)
            if existing:
                return

            self.db.insert_ack(
                expected_ack=ack_code,
                snr=data.get('snr'),
                rssi=data.get('rssi'),
                route_type=data.get('route_type', ''),
                dm_id=dm_id,
            )

            logger.info(f"ACK received: {ack_code}" +
                         (f" (dm_id={dm_id})" if dm_id else ""))

            if self.socketio:
                # Emit the ORIGINAL expected_ack (from DB) so frontend can match
                # the DOM element. Retry sends generate new ack codes, but the
                # DOM still has the original expected_ack from the first send.
                original_ack = ack_code
                if dm_id:
                    dm = self.db.get_dm_by_id(dm_id)
                    if dm and dm.get('expected_ack'):
                        original_ack = dm['expected_ack']
                self.socketio.emit('ack', {
                    'expected_ack': original_ack,
                    'dm_id': dm_id,
                    'snr': data.get('snr'),
                    'rssi': data.get('rssi'),
                    'route_type': data.get('route_type', ''),
                }, namespace='/chat')

            # Store delivery info and cancel retry task
            if dm_id:
                # Store delivery info from retry context (before cancel races)
                ctx = self._retry_context.pop(dm_id, None)
                if ctx:
                    self.db.update_dm_delivery_info(
                        dm_id, ctx['attempt'], ctx['max_attempts'], ctx['path'],
                        ctx.get('hash_size', 1))
                    if self.socketio:
                        self.socketio.emit('dm_delivered_info', {
                            'dm_id': dm_id,
                            'attempt': ctx['attempt'],
                            'max_attempts': ctx['max_attempts'],
                            'path': ctx['path'],
                            'hash_size': ctx.get('hash_size', 1),
                        }, namespace='/chat')
                    # If path is empty (FLOOD delivery), schedule delayed read from device
                    if not ctx['path']:
                        dm_rec = self.db.get_dm_by_id(dm_id)
                        contact_pk = dm_rec.get('contact_pubkey', '') if dm_rec else ''
                        if contact_pk:
                            asyncio.ensure_future(
                                self._delayed_path_backfill(dm_id, contact_pk))

                task = self._retry_tasks.get(dm_id)
                if task and not task.done():
                    task.cancel()
                    logger.info(f"Cancelled retry task for dm_id={dm_id} (ACK received)")
                # Cleanup all pending acks for this DM
                stale = [k for k, v in self._pending_acks.items() if v == dm_id]
                for k in stale:
                    self._pending_acks.pop(k, None)
                self._retry_tasks.pop(dm_id, None)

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

            self.db.insert_advertisement(
                public_key=pubkey,
                name=name,
                type=adv_type,
                lat=adv_lat,
                lon=adv_lon,
                timestamp=int(time.time()),
                snr=data.get('snr'),
            )

            # Upsert to contacts with last_advert timestamp. Flags come only
            # from the device contact; a missing type (None) or missing flags
            # leave the stored values in place.
            self.db.upsert_contact(
                public_key=pubkey,
                name=name,
                type=known_type,
                flags=contact.get('flags'),
                adv_lat=adv_lat,
                adv_lon=adv_lon,
                last_advert=str(int(time.time())),
                source='advert',
            )

            # If manual mode: add cache-only contacts to pending list
            # (meshcore may fire ADVERTISEMENT instead of NEW_CONTACT for
            # contacts already in mc.pending_contacts or after restart)
            if (self._is_manual_approval_enabled()
                    and pubkey not in (self.mc.contacts or {})
                    and pubkey not in (self.mc.pending_contacts or {})
                    and not self.db.is_contact_ignored(pubkey)
                    and not self.db.is_contact_blocked(pubkey)):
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
                if self.socketio:
                    self.socketio.emit('pending_contact', {
                        'public_key': pubkey,
                        'name': name,
                        'type': adv_type,
                    }, namespace='/chat')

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
            self.db.insert_path(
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

            # Invalidate contacts cache so UI gets fresh path data
            try:
                from app.routes.api import invalidate_contacts_cache
                invalidate_contacts_cache()
            except ImportError:
                pass

            # Notify UI about path change
            if self.socketio:
                self.socketio.emit('path_changed', {
                    'public_key': pubkey,
                }, namespace='/chat')

            # Backup: check for pending DM to this contact
            for ack_code, dm_id in list(self._pending_acks.items()):
                dm = self.db.get_dm_by_id(dm_id)
                if dm and dm.get('contact_pubkey') == pubkey and dm.get('direction') == 'out':
                    existing_ack = self.db.get_ack_for_dm(ack_code)
                    if not existing_ack:
                        self.db.insert_ack(
                            expected_ack=ack_code,
                            route_type='PATH_FLOOD',
                            dm_id=dm_id,
                        )
                        logger.info(f"PATH delivery confirmed for dm_id={dm_id}")
                        if self.socketio:
                            self.socketio.emit('ack', {
                                'expected_ack': ack_code,
                                'dm_id': dm_id,
                                'route_type': 'PATH_FLOOD',
                            }, namespace='/chat')
                        # Store delivery info — use path from PATH event (actual discovered route)
                        ctx = self._retry_context.pop(dm_id, None)
                        discovered_path = data.get('path', '')
                        # Derive hash_size from PATH event's path_hash_mode, fallback to ctx
                        disc_hash_size = ctx.get('hash_size', 1) if ctx else 1
                        path_hash_mode = data.get('path_hash_mode')
                        if isinstance(path_hash_mode, int) and path_hash_mode >= 0:
                            disc_hash_size = path_hash_mode + 1
                        if ctx:
                            self.db.update_dm_delivery_info(
                                dm_id, ctx['attempt'], ctx['max_attempts'], discovered_path,
                                disc_hash_size)
                            if self.socketio:
                                self.socketio.emit('dm_delivered_info', {
                                    'dm_id': dm_id,
                                    'attempt': ctx['attempt'],
                                    'max_attempts': ctx['max_attempts'],
                                    'path': discovered_path,
                                    'hash_size': disc_hash_size,
                                }, namespace='/chat')
                            # If path still empty, schedule delayed read from device contacts
                            if not discovered_path and pubkey:
                                asyncio.ensure_future(
                                    self._delayed_path_backfill(dm_id, pubkey))
                        # Cancel retry task — delivery already confirmed
                        task = self._retry_tasks.get(dm_id)
                        if task and not task.done():
                            task.cancel()
                            logger.info(f"Cancelled retry task for dm_id={dm_id} (PATH confirmed)")
                        stale_acks = [k for k, v in self._pending_acks.items() if v == dm_id]
                        for k in stale_acks:
                            self._pending_acks.pop(k, None)
                        self._retry_tasks.pop(dm_id, None)
                    break  # Only confirm the most recent pending DM to this contact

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
                    recent = self.db.get_recent_delivered_dm_with_empty_path(pubkey)
                    if recent:
                        self.db.update_dm_delivery_info(
                            recent['id'], recent['delivery_attempt'],
                            recent['delivery_max_attempts'], discovered_path,
                            backfill_hash_size)
                        if self.socketio:
                            self.socketio.emit('dm_delivered_info', {
                                'dm_id': recent['id'],
                                'attempt': recent['delivery_attempt'],
                                'max_attempts': recent['delivery_max_attempts'],
                                'path': discovered_path,
                                'hash_size': backfill_hash_size,
                            }, namespace='/chat')
                        logger.debug(f"Updated delivery path for dm_id={recent['id']} "
                                     f"with discovered path {discovered_path[:16]}")
                else:
                    # PATH event had no path data — schedule delayed read from device
                    recent = self.db.get_recent_delivered_dm_with_empty_path(pubkey)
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

            # Only process GRP_TXT channel message echoes
            if payload_type != _PAYLOAD_TYPE_GRP_TXT:
                return

            if not pkt_payload:
                return

            snr = data.get('snr')
            self._process_echo(pkt_payload, path, snr, hash_size=hash_size,
                               transport_codes=transport_codes)

        except Exception as e:
            logger.error(f"Error handling RX_LOG_DATA: {e}")

    def _refresh_raw_packet_if_drifted(self, pe: dict, actual_pkt_payload: str) -> None:
        """Rebuild raw_packet when the echo's pkt_payload doesn't match our ts+0 guess.

        Called from _process_echo under _echo_lock once a sent message is
        correlated with its echo. If firmware ended up using a different
        sender_timestamp than our local clock predicted, the raw_packet stored
        at send time would resend a packet with a different hash than the
        original. We rebuild from the actual pkt_payload so resend dedupes
        cleanly at the repeaters.
        """
        guess = pe.get('guess_pkt_payload')
        if guess == actual_pkt_payload:
            return  # ts+0 guess was correct, nothing to refresh
        try:
            scope = self.db.get_channel_scope(pe['channel_idx'])
        except Exception as e:
            logger.warning(f"Failed to fetch scope for raw_packet refresh: {e}")
            return
        try:
            raw_packet = _build_grp_txt_raw_packet(
                actual_pkt_payload,
                scope_key_hex=scope['key_hex'] if scope else None,
                path_hash_size=self.path_hash_size,
            )
            if raw_packet:
                self.db.update_message_raw_packet(pe['msg_id'], raw_packet)
                logger.debug(f"Refreshed raw_packet for msg #{pe['msg_id']} (clock-drift correction)")
        except Exception as e:
            logger.warning(f"Failed to refresh raw_packet for msg #{pe['msg_id']}: {e}")

    def _get_channel_hash(self, channel_idx: int) -> str:
        """Get the expected channel hash byte (hex) for a channel index."""
        import hashlib
        secret_hex = self._channel_secrets.get(channel_idx)
        if not secret_hex:
            return None
        return hashlib.sha256(bytes.fromhex(secret_hex)).digest()[0:1].hex()

    # Echo correlation windows. Exact payload matching is safe over a long
    # window (the payload is unique), and repeats do trickle in minutes late,
    # so it gets 5 min. The loose channel-hash fallback can mis-attribute a
    # foreign message on the same channel, so it keeps the original 60 s.
    _ECHO_MATCH_TTL = 300
    _ECHO_FALLBACK_TTL = 60
    _MAX_PENDING_ECHOES = 32

    def _register_pending_echo(self, msg_id: int, channel_idx: int,
                               pkt_payload: str = None,
                               expected_payloads=None,
                               guess_pkt_payload: str = None) -> None:
        """Arm echo correlation for a message we just put on air.

        Kept as a list, not a single slot: a resend (or a second send) used to
        overwrite the pending entry, so an echo arriving milliseconds later was
        filed as foreign traffic and its message stayed without a route badge.
        """
        entry = {
            'timestamp': time.time(),
            'channel_idx': channel_idx,
            'msg_id': msg_id,
            'pkt_payload': pkt_payload,
            'expected_payloads': expected_payloads or None,
            'guess_pkt_payload': guess_pkt_payload,
        }
        with self._echo_lock:
            # One entry per message — a resend refreshes its own, not a pile-up
            self._pending_echoes = [pe for pe in self._pending_echoes
                                    if pe['msg_id'] != msg_id]
            self._pending_echoes.append(entry)
            if len(self._pending_echoes) > self._MAX_PENDING_ECHOES:
                del self._pending_echoes[:-self._MAX_PENDING_ECHOES]

    def _process_echo(self, pkt_payload: str, path: str, snr: float = None,
                       hash_size: int = 1, transport_codes: str = None):
        """Classify and store an echo: sent echo or incoming echo.

        For sent messages: correlate with a pending send to get pkt_payload.
        For incoming: store as echo keyed by pkt_payload for route display.
        `transport_codes` is the packet's 4-byte region-scope stamp (hex), or
        None for an unscoped packet; stored as-is for region attribution.
        """
        with self._echo_lock:
            current_time = time.time()
            direction = 'incoming'
            matched = None
            match_stage = None  # which rule fired — recorded for support captures

            # Drop pending sends that are past any correlation window
            self._pending_echoes = [
                pe for pe in self._pending_echoes
                if current_time - pe['timestamp'] <= self._ECHO_MATCH_TTL]

            # Snapshot of what the matcher is about to work against. Only built
            # while a diagnostic capture runs: "no badge" reports hinge on why
            # an echo did *not* match, which nothing else records.
            diag = self.diagnostics
            diag_on = diag is not None and diag.recording
            pending_snapshot = [
                {
                    'msg_id': pe['msg_id'],
                    'channel_idx': pe['channel_idx'],
                    'age': round(current_time - pe['timestamp'], 2),
                    'has_pkt': pe['pkt_payload'] is not None,
                    'n_expected': len(pe.get('expected_payloads') or ()),
                }
                for pe in self._pending_echoes
            ] if diag_on else None

            # 1) Another repeater echoing a send we already correlated
            for pe in self._pending_echoes:
                if pe['pkt_payload'] == pkt_payload:
                    matched = pe
                    match_stage = 'repeat'
                    break

            # 2) Exact match against the payloads pre-computed at send time
            if matched is None:
                for pe in self._pending_echoes:
                    if pe['pkt_payload'] is not None:
                        continue
                    if pkt_payload in (pe.get('expected_payloads') or ()):
                        pe['pkt_payload'] = pkt_payload
                        self.db.update_message_pkt_payload(pe['msg_id'], pkt_payload)
                        self._refresh_raw_packet_if_drifted(pe, pkt_payload)
                        logger.info(f"Echo: matched pkt_payload with sent msg #{pe['msg_id']}, path={path}")
                        matched = pe
                        match_stage = 'exact'
                        break

            # 3) Fallback: channel hash matching (no secret available)
            if matched is None:
                echo_hash = pkt_payload[:2] if pkt_payload else None
                for pe in self._pending_echoes:
                    if pe['pkt_payload'] is not None or pe.get('expected_payloads'):
                        continue
                    if current_time - pe['timestamp'] > self._ECHO_FALLBACK_TTL:
                        continue
                    expected_hash = self._get_channel_hash(pe['channel_idx'])
                    if expected_hash and echo_hash and expected_hash == echo_hash:
                        pe['pkt_payload'] = pkt_payload
                        self.db.update_message_pkt_payload(pe['msg_id'], pkt_payload)
                        self._refresh_raw_packet_if_drifted(pe, pkt_payload)
                        logger.info(f"Echo: correlated pkt_payload with sent msg #{pe['msg_id']} (channel hash fallback), path={path}")
                        matched = pe
                        match_stage = 'fallback'
                        break

            if matched is not None:
                direction = 'sent'
            elif self._pending_echoes:
                logger.debug("Echo: no pending send matches this payload — not ours")

            if diag_on:
                diag.record('echo', direction=direction, path=path, snr=snr,
                            hash_size=hash_size, codes=transport_codes,
                            pkt=pkt_payload,
                            match=match_stage,
                            msg_id=matched['msg_id'] if matched else None,
                            pending=pending_snapshot)

            # Store echo in DB
            self.db.insert_echo(
                pkt_payload=pkt_payload,
                path=path,
                snr=snr,
                direction=direction,
                hash_size=hash_size,
                transport_codes=transport_codes,
            )

            logger.debug(f"Echo ({direction}): path={path} snr={snr} hash_size={hash_size} "
                         f"codes={transport_codes} pkt={pkt_payload[:16]}...")

            # Carry msg_id when the echo was correlated to a sent message —
            # the UI uses it to force-refresh that specific badge, bypassing
            # the "already has route info, skip" guard in refreshMessagesMeta.
            correlated_msg_id = matched['msg_id'] if matched else None

            # Emit SocketIO event for real-time UI update
            if self.socketio:
                payload = {
                    'pkt_payload': pkt_payload,
                    'path': path,
                    'snr': snr,
                    'direction': direction,
                    'hash_size': hash_size,
                }
                if correlated_msg_id is not None:
                    payload['msg_id'] = correlated_msg_id
                self.socketio.emit('echo', payload, namespace='/chat')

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
            if self.db.is_contact_ignored(pubkey) or self.db.is_contact_blocked(pubkey):
                last_adv = data.get('last_advert')
                last_advert_val = (
                    str(int(last_adv))
                    if last_adv and isinstance(last_adv, (int, float)) and last_adv > 0
                    else str(int(time.time()))
                )
                self.db.upsert_contact(
                    public_key=pubkey,
                    name=name,
                    type=data.get('type', data.get('adv_type', 0)),
                    adv_lat=data.get('adv_lat'),
                    adv_lon=data.get('adv_lon'),
                    last_advert=last_advert_val,
                    source='advert',
                )
                logger.info(f"Ignored/blocked contact advert: {name} ({pubkey[:8]}...)")
                return

            if self._is_manual_approval_enabled():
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
                    self.db.upsert_contact(
                        public_key=pubkey,
                        name=name,
                        type=data.get('type', data.get('adv_type', 0)),
                        flags=on_device.get('flags'),
                        out_path=on_device.get('out_path', ''),
                        out_path_len=on_device.get('out_path_len', 0),
                        adv_lat=data.get('adv_lat'),
                        adv_lon=data.get('adv_lon'),
                        last_advert=last_advert_val,
                        source='device',
                    )
                    return

                # Check if contact was previously known (in DB cache)
                existing = self.db.get_contact(pubkey)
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
                self.db.upsert_contact(
                    public_key=pubkey,
                    name=name,
                    type=data.get('type', data.get('adv_type', 0)),
                    adv_lat=data.get('adv_lat'),
                    adv_lon=data.get('adv_lon'),
                    last_advert=last_advert_val,
                    source='advert',  # cache-only until approved
                )

                # Auto-ignore: mark as ignored so it never shows up as pending
                if self._is_auto_ignore_new_adverts_enabled():
                    try:
                        self.db.set_contact_ignored(pubkey, True)
                        logger.info(f"Auto-ignored new advert: {name} ({pubkey[:8]}...)")
                    except Exception as e:
                        logger.warning(f"Failed to auto-ignore {pubkey[:8]}: {e}")
                    return  # no socket emit -> no badge -> no notification

                if self.socketio:
                    self.socketio.emit('pending_contact', {
                        'public_key': pubkey,
                        'name': name,
                        'type': data.get('type', data.get('adv_type', 0)),
                    }, namespace='/chat')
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
            self.db.upsert_contact(
                public_key=pubkey,
                name=name,
                type=data.get('type', data.get('adv_type', 0)),
                flags=data.get('flags'),
                out_path=data.get('out_path', ''),
                out_path_len=data.get('out_path_len', 0),
                adv_lat=data.get('adv_lat'),
                adv_lon=data.get('adv_lon'),
                last_advert=last_advert_val,
                source='device',
            )
            logger.info(f"New contact (auto-add): {name} ({pubkey[:8]}...)")

        except Exception as e:
            logger.error(f"Error handling new contact: {e}")

    async def _on_disconnected(self, event):
        """Handle device disconnection with auto-reconnect."""
        if self._intentional_disconnect:
            logger.debug("Device disconnected (intentional — force_reconnect in progress)")
            self._connected = False
            return
        logger.warning("Device disconnected")
        self._connected = False

        # Cancel BLE keepalive task
        if self._ble_keepalive_task and not self._ble_keepalive_task.done():
            self._ble_keepalive_task.cancel()
            self._ble_keepalive_task = None

        if self.socketio:
            self.socketio.emit('device_status', {
                'connected': False,
            }, namespace='/chat')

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
            # One reconnect owner at a time: the liveness watcher or a
            # route's force_reconnect may have run while we slept.
            if self._connected:
                logger.info("Already reconnected by another path; backoff stops")
                return
            if not self._reconnect_lock.acquire(blocking=False):
                logger.info("A forced reconnect is in progress; skipping this attempt")
                continue
            try:
                await self._connect()
                if self._connected:
                    logger.info("Reconnected successfully")
                    if self.socketio:
                        self.socketio.emit('device_status', {
                            'connected': True,
                        }, namespace='/chat')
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
            self._connected = False
            if self.socketio:
                self.socketio.emit('device_status', {'connected': False}, namespace='/chat')
            await self._connect()
            if self._connected and self.socketio:
                self.socketio.emit('device_status', {'connected': True}, namespace='/chat')
            return self._connected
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
        if not self._loop or not self._loop.is_running():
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
                return self._connected
            self._last_force_reconnect_at = now
            logger.warning("Forcing in-place reconnect (degraded connection detected)")
            future = asyncio.run_coroutine_threadsafe(self._force_reconnect_async(), self._loop)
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

    async def _sync_device_clock(self):
        """Set the device RTC from the host clock when it has drifted.

        The companion RTC free-runs between manual sets and drifts badly on
        boards without a 32 kHz crystal (~1 hour per few weeks observed).
        Everything the device stamps itself inherits that error — most visibly
        the sender_timestamp on repeater CLI packets, which the firmware's
        `clock sync` copies straight into the repeater's RTC.

        One-way only: CMD_SET_DEVICE_TIME is rejected by the firmware when the
        new value is older than the current one, so a device running *fast*
        cannot be corrected from here at all — it needs a reboot, which drops
        VolatileRTCClock back to its 2024 base and lets a forward set through.
        That case is logged loudly rather than retried silently every hour.
        """
        from meshcore.events import EventType

        # Below this, a set_time round-trip costs more than the drift it fixes.
        DRIFT_THRESHOLD_SEC = 30

        try:
            event = await asyncio.wait_for(self.mc.commands.get_time(), timeout=10)
        except Exception as e:
            logger.warning(f"Clock sync: could not read device time: {e}")
            return
        if event is None or getattr(event, 'type', None) == EventType.ERROR:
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
                f"Device clock is {drift}s AHEAD of the host — the firmware refuses to "
                f"move a clock backwards, so this cannot be fixed without rebooting "
                f"the device. Repeater clock syncs will carry the error until then."
            )
            return

        try:
            res = await asyncio.wait_for(self.mc.commands.set_time(host_ts), timeout=10)
        except Exception as e:
            logger.warning(f"Clock sync: set_time failed: {e}")
            return
        if res is None or getattr(res, 'type', None) == EventType.ERROR:
            logger.warning(f"Clock sync: device rejected set_time({host_ts})")
            return
        logger.info(f"Device clock was {-drift}s behind — synced to host time ({host_ts})")

    async def _clock_sync_loop(self):
        """Sync the device clock on connect, then hourly."""
        SYNC_INTERVAL_SEC = 3600
        try:
            while True:
                if self._connected and self.mc:
                    await self._sync_device_clock()
                await asyncio.sleep(SYNC_INTERVAL_SEC)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"Clock sync loop crashed: {e}")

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
                if not self._connected:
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

    # ================================================================
    # Command Methods (sync — called from Flask routes)
    # ================================================================

    def send_channel_message(self, channel_idx: int, text: str) -> Dict:
        """Send a message to a channel. Returns result dict.

        Before each send, the per-channel region scope (if any) is pushed to
        the firmware via CMD_SET_FLOOD_SCOPE_KEY. The scope-set + send pair is
        serialised under _send_lock so two Flask threads can't swap each
        other's send_scope at an await boundary. Channels without a mapping
        get an all-zero key so a previously-set scope doesn't leak across
        channels (firmware's send_scope is sticky until overwritten).
        """
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        # Look up scope outside the lock — DB is thread-safe and fast.
        try:
            scope = self.db.get_channel_scope(channel_idx)
        except Exception as e:
            logger.warning(f"get_channel_scope({channel_idx}) failed: {e}")
            scope = None

        try:
            with self._send_lock:
                scope_res = self.set_flood_scope_key(scope['key_hex'] if scope else None)
                # Degraded long-lived TCP: set_flood_scope_key can time out while
                # other commands still work. Force one in-place reconnect and
                # retry the scope+send pair before surfacing an error.
                if not scope_res.get('success') and scope_res.get('timed_out'):
                    logger.warning(
                        "set_flood_scope_key timed out — forcing reconnect and retrying send"
                    )
                    if self.force_reconnect():
                        scope_res = self.set_flood_scope_key(scope['key_hex'] if scope else None)
                if not scope_res.get('success'):
                    scope_name = scope['name'] if scope else 'none'
                    return {
                        'success': False,
                        'error': f"Could not set region scope ({scope_name}): {scope_res.get('error')}",
                    }
                event = self.execute(self.mc.commands.send_chan_msg(channel_idx, text))
                # The name the firmware just put in front of the text. A rename
                # waits for this lock, so it cannot change before it is read.
                sender = self.device_name

            # An ERROR reply means the firmware did not take the message (or
            # never answered). Storing it would show a send that did not happen.
            if _event_failed(event):
                reason = _event_error_text(event) if event is not None else 'no reply'
                logger.error(f"send_chan_msg on channel {channel_idx} failed: {reason}")
                return {'success': False,
                        'error': f'Device did not accept the message: {reason}'}

            # Store the sent message in database
            ts = int(time.time())
            msg_id = self.db.insert_channel_message(
                channel_idx=channel_idx,
                sender=sender,
                content=text,
                timestamp=ts,
                is_own=True,
                pkt_payload=getattr(event, 'payload', {}).get('pkt_payload') if event else None,
            )

            # Pre-compute expected pkt_payloads for echo correlation.
            # We try ts±3s to account for clock drift between host and firmware.
            # Refresh channel secret from the device first: deleting a channel
            # shifts subsequent indices down, so the cache loaded at startup
            # may map this idx to a different (or removed) channel.
            secret = self._refresh_channel_secret(channel_idx)
            expected_payloads = set()
            guess_pkt_payload = None
            if secret and sender:
                full_text = f"{sender}: {text}"
                for dt in range(-3, 4):
                    try:
                        candidate = _compute_pkt_payload(secret, ts + dt, 0, full_text)
                        expected_payloads.add(candidate)
                        if dt == 0:
                            guess_pkt_payload = candidate
                    except Exception:
                        pass

            # Capture raw_packet for raw resend. We use the ts+0 guess up front;
            # if echo correlation later matches a different ±dt candidate, the
            # _process_echo path rebuilds raw_packet from the actual pkt_payload.
            raw_packet = None
            if guess_pkt_payload:
                try:
                    raw_packet = _build_grp_txt_raw_packet(
                        guess_pkt_payload,
                        scope_key_hex=scope['key_hex'] if scope else None,
                        path_hash_size=self.path_hash_size,
                    )
                    if raw_packet:
                        self.db.update_message_raw_packet(msg_id, raw_packet)
                except Exception as e:
                    logger.warning(f"Failed to build raw_packet for msg #{msg_id}: {e}")

            # Register for echo correlation
            self._register_pending_echo(
                msg_id=msg_id,
                channel_idx=channel_idx,
                expected_payloads=expected_payloads or None,
                guess_pkt_payload=guess_pkt_payload,
            )

            # What we put on air and what we therefore expect to overhear —
            # the other half of every echo question in a support capture.
            diag = self.diagnostics
            if diag is not None and diag.recording:
                diag.record('send', msg_id=msg_id, channel_idx=channel_idx, ts=ts,
                            sender=sender, text=text,
                            scope=scope['name'] if scope else None,
                            has_secret=bool(secret),
                            guess=guess_pkt_payload,
                            expected=sorted(expected_payloads) if expected_payloads else [],
                            raw_packet=raw_packet)

            # Emit SocketIO event so sender's UI updates immediately
            if self.socketio:
                self.socketio.emit('new_message', {
                    'type': 'channel',
                    'channel_idx': channel_idx,
                    'sender': sender,
                    'content': text,
                    'timestamp': ts,
                    'is_own': True,
                    'id': msg_id,
                }, namespace='/chat')

            return {'success': True, 'message': 'Message sent', 'id': msg_id, 'timestamp': ts}

        except Exception as e:
            logger.error(f"Failed to send channel message: {e}")
            return {'success': False, 'error': str(e)}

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

    def resend_channel_message(self, msg_id: int) -> Dict:
        """Re-broadcast an own channel message verbatim so repeaters can dedupe.

        Looks up channel_messages.raw_packet (captured at send time, refreshed
        from echo correlation when clock drift is detected) and pushes the
        full wire bytes through CMD_SEND_RAW_PACKET. Repeaters that already
        forwarded the original packet ignore it via Mesh::hasSeen; repeaters
        that missed it can now pick it up — so the only new echoes we see are
        from previously-unreached nodes.
        """
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        if not self.supports_raw_resend:
            return {'success': False,
                    'error': f'Firmware too old for raw resend (need ≥1.16, '
                             f'device reports fw_ver_code={self._fw_ver_code})'}

        msg = self.db.get_channel_message_by_id(msg_id)
        if not msg:
            return {'success': False, 'error': f'Message #{msg_id} not found'}
        if not msg.get('is_own'):
            return {'success': False, 'error': 'Can only resend own messages'}
        raw_packet_hex = msg.get('raw_packet')
        if not raw_packet_hex:
            return {'success': False,
                    'error': 'Message has no raw_packet snapshot (likely sent before this feature was deployed)'}

        try:
            raw_packet = bytes.fromhex(raw_packet_hex)
        except ValueError as e:
            return {'success': False, 'error': f'Corrupt raw_packet: {e}'}

        cmd_frame = bytes([self._CMD_SEND_RAW_PACKET, 0]) + raw_packet  # priority 0
        try:
            from meshcore.events import EventType
            event = self.execute(
                self.mc.commands.send(cmd_frame, [EventType.OK, EventType.ERROR])
            )
            if event is None:
                return {'success': False, 'error': 'No response from device'}
            if event.type == EventType.ERROR:
                logger.warning(f"Resend msg #{msg_id} failed: payload={getattr(event, 'payload', None)}")
                return {'success': False, 'error': f'Device rejected resend: {_event_error_text(event)}'}
            logger.info(f"Resent channel msg #{msg_id} via CMD_SEND_RAW_PACKET ({len(raw_packet)} bytes)")

            # Re-arm echo correlation so incoming echoes for this packet hash
            # get classified as 'sent' and carry msg_id in the SocketIO emit —
            # that's what tells the UI to extend the repeater list on the
            # existing badge instead of skipping it.
            # When the message never caught its own echo it has no stored
            # payload, and that is exactly the case a resend should repair:
            # the bytes we just put back on air carry it, so recover it from
            # the snapshot and let the match write it onto the message row.
            stored_pkt_payload = msg.get('pkt_payload')
            expected = stored_pkt_payload or _payload_from_raw_packet(raw_packet)
            if expected:
                self._register_pending_echo(
                    msg_id=msg_id,
                    channel_idx=msg.get('channel_idx', 0),
                    pkt_payload=stored_pkt_payload,
                    expected_payloads={expected},
                    guess_pkt_payload=expected,
                )

            return {'success': True, 'message': 'Resent', 'id': msg_id, 'bytes': len(raw_packet)}
        except Exception as e:
            logger.error(f"resend_channel_message #{msg_id} failed: {e}")
            return {'success': False, 'error': str(e)}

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

    def _resolve_dm_recipient(self, key: str):
        """Find the device contact for a full public key or a unique prefix.

        Returns (contact, None) or (None, failure), failure being the
        result dict send_dm() returns.
        """
        matches = self._match_contact_key(key)
        if len(matches) == 1:
            return matches[0], None
        if matches:
            return None, {'success': False, 'error_kind': 'ambiguous',
                          'error': self._ambiguous_prefix_error(key, len(matches))}
        # Contact must exist on device to send DM
        return None, {'success': False, 'error_kind': 'not_found',
                      'error': (f'Contact not on device. '
                                f'Re-add {(key or "").strip().lower()[:12]}... '
                                f'via Contacts page.')}

    def contact_type(self, public_key: str, device_contact: Optional[Dict] = None):
        """A contact's node type: the device's, else the stored one, else None.

        The device contact wins because it is what the firmware acts on; the
        DB row only fills in for a contact the device does not hold.
        """
        key = (public_key or '').lower()
        if device_contact is None and self.mc and key:
            device_contact = (self.mc.contacts or {}).get(key)
        if device_contact and device_contact.get('type') is not None:
            return device_contact.get('type')
        stored = self.db.get_contact(key) if (self.db and key) else None
        return stored.get('type') if stored else None

    def send_dm(self, recipient_pubkey: str, text: str, chat_only: bool = False) -> Dict:
        """Send a direct message with background retry. Returns result dict.

        A failure carries error_kind, so a route can answer with the right
        status without parsing the text: 'not_connected', 'not_found' and
        'ambiguous' (the recipient), 'forbidden' (chat_only and the recipient
        is not a chat contact), 'timeout' and 'device' (the radio's reply),
        'exception'.

        chat_only is set for a locked demo visitor: a repeater, room server or
        sensor runs a plain-text DM from its admin as a CLI command, so only
        chat contacts may be addressed (see demo_guard).
        """
        if not self.is_connected:
            return {'success': False, 'error_kind': 'not_connected',
                    'error': 'Device not connected'}

        try:
            # Find contact in device's contact table. A key prefix must match
            # exactly one contact, and everything after this point (the stored
            # row, the ACK mapping, the retries) uses the contact's full key.
            contact, failure = self._resolve_dm_recipient(recipient_pubkey)
            if failure:
                return failure
            recipient_pubkey = contact.get('public_key', '').lower()

            # Checked on the exact contact about to be addressed, before
            # anything goes on air.
            if chat_only and not demo_guard.is_chat_type(
                    self.contact_type(recipient_pubkey, contact)):
                logger.info(f"Demo mode: refused DM to non-chat contact "
                            f"{recipient_pubkey[:12]}")
                return {'success': False, 'error_kind': 'forbidden',
                        'error': 'In demo mode direct messages can only be '
                                 'sent to chat contacts.'}

            # Generate timestamp once — same for all retries (enables receiver dedup)
            timestamp = int(time.time())

            event = self.execute(
                self.mc.commands.send_msg(contact, text,
                                          timestamp=timestamp, attempt=0)
            )

            event_data = getattr(event, 'payload', None) or {}

            if _event_failed(event):
                # The ERROR payload is a device ERR frame ({error_code,
                # code_string}) or a client-side {reason}; say which.
                logger.warning(f"Device error sending DM to {recipient_pubkey[:12]}: "
                               f"payload={event_data}, contact_type={type(contact).__name__}")
                if _reply_was_lost(event):
                    return {'success': False, 'timed_out': True, 'error_kind': 'timeout',
                            'error': 'Device error sending DM: device not responding (timeout)'}
                return {'success': False, 'error_kind': 'device',
                        'error': f'Device error sending DM: {_event_error_text(event)}'}

            ack = _to_str(event_data.get('expected_ack'))
            suggested_timeout = event_data.get('suggested_timeout', 15000)

            # Store sent DM in database (single record, not per-retry)
            dm_id = self.db.insert_direct_message(
                contact_pubkey=recipient_pubkey.lower(),
                direction='out',
                content=text,
                timestamp=timestamp,
                expected_ack=ack or None,
                pkt_payload=_to_str(event_data.get('pkt_payload')) or None,
            )

            # Register ack → dm_id mapping for _on_ack handler
            if ack:
                self._pending_acks[ack] = dm_id

            # Launch background retry task
            task = asyncio.run_coroutine_threadsafe(
                self._dm_retry_task(
                    dm_id, contact, text, timestamp,
                    ack, suggested_timeout
                ),
                self._loop
            )
            self._retry_tasks[dm_id] = task

            return {
                'success': True,
                'message': 'DM sent',
                'id': dm_id,
                'expected_ack': ack,
            }

        except Exception as e:
            logger.error(f"Failed to send DM: {e}")
            return {'success': False, 'error_kind': 'exception', 'error': str(e)}

    async def _change_path_async(self, contact, path_hex: str, hash_size: int = 1):
        """Change contact path on device with proper hash_size encoding."""
        path_hash_mode = hash_size - 1  # 0=1B, 1=2B, 2=3B
        await self.mc.commands.change_contact_path(contact, path_hex, path_hash_mode=path_hash_mode)
        # Invalidate contacts cache so UI gets fresh path data
        try:
            from app.routes.api import invalidate_contacts_cache
            invalidate_contacts_cache()
        except ImportError:
            pass

    async def _restore_primary_path(self, contact, contact_pubkey: str):
        """Restore the primary configured path on the device after retry exhaustion."""
        try:
            primary = self.db.get_primary_contact_path(contact_pubkey)
            if primary:
                await self._change_path_async(contact, primary['path_hex'], primary['hash_size'])
                logger.info(f"Restored primary path for {contact_pubkey[:12]}")
            else:
                logger.debug(f"No primary path to restore for {contact_pubkey[:12]}")
        except Exception as e:
            logger.warning(f"Failed to restore primary path for {contact_pubkey[:12]}: {e}")

    async def _dm_retry_send_and_wait(self, contact, text, timestamp, attempt,
                                       dm_id, suggested_timeout, min_wait):
        """Send a DM retry attempt and wait for ACK. Returns True if delivered."""
        from meshcore.events import EventType

        logger.debug(f"DM retry attempt #{attempt}: sending dm_id={dm_id}")

        try:
            result = await self.mc.commands.send_msg(
                contact, text, timestamp=timestamp, attempt=attempt
            )
        except Exception as e:
            logger.warning(f"DM retry #{attempt}: send error: {e}")
            return False

        if result.type == EventType.ERROR:
            logger.warning(f"DM retry #{attempt}: device error")
            return False

        retry_ack = _to_str(result.payload.get('expected_ack'))
        if retry_ack:
            self._pending_acks[retry_ack] = dm_id
            new_timeout = result.payload.get('suggested_timeout', suggested_timeout)
            wait_s = max(new_timeout / 1000 * 1.2, min_wait)

            logger.debug(f"DM retry #{attempt}: waiting {wait_s:.0f}s for ACK {retry_ack[:8]}...")

            ack_event = await self.mc.dispatcher.wait_for_event(
                EventType.ACK,
                attribute_filters={"code": retry_ack},
                timeout=wait_s
            )
            if ack_event:
                self._confirm_delivery(dm_id, retry_ack, ack_event)
                return True

            logger.debug(f"DM retry #{attempt}: no ACK received (timeout)")

        return False

    def _emit_retry_status(self, dm_id: int, expected_ack: str,
                            attempt: int, max_attempts: int):
        """Notify frontend about retry progress."""
        if self.socketio:
            self.socketio.emit('dm_retry_status', {
                'dm_id': dm_id,
                'expected_ack': expected_ack,
                'attempt': attempt,
                'max_attempts': max_attempts,
            }, namespace='/chat')

    def _emit_retry_failed(self, dm_id: int, expected_ack: str,
                            attempt: int = 0, max_attempts: int = 0):
        """Notify frontend that all retry attempts were exhausted."""
        if self.socketio:
            self.socketio.emit('dm_retry_failed', {
                'dm_id': dm_id,
                'expected_ack': expected_ack,
                'attempt': attempt,
                'max_attempts': max_attempts,
            }, namespace='/chat')

    @staticmethod
    def _paths_match(contact_out_path: str, contact_out_path_len: int,
                     contact_out_path_hash_mode: int,
                     configured_path: dict) -> bool:
        """Check if device's current path matches a configured path.

        contact_out_path_len holds the hop count (meshcore lib 2.x already
        masks the upper bits). contact_out_path_hash_mode is the hash-size
        mode: 0=1B, 1=2B, 2=3B per hop.
        """
        if contact_out_path_len <= 0:
            return False
        cfg_hash_size = configured_path['hash_size']
        device_hash_size = max(1, contact_out_path_hash_mode + 1) if contact_out_path_hash_mode >= 0 else 1
        if device_hash_size != cfg_hash_size:
            return False
        hop_count = contact_out_path_len
        meaningful_len = hop_count * device_hash_size * 2
        return (contact_out_path.lower()[:meaningful_len] ==
                configured_path['path_hex'].lower()[:meaningful_len])

    @staticmethod
    def _extract_path_hex(out_path: str, out_path_len: int, out_path_hash_mode: int = 0) -> str:
        """Extract meaningful hex portion from a device contact path.

        out_path_len holds the hop count. out_path_hash_mode is the hash-size
        mode: 0=1B, 1=2B, 2=3B per hop.
        """
        if out_path_len <= 0 or not out_path:
            return ''
        hop_count = out_path_len
        hash_size = max(1, out_path_hash_mode + 1) if out_path_hash_mode >= 0 else 1
        meaningful_len = hop_count * hash_size * 2
        return out_path[:meaningful_len].lower() if meaningful_len > 0 else ''

    async def _delayed_path_backfill(self, dm_id: int, pubkey: str, delay: float = 3.0):
        """After a FLOOD delivery with empty path, wait and read the contact's updated path."""
        try:
            await asyncio.sleep(delay)
            if not self.mc or not self.mc.contacts:
                return
            contact = self.mc.contacts.get(pubkey)
            if not contact:
                return
            out_path = contact.get('out_path', '')
            out_path_len = contact.get('out_path_len', -1)
            out_path_hash_mode = contact.get('out_path_hash_mode', 0)
            path_hex = self._extract_path_hex(out_path, out_path_len, out_path_hash_mode)
            bf_hash_size = max(1, out_path_hash_mode + 1) if (out_path_len > 0 and out_path_hash_mode >= 0) else 1
            if not path_hex:
                logger.debug(f"Delayed path backfill: still no path for dm_id={dm_id}")
                return
            # Check DB — only update if delivery_path is still empty
            dm = self.db.get_dm_by_id(dm_id)
            if not dm or dm.get('delivery_path'):
                return  # already has a path, skip
            self.db.update_dm_delivery_info(
                dm_id,
                dm.get('delivery_attempt') or 1,
                dm.get('delivery_max_attempts') or 1,
                path_hex,
                bf_hash_size)
            if self.socketio:
                self.socketio.emit('dm_delivered_info', {
                    'dm_id': dm_id,
                    'attempt': dm.get('delivery_attempt') or 1,
                    'max_attempts': dm.get('delivery_max_attempts') or 1,
                    'path': path_hex,
                    'hash_size': bf_hash_size,
                }, namespace='/chat')
            logger.info(f"Delayed path backfill: updated dm_id={dm_id} with path {path_hex[:16]}")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.debug(f"Delayed path backfill failed for dm_id={dm_id}: {e}")

    async def _dm_retry_task(self, dm_id: int, contact, text: str,
                              timestamp: int, initial_ack: str,
                              suggested_timeout: int):
        """Background retry with same timestamp for dedup on receiver.

        4-scenario matrix based on (has_path × has_configured_paths):
        - Scenario 1: No path, no configured paths → FLOOD only
        - Scenario 2: Has path, no configured paths → DIRECT + optional FLOOD
        - Scenario 3: No path, has configured paths → FLOOD first, then configured path rotation
        - Scenario 4: Has path, has configured paths → DIRECT on current path, configured path rotation, optional FLOOD

        The no_auto_flood per-contact flag prevents automatic DIRECT→FLOOD reset
        in Scenarios 2 and 4.  Ignored in Scenarios 1 and 3.
        Settings loaded from app_settings DB table (key: dm_retry_settings).
        """
        from meshcore.events import EventType

        # ── Load configurable retry settings from DB ──
        _defaults = {
            'direct_max_retries': 3, 'direct_flood_retries': 1,
            'flood_max_retries': 3, 'direct_interval': 30,
            'flood_interval': 60, 'grace_period': 60,
        }
        saved = self.db.get_setting_json('dm_retry_settings', {})
        cfg = {**_defaults, **(saved or {})}

        contact_pubkey = contact.get('public_key', '').lower()
        # 0 hops is a path too (a direct neighbour): the radio sends direct, and
        # only a reset makes it flood. -1: none.
        has_path = contact.get('out_path_len', -1) >= 0

        # Capture original device path for dedup (contact dict may mutate)
        original_out_path = contact.get('out_path', '').lower()
        original_out_path_len = contact.get('out_path_len', -1)
        original_out_path_hash_mode = contact.get('out_path_hash_mode', 0)

        # Load user-configured paths and no_auto_flood flag
        configured_paths = self.db.get_contact_paths(contact_pubkey) if contact_pubkey else []
        no_auto_flood = self.db.get_contact_no_auto_flood(contact_pubkey) if contact_pubkey else False
        has_configured_paths = bool(configured_paths)

        min_wait = float(cfg['direct_interval']) if has_path else float(cfg['flood_interval'])
        wait_s = max(suggested_timeout / 1000 * 1.2, min_wait)

        # Determine scenario for logging
        if has_path and has_configured_paths:
            scenario = "S4_DIRECT_SD_FLOOD"
        elif has_path:
            scenario = "S2_DIRECT_FLOOD"
        elif has_configured_paths:
            scenario = "S3_FLOOD_SD"
        else:
            scenario = "S1_FLOOD"

        # ── Pre-compute path split and max_attempts ──
        def _split_primary_and_others(paths):
            primary = None
            others = []
            for p in paths:
                if p.get('is_primary') and primary is None:
                    primary = p
                else:
                    others.append(p)
            return primary, others

        primary_path = None
        other_paths = []
        rotation_order = []
        if has_configured_paths:
            primary_path, other_paths = _split_primary_and_others(configured_paths)
            rotation_order = ([primary_path] if primary_path else []) + other_paths

        retries_per_path = max(1, cfg['direct_max_retries'])

        if scenario == "S1_FLOOD":
            max_attempts = 1 + cfg['flood_max_retries']
        elif scenario == "S2_DIRECT_FLOOD":
            max_attempts = 1 + cfg['direct_max_retries']
            if not no_auto_flood:
                max_attempts += cfg['direct_flood_retries']
        elif scenario == "S3_FLOOD_SD":
            max_attempts = (1 + cfg['flood_max_retries']
                            + len(rotation_order) * retries_per_path)
        else:  # S4
            deduped = sum(1 for p in rotation_order
                          if self._paths_match(original_out_path, original_out_path_len,
                                               original_out_path_hash_mode, p))
            effective_sd = len(rotation_order) - deduped
            max_attempts = 1 + cfg['direct_max_retries'] + effective_sd * retries_per_path
            if not no_auto_flood:
                max_attempts += cfg['flood_max_retries']

        # Track current path hex and hash_size for delivery info
        path_desc = self._extract_path_hex(original_out_path, original_out_path_len,
                                            original_out_path_hash_mode) if has_path else ''
        path_hash_size = (max(1, original_out_path_hash_mode + 1)
                          if has_path and original_out_path_len > 0
                              and original_out_path_hash_mode >= 0 else 1)

        logger.info(f"DM retry task started: dm_id={dm_id}, scenario={scenario}, "
                     f"configured_paths={len(configured_paths)}, no_auto_flood={no_auto_flood}, "
                     f"max_attempts={max_attempts}, wait={wait_s:.0f}s")

        # ── Local helper: update context, emit status, send ──
        # Delivery info is stored by _on_ack() using _retry_context (avoids cancel race)
        async def _retry(attempt_num, min_wait_s):
            display = attempt_num + 1  # attempt 0 = initial send = display 1
            self._retry_context[dm_id] = {
                'attempt': display, 'max_attempts': max_attempts,
                'path': path_desc, 'hash_size': path_hash_size,
            }
            self._emit_retry_status(dm_id, initial_ack, display, max_attempts)
            return await self._dm_retry_send_and_wait(
                contact, text, timestamp, attempt_num, dm_id,
                suggested_timeout, min_wait_s
            )

        # ── Wait for initial ACK (attempt 1) ──
        # Delivery info stored by _on_ack() via _retry_context (avoids cancel race)
        self._retry_context[dm_id] = {
            'attempt': 1, 'max_attempts': max_attempts,
            'path': path_desc, 'hash_size': path_hash_size,
        }
        self._emit_retry_status(dm_id, initial_ack, 1, max_attempts)
        if initial_ack:
            logger.debug(f"DM retry: waiting {wait_s:.0f}s for initial ACK {initial_ack[:8]}...")
            ack_event = await self.mc.dispatcher.wait_for_event(
                EventType.ACK,
                attribute_filters={"code": initial_ack},
                timeout=wait_s
            )
            if ack_event:
                self._confirm_delivery(dm_id, initial_ack, ack_event)
                return
            logger.debug(f"DM retry: initial ACK not received (timeout)")

        attempt = 0  # Global attempt counter (0 = initial send already done)

        # ════════════════════════════════════════════════════════════
        # Scenario 1: No path, no configured paths → FLOOD only
        # ════════════════════════════════════════════════════════════
        if not has_path and not has_configured_paths:
            for _ in range(cfg['flood_max_retries']):
                attempt += 1
                if await _retry(attempt, float(cfg['flood_interval'])):
                    return

        # ════════════════════════════════════════════════════════════
        # Scenario 2: Has path, no configured paths → DIRECT + optional FLOOD
        # ════════════════════════════════════════════════════════════
        elif has_path and not has_configured_paths:
            # Phase 1: Direct retries on current path
            for _ in range(cfg['direct_max_retries']):
                attempt += 1
                if await _retry(attempt, float(cfg['direct_interval'])):
                    return

            # Phase 2: Optional FLOOD fallback (controlled by no_auto_flood)
            if not no_auto_flood:
                try:
                    await self.mc.commands.reset_path(contact)
                    logger.info("DM retry: direct exhausted, resetting to FLOOD")
                except Exception:
                    pass
                path_desc = ''
                path_hash_size = 1
                for _ in range(cfg['direct_flood_retries']):
                    attempt += 1
                    if await _retry(attempt, float(cfg['flood_interval'])):
                        return

        # ════════════════════════════════════════════════════════════
        # Scenario 3: No path, has configured paths → FLOOD first, then configured path rotation
        # ════════════════════════════════════════════════════════════
        elif not has_path and has_configured_paths:
            # Phase 1: FLOOD retries per NoPath settings (discover new path)
            logger.info("DM retry: FLOOD first to discover new path")
            for _ in range(cfg['flood_max_retries']):
                attempt += 1
                if await _retry(attempt, float(cfg['flood_interval'])):
                    return  # Firmware sets discovered path automatically

            # Phase 2: Configured path rotation (primary first, then others by sort_order)
            logger.info("DM retry: FLOOD exhausted, rotating through configured paths")
            direct_interval = float(cfg['direct_interval'])

            for path_info in rotation_order:
                try:
                    await self._change_path_async(contact, path_info['path_hex'], path_info['hash_size'])
                    label = path_info.get('label', '')
                    path_desc = path_info['path_hex']
                    path_hash_size = path_info['hash_size']
                    logger.info(f"DM retry: switched to path '{label}' ({path_info['path_hex']})")
                except Exception as e:
                    logger.warning(f"DM retry: failed to switch path: {e}")
                    continue

                for _ in range(retries_per_path):
                    attempt += 1
                    if await _retry(attempt, direct_interval):
                        await self._restore_primary_path(contact, contact_pubkey)
                        return

            # Restore primary path regardless of outcome
            await self._restore_primary_path(contact, contact_pubkey)

        # ════════════════════════════════════════════════════════════
        # Scenario 4: Has path + has configured paths → DIRECT on current path, configured path rotation, optional FLOOD
        # ════════════════════════════════════════════════════════════
        else:  # has_path and has_configured_paths
            # Phase 1: Direct retries on current path
            for _ in range(cfg['direct_max_retries']):
                attempt += 1
                if await _retry(attempt, float(cfg['direct_interval'])):
                    return  # Delivered on current path, no change needed

            # Phase 2: Configured path rotation with dedup
            logger.info("DM retry: direct retries exhausted, rotating through configured paths")
            direct_interval = float(cfg['direct_interval'])

            for path_info in rotation_order:
                # Dedup: skip if this configured path matches original device path
                if self._paths_match(original_out_path, original_out_path_len,
                                     original_out_path_hash_mode, path_info):
                    logger.debug(f"DM retry: skipping path '{path_info.get('label', '')}' "
                                 f"({path_info['path_hex']}) — matches current device path")
                    continue

                try:
                    await self._change_path_async(contact, path_info['path_hex'], path_info['hash_size'])
                    label = path_info.get('label', '')
                    path_desc = path_info['path_hex']
                    path_hash_size = path_info['hash_size']
                    logger.info(f"DM retry: switched to path '{label}' ({path_info['path_hex']})")
                except Exception as e:
                    logger.warning(f"DM retry: failed to switch path: {e}")
                    continue

                for _ in range(retries_per_path):
                    attempt += 1
                    if await _retry(attempt, direct_interval):
                        await self._restore_primary_path(contact, contact_pubkey)
                        return

            # Phase 3: Optional FLOOD fallback (controlled by no_auto_flood)
            if not no_auto_flood:
                try:
                    await self.mc.commands.reset_path(contact)
                    logger.info("DM retry: all paths exhausted, falling back to FLOOD")
                except Exception:
                    pass
                path_desc = ''
                path_hash_size = 1
                for _ in range(cfg['flood_max_retries']):
                    attempt += 1
                    if await _retry(attempt, float(cfg['flood_interval'])):
                        await self._restore_primary_path(contact, contact_pubkey)
                        return

            # Restore primary path regardless of outcome
            await self._restore_primary_path(contact, contact_pubkey)

        # ── Common epilogue: mark failed, grace period for late ACKs ──
        self.db.update_dm_delivery_info(dm_id, attempt + 1, max_attempts, '')
        self.db.update_dm_delivery_status(dm_id, 'failed')
        self._emit_retry_failed(dm_id, initial_ack, attempt + 1, max_attempts)
        logger.warning(f"DM retry exhausted ({attempt + 1} total attempts, scenario={scenario}) "
                       f"for dm_id={dm_id}")
        self._retry_tasks.pop(dm_id, None)
        self._retry_context.pop(dm_id, None)
        await asyncio.sleep(cfg['grace_period'])
        stale = [k for k, v in self._pending_acks.items() if v == dm_id]
        if stale:
            for k in stale:
                self._pending_acks.pop(k, None)
            logger.debug(f"Grace period expired, cleaned {len(stale)} pending acks for dm_id={dm_id}")

    def _confirm_delivery(self, dm_id: int, ack_code: str, ack_event):
        """Store ACK and notify frontend."""
        data = getattr(ack_event, 'payload', {})

        # Only store if not already stored by _on_ack handler
        existing = self.db.get_ack_for_dm(ack_code)
        if not existing:
            self.db.insert_ack(
                expected_ack=ack_code,
                snr=data.get('snr'),
                rssi=data.get('rssi'),
                route_type=data.get('route_type', ''),
                dm_id=dm_id,
            )

        # Save delivery info from retry context (attempt count + path)
        ctx = self._retry_context.pop(dm_id, None)
        if ctx:
            self.db.update_dm_delivery_info(
                dm_id, ctx['attempt'], ctx['max_attempts'], ctx['path'],
                ctx.get('hash_size', 1))

        # Mark delivery_status so reloading messages from DB shows delivered
        self.db.update_dm_delivery_status(dm_id, 'delivered')

        logger.info(f"DM delivery confirmed: dm_id={dm_id}, ack={ack_code}")

        if self.socketio:
            # Emit original expected_ack so frontend can match the DOM element
            original_ack = ack_code
            dm = self.db.get_dm_by_id(dm_id)
            if dm and dm.get('expected_ack'):
                original_ack = dm['expected_ack']
            self.socketio.emit('ack', {
                'expected_ack': original_ack,
                'dm_id': dm_id,
                'snr': data.get('snr'),
            }, namespace='/chat')

            # Emit delivery info so frontend shows attempt count + route immediately
            if ctx:
                self.socketio.emit('dm_delivered_info', {
                    'dm_id': dm_id,
                    'attempt': ctx['attempt'],
                    'max_attempts': ctx['max_attempts'],
                    'path': ctx['path'],
                    'hash_size': ctx.get('hash_size', 1),
                }, namespace='/chat')

        # Cleanup pending acks for this DM
        stale = [k for k, v in self._pending_acks.items() if v == dm_id]
        for k in stale:
            self._pending_acks.pop(k, None)
        self._retry_tasks.pop(dm_id, None)

    def get_contacts_from_device(self) -> List[Dict]:
        """Refresh contacts from device and return the list."""
        if not self.is_connected:
            return []

        try:
            self.execute(self.mc.ensure_contacts(follow=True))
            self._sync_contacts_to_db()
            return self.db.get_contacts()
        except Exception as e:
            logger.error(f"Failed to get contacts: {e}")
            return self.db.get_contacts()  # return cached

    def delete_contact(self, pubkey: str) -> Dict:
        """Delete a contact from device and soft-delete in database."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            self.execute(self.mc.commands.remove_contact(pubkey))
            self.db.delete_contact(pubkey)  # soft-delete: sets source='advert'
            # Also remove from in-memory contacts cache
            if self.mc.contacts and pubkey in self.mc.contacts:
                del self.mc.contacts[pubkey]
            return {'success': True, 'message': 'Contact deleted'}
        except Exception as e:
            logger.error(f"Failed to delete contact: {e}")
            return {'success': False, 'error': str(e)}

    def delete_cached_contact(self, pubkey: str) -> Dict:
        """Hard-delete a cache-only contact from the database."""
        try:
            # Don't delete if contact is on device
            if self.mc and self.mc.contacts and pubkey in self.mc.contacts:
                return {'success': False, 'error': 'Contact is on device, use delete_contact instead'}
            deleted = self.db.hard_delete_contact(pubkey)
            if deleted:
                return {'success': True, 'message': 'Cache contact deleted'}
            return {'success': False, 'error': 'Contact not found in cache'}
        except Exception as e:
            logger.error(f"Failed to delete cached contact: {e}")
            return {'success': False, 'error': str(e)}

    def push_to_device(self, pubkey: str) -> Dict:
        """Push a cache-only contact to the device."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        # Already on device?
        if self.mc.contacts and pubkey in self.mc.contacts:
            return {'success': False, 'error': 'Contact is already on device'}

        db_contact = self.db.get_contact(pubkey)
        if not db_contact:
            return {'success': False, 'error': 'Contact not found in cache'}

        name = db_contact.get('name', '')
        contact_type = db_contact.get('type', 1)
        if contact_type == 0:
            contact_type = 1  # NONE → COM

        return self.add_contact_manual(
            name=name,
            public_key=pubkey,
            contact_type=contact_type,
        )

    def move_to_cache(self, pubkey: str) -> Dict:
        """Move a device contact to cache (remove from device, keep in DB)."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        if not self.mc.contacts or pubkey not in self.mc.contacts:
            return {'success': False, 'error': 'Contact not on device'}

        contact = self.mc.contacts[pubkey]
        name = contact.get('adv_name', contact.get('name', ''))

        try:
            self.execute(self.mc.commands.remove_contact(pubkey))
            self.db.delete_contact(pubkey)  # soft-delete: sets source='advert'
            if self.mc.contacts and pubkey in self.mc.contacts:
                del self.mc.contacts[pubkey]
            logger.info(f"Moved to cache: {name} ({pubkey[:12]}...)")
            return {'success': True, 'message': f'{name} moved to cache'}
        except Exception as e:
            logger.error(f"Failed to move contact to cache: {e}")
            return {'success': False, 'error': str(e)}

    def reset_path(self, pubkey: str) -> Dict:
        """Reset path to a contact."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            logger.info(f"Executing reset_path for {pubkey[:12]}...")
            result = self.execute(self.mc.commands.reset_path(pubkey))
            logger.info(f"reset_path result: {result}")
            return {'success': True, 'message': 'Path reset'}
        except Exception as e:
            logger.error(f"Failed to reset path: {e}")
            return {'success': False, 'error': str(e)}

    def get_device_info(self) -> Dict:
        """Get device info. Returns info dict or empty dict."""
        if self._self_info:
            return dict(self._self_info)

        if not self.is_connected:
            return {}

        return self._read_self_info()

    def _read_self_info(self, timeout: float = 30) -> Dict:
        """Ask the device for SELF_INFO and cache it. Returns {} without an answer."""
        try:
            event = self.execute(self.mc.commands.send_appstart(), timeout=timeout)
        except Exception as e:
            logger.error(f"Failed to get device info: {str(e) or type(e).__name__}")
            return {}
        payload = getattr(event, 'payload', None)
        # An ERROR event carries a payload too ({'reason': 'no_event_received'}
        # when the reply was lost). Cached, it blanked the name and position in
        # Settings until the next set_param.
        if not isinstance(payload, dict) or not payload.get('public_key'):
            return {}
        self._self_info = payload
        return dict(payload)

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
            if event:
                data = getattr(event, 'payload', None) or getattr(event, 'data', None)
                if data and isinstance(data, dict):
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
                        'channel_idx': data.get('channel_idx', idx),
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
            self.execute(self.mc.commands.set_channel(idx, name, secret))
            self.db.upsert_channel(idx, name, secret.hex() if secret else None)

            # Read back the actual secret from device (firmware may have
            # generated it for # channels) and update in-memory cache + DB.
            self._refresh_channel_secret(idx)

            return {'success': True, 'message': f'Channel {idx} set'}
        except Exception as e:
            logger.error(f"Failed to set channel: {e}")
            return {'success': False, 'error': str(e)}

    def remove_channel(self, idx: int) -> Dict:
        """Remove a channel from the device."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            # Set channel with empty name removes it
            event = self.execute(self.mc.commands.set_channel(idx, '', None))
            if _event_failed(event):
                reason = _event_error_text(event) if event is not None else 'no reply'
                logger.error(f"Device did not remove channel {idx}: {reason}")
                return {'success': False, 'error': f'Device did not remove the channel: {reason}'}
            self.db.delete_channel(idx)
            self._channel_secrets.pop(idx, None)
            return {'success': True, 'message': f'Channel {idx} removed'}
        except Exception as e:
            logger.error(f"Failed to remove channel: {e}")
            return {'success': False, 'error': str(e)}

    def send_advert(self, flood: bool = False) -> Dict:
        """Send advertisement."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            self.execute(self.mc.commands.send_advert(flood=flood))
            return {'success': True, 'message': 'Advert sent'}
        except Exception as e:
            logger.error(f"Failed to send advert: {e}")
            return {'success': False, 'error': str(e)}

    def check_connection(self) -> bool:
        """Check if device is connected and responsive."""
        if not self.is_connected:
            return False
        try:
            self.execute(self.mc.commands.send_appstart(), timeout=5)
            return True
        except Exception:
            return False

    def set_manual_add_contacts(self, enabled: bool) -> Dict:
        """Enable/disable manual contact approval mode."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            self.execute(self.mc.commands.set_manual_add_contacts(enabled))
            return {'success': True, 'message': f'Manual add contacts: {enabled}'}
        except KeyError as e:
            # Firmware may not support all fields needed by meshcore lib
            logger.warning(f"set_manual_add_contacts unsupported by firmware: {e}")
            return {'success': False, 'error': f'Firmware does not support this setting: {e}'}
        except Exception as e:
            logger.error(f"Failed to set manual_add_contacts: {e}")
            return {'success': False, 'error': str(e)}

    def get_pending_contacts(self) -> List[Dict]:
        """Get contacts pending manual approval."""
        if not self.is_connected:
            return []

        try:
            pending = self.mc.pending_contacts or {}
            return [
                {
                    'public_key': pk,
                    'name': c.get('adv_name', c.get('name', '')),
                    'type': c.get('type', c.get('adv_type', 0)),
                    'adv_lat': c.get('adv_lat'),
                    'adv_lon': c.get('adv_lon'),
                    'last_advert': c.get('last_advert'),
                }
                for pk, c in pending.items()
            ]
        except Exception as e:
            logger.error(f"Failed to get pending contacts: {e}")
            return []

    def approve_contact(self, pubkey: str) -> Dict:
        """Approve a pending contact."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            contact = (self.mc.pending_contacts or {}).get(pubkey)
            # Also check DB cache for contacts not in meshcore's pending list
            if not contact:
                db_contact = self.db.get_contact(pubkey)
                if db_contact and db_contact.get('source') == 'advert':
                    contact = {
                        'public_key': pubkey,
                        'name': db_contact.get('name', ''),
                        'adv_name': db_contact.get('name', ''),
                        'type': db_contact.get('type', 0),
                        'adv_lat': db_contact.get('adv_lat'),
                        'adv_lon': db_contact.get('adv_lon'),
                        'last_advert': db_contact.get('last_advert'),
                    }
            if not contact:
                return {'success': False, 'error': 'Contact not in pending list'}

            # Only a NEW_CONTACT event yields a complete record; the advert
            # and DB shapes above lack the keys add_contact() requires.
            contact = _device_contact_record(contact)
            from meshcore.events import EventType
            event = self.execute(self.mc.commands.add_contact(contact))
            if event is None or getattr(event, 'type', None) == EventType.ERROR:
                return {'success': False,
                        'error': f'Device refused the contact: {_event_error_text(event)}'}

            # Refresh mc.contacts so send_dm can find the new contact
            self.execute(self.mc.ensure_contacts(follow=True))

            # Fallback: if ensure_contacts didn't pick up the new contact,
            # add it manually to mc.contacts (firmware may need time)
            if pubkey not in (self.mc.contacts or {}):
                if self.mc.contacts is None:
                    self.mc.contacts = {}
                self.mc.contacts[pubkey] = contact
                logger.info(f"Manually added {pubkey[:12]}... to mc.contacts")

            last_adv = contact.get('last_advert')
            last_advert_val = (
                str(int(last_adv))
                if last_adv and isinstance(last_adv, (int, float)) and last_adv > 0
                else str(int(time.time()))
            )
            self.db.upsert_contact(
                public_key=pubkey,
                name=contact.get('adv_name', contact.get('name', '')),
                type=contact.get('type', contact.get('adv_type', 0)),
                adv_lat=contact.get('adv_lat'),
                adv_lon=contact.get('adv_lon'),
                last_advert=last_advert_val,
                source='device',
            )
            # Re-link orphaned DMs (from previous ON DELETE SET NULL)
            contact_name = contact.get('adv_name', contact.get('name', ''))
            self.db.relink_orphaned_dms(pubkey, name=contact_name)

            # Remove from pending list after successful approval
            self.mc.pending_contacts.pop(pubkey, None)
            return {'success': True, 'message': 'Contact approved'}
        except Exception as e:
            logger.error(f"Failed to approve contact: {e}")
            return {'success': False, 'error': str(e)}

    def add_contact_manual(self, name: str, public_key: str, contact_type: int = 1) -> Dict:
        """Add a contact manually from name, public_key and type.

        This bypasses the pending/advert mechanism entirely — uses CMD_ADD_UPDATE_CONTACT
        (same as the MeshCore mobile app's QR code / URI sharing).
        """
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        # Validate inputs
        public_key = public_key.strip().lower()
        name = name.strip()
        if not name:
            return {'success': False, 'error': 'Name is required'}
        if len(public_key) != 64:
            return {'success': False, 'error': 'Public key must be 64 hex characters'}
        try:
            bytes.fromhex(public_key)
        except ValueError:
            return {'success': False, 'error': 'Public key must be valid hex'}
        if contact_type not in (1, 2, 3, 4):
            return {'success': False, 'error': 'Type must be 1 (COM), 2 (REP), 3 (ROOM), or 4 (SENS)'}

        try:
            # Re-adding a key the device already holds is a rename. The
            # firmware overwrites the whole stored contact, so start from the
            # device's own record: a rebuilt one would silently drop its flags
            # (favourite, telemetry and remote-CLI permissions) and its path.
            existing = (self.mc.contacts or {}).get(public_key)
            contact = _device_contact_record({
                **(existing or {'public_key': public_key}),
                'adv_name': name,
                'type': contact_type,
            })

            from meshcore.events import EventType
            event = self.execute(self.mc.commands.add_contact(contact))
            if event is None or getattr(event, 'type', None) == EventType.ERROR:
                return {'success': False,
                        'error': f'Device refused the contact: {_event_error_text(event)}'}

            # Refresh mc.contacts from device
            self.execute(self.mc.ensure_contacts(follow=True))

            # Fallback: add to in-memory contacts if firmware needs time
            if public_key not in (self.mc.contacts or {}):
                if self.mc.contacts is None:
                    self.mc.contacts = {}
                self.mc.contacts[public_key] = contact
                logger.info(f"Manually added {public_key[:12]}... to mc.contacts")
            else:
                # ensure_contacts() only refetches after an advert, so the
                # in-memory record would keep the old name until then
                self.mc.contacts[public_key].update(contact)

            self.db.upsert_contact(
                public_key=public_key,
                name=name,
                type=contact_type,
                flags=contact['flags'],
                adv_lat=contact['adv_lat'],
                adv_lon=contact['adv_lon'],
                last_advert=str(contact['last_advert'] or int(time.time())),
                source='device',
            )
            # Re-link orphaned DMs
            self.db.relink_orphaned_dms(public_key, name=name)

            logger.info(f"Manual add contact: {name} ({public_key[:12]}...) type={contact_type}")
            return {'success': True, 'message': f'Contact {name} added to device'}
        except Exception as e:
            logger.error(f"Failed to add contact manually: {e}")
            return {'success': False, 'error': str(e)}

    def reject_contact(self, pubkey: str) -> Dict:
        """Reject a pending contact (remove from pending list without adding)."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            removed = self.mc.pending_contacts.pop(pubkey, None)
            if removed:
                return {'success': True, 'message': 'Contact rejected'}
            # Also check DB cache - remove cache-only contacts on reject
            db_contact = self.db.get_contact(pubkey)
            if db_contact and db_contact.get('source') == 'advert':
                self.db.hard_delete_contact(pubkey)
                return {'success': True, 'message': 'Contact rejected'}
            return {'success': False, 'error': 'Contact not in pending list'}
        except Exception as e:
            logger.error(f"Failed to reject contact: {e}")
            return {'success': False, 'error': str(e)}

    def clear_pending_contacts(self) -> Dict:
        """Clear all pending contacts."""
        try:
            count = len(self.mc.pending_contacts) if self.mc and self.mc.pending_contacts else 0
            if self.mc and self.mc.pending_contacts is not None:
                self.mc.pending_contacts.clear()
            return {'success': True, 'message': f'Cleared {count} pending contacts'}
        except Exception as e:
            logger.error(f"Failed to clear pending contacts: {e}")
            return {'success': False, 'error': str(e)}

    def get_battery(self) -> Optional[Dict]:
        """Get battery status."""
        if not self.is_connected:
            return None

        try:
            event = self.execute(self.mc.commands.get_bat(), timeout=5)
            payload = getattr(event, 'payload', None)
            if not _event_failed(event) and payload:
                self._consecutive_stats_failures = 0
                return payload
        except Exception as e:
            self._consecutive_stats_failures += 1
            logger.error(f"Failed to get battery: {e}")
        return None

    def get_device_stats(self) -> Dict:
        """Get combined device statistics (core + radio + packets)."""
        if not self.is_connected:
            return {}

        stats = {}
        any_success = False
        try:
            event = self.execute(self.mc.commands.get_stats_core(), timeout=5)
            if event and hasattr(event, 'payload'):
                stats['core'] = event.payload
                any_success = True
        except Exception as e:
            logger.debug(f"get_stats_core failed: {e}")

        try:
            event = self.execute(self.mc.commands.get_stats_radio(), timeout=5)
            if event and hasattr(event, 'payload'):
                stats['radio'] = event.payload
                any_success = True
        except Exception as e:
            logger.debug(f"get_stats_radio failed: {e}")

        try:
            event = self.execute(self.mc.commands.get_stats_packets(), timeout=5)
            if event and hasattr(event, 'payload'):
                stats['packets'] = event.payload
                any_success = True
        except Exception as e:
            logger.debug(f"get_stats_packets failed: {e}")

        if any_success:
            self._consecutive_stats_failures = 0
        else:
            self._consecutive_stats_failures += 1

        return stats

    def request_telemetry(self, contact_name: str) -> Optional[Dict]:
        """Request telemetry data from a remote sensor node."""
        if not self.is_connected:
            return None

        contact = self.mc.get_contact_by_name(contact_name)
        if not contact:
            return {'error': f"Contact '{contact_name}' not found"}

        try:
            event = self.execute(
                self.mc.commands.req_telemetry_sync(contact),
                timeout=30
            )
            if event and hasattr(event, 'payload'):
                return event.payload
            return {'error': 'No telemetry response (timeout)'}
        except Exception as e:
            logger.error(f"Telemetry request failed: {e}")
            return {'error': str(e)}

    def request_neighbors(self, contact_name: str) -> Optional[Dict]:
        """Request neighbor list from a remote node."""
        if not self.is_connected:
            return None

        contact = self.mc.get_contact_by_name(contact_name)
        if not contact:
            return {'error': f"Contact '{contact_name}' not found"}

        try:
            event = self.execute(
                self.mc.commands.req_neighbours_sync(contact),
                timeout=30
            )
            if event and hasattr(event, 'payload'):
                return event.payload
            return {'error': 'No neighbors response (timeout)'}
        except Exception as e:
            logger.error(f"Neighbors request failed: {e}")
            return {'error': str(e)}

    def send_trace(self, path: str) -> Dict:
        """Send a trace packet and wait for trace data response."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            async def _trace():
                from meshcore.events import EventType
                res = await self.mc.commands.send_trace(path=path)
                if res is None or res.type == EventType.ERROR:
                    return None
                tag = int.from_bytes(res.payload['expected_ack'], byteorder="little")
                timeout = res.payload["suggested_timeout"] / 1000 * 1.2
                ev = await self.mc.wait_for_event(
                    EventType.TRACE_DATA,
                    attribute_filters={"tag": tag},
                    timeout=timeout
                )
                if ev is None or ev.type == EventType.ERROR:
                    return None
                return ev.payload

            result = self.execute(_trace(), timeout=120)
            if result is not None:
                return {'success': True, 'data': result}
            return {'success': False, 'error': f'Timeout waiting trace for path {path}'}
        except Exception as e:
            logger.error(f"Trace failed: {e}")
            return {'success': False, 'error': str(e)}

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

    REPEATER_BUSY_ERROR = 'Another repeater operation is in progress'

    def _locked_repeater_execute(self, coro, timeout: int, error_label: str) -> Dict:
        """Run one remote repeater request under the repeater lock.

        The companion firmware tracks a single pending remote request
        (each new send clears the previous one), so all repeater
        operations must be serialized app-side.
        """
        if not self._repeater_lock.acquire(timeout=180):
            coro.close()
            return {'success': False, 'error': self.REPEATER_BUSY_ERROR, 'busy': True}
        try:
            result = self.execute(coro, timeout=timeout)
            if result is not None:
                return {'success': True, 'data': result}
            return {'success': False, 'error': f'No {error_label} response (timeout)'}
        finally:
            self._repeater_lock.release()

    def repeater_login(self, name_or_key: str, password: str) -> Dict:
        """Log into a repeater and capture the granted role.

        A wrong password is indistinguishable from an unreachable
        repeater: the firmware simply never replies, so both surface
        as a timeout.
        """
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        coro = self._repeater_login_async(contact, password)
        if not self._repeater_lock.acquire(timeout=180):
            coro.close()
            return {'success': False, 'error': self.REPEATER_BUSY_ERROR, 'busy': True}
        try:
            result = self.execute(coro, timeout=75)
            if result.get('success'):
                pubkey = (contact.get('public_key') or '').lower()
                self._repeater_sessions[pubkey] = {
                    'is_admin': result.get('is_admin', False),
                    'permissions': result.get('permissions'),
                    'logged_in_at': time.time(),
                }
            return result
        except Exception as e:
            logger.error(f"Repeater login failed: {e}")
            return {'success': False, 'error': str(e)}
        finally:
            self._repeater_lock.release()

    async def _repeater_login_async(self, contact: Dict, password: str) -> Dict:
        """Send login and wait for a LOGIN_SUCCESS from this repeater."""
        from meshcore.events import EventType
        res = await self.mc.commands.send_login(contact, password)
        if res is None or getattr(res, 'type', None) == EventType.ERROR:
            detail = getattr(res, 'payload', None) if res is not None else 'no response from device'
            return {'success': False, 'error': f'Failed to send login: {detail}'}
        timeout = 30.0
        payload = getattr(res, 'payload', None) or {}
        if isinstance(payload, dict) and 'suggested_timeout' in payload:
            timeout = payload['suggested_timeout'] / 800
        timeout = min(max(timeout, contact.get('timeout', 0) or 0, 15.0), 60.0)
        prefix = (contact.get('public_key') or '')[:12]
        event = await self.mc.wait_for_event(
            EventType.LOGIN_SUCCESS,
            attribute_filters={'pubkey_prefix': prefix},
            timeout=timeout,
        )
        if event is None:
            return {
                'success': False,
                'error': 'No response — repeater unreachable or wrong password',
                'timeout': True,
            }
        ev_payload = getattr(event, 'payload', None) or {}
        return {
            'success': True,
            'is_admin': bool(ev_payload.get('is_admin')),
            'permissions': ev_payload.get('permissions'),
            'name': contact.get('adv_name', ''),
        }

    def get_repeater_session(self, public_key: str) -> Optional[Dict]:
        """Return the in-memory login session for a repeater, if any."""
        return self._repeater_sessions.get((public_key or '').lower())

    def repeater_logout(self, name_or_key: str) -> Dict:
        """Log out of a repeater."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        coro = self.mc.commands.send_logout(contact)
        if not self._repeater_lock.acquire(timeout=180):
            coro.close()
            return {'success': False, 'error': self.REPEATER_BUSY_ERROR, 'busy': True}
        try:
            self.execute(coro, timeout=15)
            self._repeater_sessions.pop((contact.get('public_key') or '').lower(), None)
            return {'success': True, 'message': f'Logged out of {contact.get("adv_name", name_or_key)}'}
        except Exception as e:
            logger.error(f"Repeater logout failed: {e}")
            return {'success': False, 'error': str(e)}
        finally:
            self._repeater_lock.release()

    def repeater_cmd(self, name_or_key: str, cmd: str) -> Dict:
        """Send a command to a repeater (fire-and-forget; reply arrives as a DM)."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        coro = self.mc.commands.send_cmd(contact, cmd)
        if not self._repeater_lock.acquire(timeout=180):
            coro.close()
            return {'success': False, 'error': self.REPEATER_BUSY_ERROR, 'busy': True}
        try:
            self.execute(coro, timeout=15)
            msg = f'Command sent to {contact.get("adv_name", name_or_key)}: {cmd}'
            return {'success': True, 'message': msg}
        except Exception as e:
            logger.error(f"Repeater cmd failed: {e}")
            return {'success': False, 'error': str(e)}
        finally:
            self._repeater_lock.release()

    def repeater_cmd_wait(self, name_or_key: str, cmd: str, timeout: float = 45.0) -> Dict:
        """Send a CLI command to a repeater and wait for its text reply.

        The reply arrives asynchronously as a CONTACT_MSG_RECV with
        txt_type=1 and carries no protocol-level correlation, so we rely
        on serialization (repeater lock = single command in flight) plus
        a sender-prefix match in _on_dm_received.
        """
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        coro = self.mc.commands.send_cmd(contact, cmd)
        if not self._repeater_lock.acquire(timeout=180):
            coro.close()
            return {'success': False, 'error': self.REPEATER_BUSY_ERROR, 'busy': True}
        try:
            prefix = (contact.get('public_key') or '')[:12].lower()
            waiter = {'prefix': prefix, 'event': threading.Event(), 'reply': None}
            self._cli_waiter = waiter
            started = time.time()

            res = self.execute(coro, timeout=15)
            wait_s = 30.0
            payload = getattr(res, 'payload', None) or {}
            if isinstance(payload, dict) and 'suggested_timeout' in payload:
                wait_s = payload['suggested_timeout'] / 800
            wait_s = min(max(wait_s, 10.0), float(timeout))

            if waiter['event'].wait(timeout=wait_s):
                elapsed_ms = int((time.time() - started) * 1000)
                return {'success': True, 'reply': waiter['reply'] or '', 'elapsed_ms': elapsed_ms}
            return {'success': False,
                    'error': f'No reply from repeater within {wait_s:.0f}s',
                    'timeout': True}
        except Exception as e:
            logger.error(f"repeater_cmd_wait failed: {e}")
            return {'success': False, 'error': str(e)}
        finally:
            self._cli_waiter = None
            self._repeater_lock.release()

    def repeater_req_status(self, name_or_key: str) -> Dict:
        """Request status from a repeater."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            contact_timeout = contact.get('timeout', 0) or 0
            return self._locked_repeater_execute(
                self.mc.commands.req_status_sync(contact, contact_timeout, min_timeout=15),
                timeout=120,
                error_label='status',
            )
        except Exception as e:
            logger.error(f"req_status failed: {e}")
            return {'success': False, 'error': str(e)}

    def repeater_req_regions(self, name_or_key: str) -> Dict:
        """Request regions from a repeater."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            contact_timeout = contact.get('timeout', 0) or 0
            return self._locked_repeater_execute(
                self.mc.commands.req_regions_sync(contact, contact_timeout),
                timeout=120,
                error_label='regions',
            )
        except Exception as e:
            logger.error(f"req_regions failed: {e}")
            return {'success': False, 'error': str(e)}

    def repeater_req_owner(self, name_or_key: str) -> Dict:
        """Request owner info from a repeater."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            contact_timeout = contact.get('timeout', 0) or 0
            return self._locked_repeater_execute(
                self.mc.commands.req_owner_sync(contact, contact_timeout),
                timeout=120,
                error_label='owner',
            )
        except Exception as e:
            logger.error(f"req_owner failed: {e}")
            return {'success': False, 'error': str(e)}

    def repeater_req_acl(self, name_or_key: str) -> Dict:
        """Request access control list from a repeater."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            contact_timeout = contact.get('timeout', 0) or 0
            return self._locked_repeater_execute(
                self.mc.commands.req_acl_sync(contact, contact_timeout, min_timeout=15),
                timeout=120,
                error_label='ACL',
            )
        except Exception as e:
            logger.error(f"req_acl failed: {e}")
            return {'success': False, 'error': str(e)}

    def repeater_req_clock(self, name_or_key: str) -> Dict:
        """Request clock/basic info from a repeater."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            contact_timeout = contact.get('timeout', 0) or 0
            return self._locked_repeater_execute(
                self.mc.commands.req_basic_sync(contact, contact_timeout),
                timeout=120,
                error_label='clock',
            )
        except Exception as e:
            logger.error(f"req_clock failed: {e}")
            return {'success': False, 'error': str(e)}

    def repeater_req_mma(self, name_or_key: str, from_secs: int, to_secs: int) -> Dict:
        """Request min/max/avg sensor data from a repeater."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            contact_timeout = contact.get('timeout', 0) or 0
            return self._locked_repeater_execute(
                self.mc.commands.req_mma_sync(contact, from_secs, to_secs, contact_timeout, min_timeout=15),
                timeout=120,
                error_label='MMA',
            )
        except Exception as e:
            logger.error(f"req_mma failed: {e}")
            return {'success': False, 'error': str(e)}

    def repeater_req_telemetry(self, name_or_key: str) -> Dict:
        """Request telemetry (Cayenne LPP) from a repeater."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            contact_timeout = contact.get('timeout', 0) or 0
            return self._locked_repeater_execute(
                self.mc.commands.req_telemetry_sync(contact, contact_timeout, min_timeout=15),
                timeout=120,
                error_label='telemetry',
            )
        except Exception as e:
            logger.error(f"req_telemetry failed: {e}")
            return {'success': False, 'error': str(e)}

    def repeater_req_neighbours(self, name_or_key: str) -> Dict:
        """Request neighbours from a repeater."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            contact_timeout = contact.get('timeout', 0) or 0
            return self._locked_repeater_execute(
                self.mc.commands.fetch_all_neighbours(contact, timeout=contact_timeout, min_timeout=15),
                timeout=120,
                error_label='neighbours',
            )
        except Exception as e:
            logger.error(f"req_neighbours failed: {e}")
            return {'success': False, 'error': str(e)}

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

    def contact_info(self, name_or_key: str) -> Dict:
        """Get full info for a contact."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        return {'success': True, 'data': dict(contact)}

    def contact_path(self, name_or_key: str) -> Dict:
        """Get path info for a contact."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        return {'success': True, 'data': {
            'out_path': contact.get('out_path', ''),
            'out_path_len': contact.get('out_path_len', -1),
            'out_path_hash_mode': contact.get('out_path_hash_mode', 0),
        }}

    def discover_path(self, name_or_key: str) -> Dict:
        """Discover a new path to a contact."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            from meshcore.events import EventType
            res = self.execute(
                self.mc.commands.send_path_discovery(contact),
                timeout=10
            )
            timeout = 30
            if res and hasattr(res, 'payload') and 'suggested_timeout' in res.payload:
                timeout = res.payload['suggested_timeout'] / 600
            timeout = max(timeout, contact.get('timeout', 0) or 30)
            event = self.execute(
                self.mc.wait_for_event(EventType.PATH_RESPONSE, timeout=timeout),
                timeout=timeout + 5
            )
            if event and hasattr(event, 'payload'):
                return {'success': True, 'data': event.payload}
            return {'success': False, 'error': 'No path response (timeout)'}
        except Exception as e:
            logger.error(f"discover_path failed: {e}")
            return {'success': False, 'error': str(e)}

    def change_path(self, name_or_key: str, path: str, hash_size: int = 1) -> Dict:
        """Change the path to a contact. hash_size: 1/2/3 bytes per hop."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            self.execute(self._change_path_async(contact, path, hash_size=hash_size), timeout=10)
            return {'success': True, 'message': f'Path changed for {contact.get("adv_name", name_or_key)}'}
        except Exception as e:
            logger.error(f"change_path failed: {e}")
            return {'success': False, 'error': str(e)}

    def advert_path(self, name_or_key: str) -> Dict:
        """Get advertisement path for a contact."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            event = self.execute(self.mc.commands.get_advert_path(contact), timeout=10)
            if event and hasattr(event, 'payload'):
                return {'success': True, 'data': event.payload}
            return {'success': False, 'error': 'No advert path response'}
        except Exception as e:
            logger.error(f"advert_path failed: {e}")
            return {'success': False, 'error': str(e)}

    def share_contact(self, name_or_key: str) -> Dict:
        """Share a contact with others on the mesh."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            self.execute(self.mc.commands.share_contact(contact), timeout=10)
            return {'success': True, 'message': f'Contact shared: {contact.get("adv_name", name_or_key)}'}
        except Exception as e:
            logger.error(f"share_contact failed: {e}")
            return {'success': False, 'error': str(e)}

    def export_contact(self, name_or_key: str) -> Dict:
        """Export a contact as URI."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            event = self.execute(self.mc.commands.export_contact(contact), timeout=10)
            if event and hasattr(event, 'payload'):
                uri = event.payload.get('uri', '')
                if isinstance(uri, bytes):
                    uri = 'meshcore://' + uri.hex()
                return {'success': True, 'data': {'uri': uri}}
            return {'success': False, 'error': 'No export response'}
        except Exception as e:
            logger.error(f"export_contact failed: {e}")
            return {'success': False, 'error': str(e)}

    def import_contact_uri(self, uri: str) -> Dict:
        """Import a contact from meshcore:// URI.

        Supports two formats:
        - Mobile app URI: meshcore://contact/add?name=...&public_key=...&type=...
        - Hex blob URI:   meshcore://<hex_data> (signed advert blob)
        """
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        # Try mobile app URI format first
        parsed = parse_meshcore_uri(uri)
        if parsed:
            return self.add_contact_manual(parsed['name'], parsed['public_key'], parsed['type'])

        # Fallback: hex blob (signed advert) format
        try:
            if uri.startswith('meshcore://'):
                hex_data = uri[11:]
            else:
                hex_data = uri
            contact_bytes = bytes.fromhex(hex_data)
            self.execute(self.mc.commands.import_contact(contact_bytes), timeout=10)
            # Refresh contacts
            self.execute(self.mc.commands.get_contacts(), timeout=10)
            return {'success': True, 'message': 'Contact imported'}
        except ValueError:
            return {'success': False, 'error': 'Invalid URI format (expected mobile app URI or hex data)'}
        except Exception as e:
            logger.error(f"import_contact failed: {e}")
            return {'success': False, 'error': str(e)}

    def change_contact_flags(self, name_or_key: str, flags: int) -> Dict:
        """Replace a contact's whole flags byte (bits: CONTACT_FLAG_BITS)."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        if not 0 <= flags <= 0xFF:
            return {'success': False, 'error': 'Flags must be 0-255'}
        contact, error = self.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        name = contact.get('adv_name', name_or_key)
        old_flags = int(contact.get('flags') or 0)
        try:
            from meshcore.events import EventType
            event = self.execute(self.mc.commands.change_contact_flags(contact, flags), timeout=10)
            if event is None or getattr(event, 'type', None) == EventType.ERROR:
                # the library writes the new value into the record before sending
                contact['flags'] = old_flags
                return {'success': False, 'error': _event_error_text(event)}
        except Exception as e:
            contact['flags'] = old_flags
            logger.error(f"change_flags failed: {e}")
            return {'success': False, 'error': str(e)}

        if flags & CONTACT_FLAG_REMOTE_CLI and not old_flags & CONTACT_FLAG_REMOTE_CLI:
            logger.warning(f"Remote CLI permission GRANTED to {name} "
                           f"({contact.get('public_key', '')[:12]}...)")
        elif old_flags & CONTACT_FLAG_REMOTE_CLI and not flags & CONTACT_FLAG_REMOTE_CLI:
            logger.info(f"Remote CLI permission revoked from {name}")
        try:
            from app.routes.api import invalidate_contacts_cache
            invalidate_contacts_cache()
        except ImportError:
            pass
        return {'success': True, 'message': f'Flags changed for {name}',
                'old_flags': old_flags, 'flags': flags}

    # ── Device Management ────────────────────────────────────────

    def query_device(self) -> Dict:
        """Query device for firmware version and hardware info."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        try:
            event = self.execute(self.mc.commands.send_device_query(), timeout=5)
            if event and hasattr(event, 'payload'):
                return {'success': True, 'data': event.payload}
            return {'success': False, 'error': 'No device query response'}
        except Exception as e:
            logger.error(f"query_device failed: {e}")
            return {'success': False, 'error': str(e)}

    def get_clock(self) -> Dict:
        """Get device clock time."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        try:
            event = self.execute(self.mc.commands.get_time(), timeout=5)
            if event and hasattr(event, 'payload'):
                return {'success': True, 'data': event.payload}
            return {'success': False, 'error': 'No time response'}
        except Exception as e:
            logger.error(f"get_clock failed: {e}")
            return {'success': False, 'error': str(e)}

    def set_clock(self, epoch: int) -> Dict:
        """Set device clock to given epoch timestamp."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        try:
            self.execute(self.mc.commands.set_time(epoch), timeout=5)
            return {'success': True, 'message': f'Clock set to {epoch}'}
        except Exception as e:
            logger.error(f"set_clock failed: {e}")
            return {'success': False, 'error': str(e)}

    def reboot_device(self) -> Dict:
        """Reboot the device."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        try:
            self.execute(self.mc.commands.reboot(), timeout=5)
            return {'success': True, 'message': 'Device rebooting...'}
        except Exception as e:
            logger.error(f"reboot failed: {e}")
            return {'success': False, 'error': str(e)}

    # CLI settings mc-webui also caches go through set_param so the cache
    # follows; a bare CLI `set name` would bring back the stale-sender-name
    # bug fixed in 2.18.1.
    _DEVICE_CLI_SET_VIA_PARAM = {'name': 'name', 'path.hash.mode': 'path_hash_mode'}

    def run_device_cli(self, command: str) -> Dict:
        """Run a CLI command on the connected companion (CMD_RUN_CLI_COMMAND).

        Firmware 1.18 serves its own CLI over the app link, which reaches
        settings that had no protocol command before (cad, int.thresh,
        txdelay, af, tz.offset, Wi-Fi on Wi-Fi builds).
        """
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        if (self._fw_ver_code or 0) < _MIN_FW_VER_DEVICE_CLI:
            return {'success': False,
                    'error': 'Needs companion firmware 1.18 or newer '
                             f'(device reports fw_ver_code={self._fw_ver_code})'}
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
            return self.reboot_device()  # the CLI reboot never replies
        if verb == 'set' and len(parts) == 3 and parts[1].lower() in self._DEVICE_CLI_SET_VIA_PARAM:
            return self.set_param(self._DEVICE_CLI_SET_VIA_PARAM[parts[1].lower()], parts[2])

        from meshcore.events import EventType
        try:
            event = self.execute(self.mc.commands.run_cli_command(command), timeout=20)
        except Exception as e:
            logger.error(f"device CLI '{redact_command(command)}' failed: {e}")
            return {'success': False, 'error': str(e)}
        if event is None or getattr(event, 'type', None) == EventType.ERROR:
            return {'success': False, 'error': _event_error_text(event)}
        if verb == 'set':
            self._self_info = None  # cached device settings may have changed
        return {'success': True, 'reply': (event.payload or {}).get('text', '')}

    def set_flood_scope(self, scope: str) -> Dict:
        """Set flood message scope."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        try:
            self.execute(self.mc.commands.set_flood_scope(scope), timeout=5)
            return {'success': True, 'message': f'Scope set to: {scope}'}
        except Exception as e:
            logger.error(f"set_flood_scope failed: {e}")
            return {'success': False, 'error': str(e)}

    def set_flood_scope_key(self, key_hex: Optional[str]) -> Dict:
        """Set the volatile per-send flood scope by raw 16-byte key (CMD_SET_FLOOD_SCOPE_KEY = 54).

        Passing None or empty hex clears the scope (firmware falls back to its default).
        Used on the channel-send hot path in PR #4.

        Returns ``{'timed_out': True}`` when ``execute()`` raises
        ``FuturesTimeoutError`` so callers can recover via force_reconnect()
        instead of just surfacing an empty error string to the UI.
        """
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        try:
            if not key_hex:
                key_bytes = b'\x00' * 16
            else:
                key_bytes = bytes.fromhex(key_hex)
                if len(key_bytes) != 16:
                    return {'success': False, 'error': 'Scope key must be 16 bytes (32 hex chars)'}
            event = self.execute(self.mc.commands.set_flood_scope(key_bytes), timeout=5)
            if _event_failed(event):
                if _reply_was_lost(event):
                    # Same condition as the FuturesTimeoutError below, reported
                    # by meshcore as an event instead of an exception.
                    logger.error("set_flood_scope_key got no reply — device connection likely degraded")
                    return {'success': False, 'error': 'Device not responding (timeout)',
                            'timed_out': True}
                if not key_hex:
                    # Firmware without scope support refuses the command. There
                    # is then no scope to clear, which is all that was asked.
                    logger.debug(f"set_flood_scope_key: clear refused ({_event_error_text(event)}), "
                                 "treating as no scope set")
                    return {'success': True}
                logger.error(f"set_flood_scope_key refused: {_event_error_text(event)}")
                return {'success': False,
                        'error': f'Device refused the region scope: {_event_error_text(event)}'}
            return {'success': True}
        except FuturesTimeoutError:
            logger.error("set_flood_scope_key timed out — device connection likely degraded")
            return {'success': False, 'error': 'Device not responding (timeout)', 'timed_out': True}
        except Exception as e:
            logger.error(f"set_flood_scope_key failed: {e}")
            return {'success': False, 'error': str(e)}

    def set_default_flood_scope(self, name: str, key_hex: str) -> Dict:
        """Set the firmware's persistent default flood scope (CMD_SET_DEFAULT_FLOOD_SCOPE = 63).

        Passing empty name+key (or name='' / key_hex='') clears the firmware default.
        Frame format: [0x3F][name: 31 bytes NUL-padded][key: 16 bytes] = 48 bytes.
        Hand-rolled because the installed meshcore-py (<=2.2.15) has no wrapper.
        """
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        try:
            from meshcore.events import EventType
            CMD_SET_DEFAULT_FLOOD_SCOPE = 63

            if not name or not key_hex:
                # Send just the opcode — firmware clears both name and key.
                payload = bytes([CMD_SET_DEFAULT_FLOOD_SCOPE])
            else:
                name_bytes = name.encode('utf-8')
                if len(name_bytes) >= 31:
                    return {'success': False, 'error': 'Name too long (max 30 bytes)'}
                key_bytes = bytes.fromhex(key_hex)
                if len(key_bytes) != 16:
                    return {'success': False, 'error': 'Scope key must be 16 bytes (32 hex chars)'}
                payload = bytes([CMD_SET_DEFAULT_FLOOD_SCOPE]) + name_bytes.ljust(31, b'\x00') + key_bytes

            event = self.execute(
                self.mc.commands.send(payload, [EventType.OK, EventType.ERROR]),
                timeout=5,
            )
            if event and getattr(event, 'type', None) == EventType.ERROR:
                reason = (getattr(event, 'payload', {}) or {}).get('reason', '')
                # CMD_SET_DEFAULT_FLOOD_SCOPE (63) was introduced in firmware v1.15.0.
                # Older firmware replies with a generic ERR frame (no specific reason)
                # or times out — both funnel into this branch.
                if not reason or reason in ('timeout', 'no_event_received'):
                    friendly = "Device did not accept the default scope — this requires firmware v1.15 or newer."
                else:
                    friendly = f"Device rejected the default scope (reason: {reason})."
                return {'success': False, 'error': friendly}
            return {'success': True, 'message': f'Default scope set to: {name or "(cleared)"}'}
        except Exception as e:
            logger.error(f"set_default_flood_scope failed: {e}")
            return {'success': False, 'error': str(e)}

    # NOTE: CMD_GET_DEFAULT_FLOOD_SCOPE (64) / RESP_CODE_DEFAULT_FLOOD_SCOPE (28)
    # is intentionally NOT implemented here. The installed meshcore-py reader has
    # no handler for opcode 28 (reader.py:919-921 silently drops unknown opcodes
    # with a debug log), so we can't reliably wait for its response. Until the
    # upstream library adds support, mc-webui treats its own `regions.is_default`
    # row as the source of truth and pushes it one-way to the firmware via CMD 63.

    def get_self_telemetry(self) -> Dict:
        """Get own telemetry data."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        try:
            event = self.execute(self.mc.commands.get_self_telemetry(), timeout=5)
            if event and hasattr(event, 'payload'):
                return {'success': True, 'data': event.payload}
            return {'success': False, 'error': 'No telemetry response'}
        except Exception as e:
            logger.error(f"get_self_telemetry failed: {e}")
            return {'success': False, 'error': str(e)}

    def get_param(self, param: str) -> Dict:
        """Get a device parameter."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        try:
            info = self.get_device_info()
            if param == 'name':
                return {'success': True, 'data': {'name': info.get('name', info.get('adv_name', '?'))}}
            elif param == 'tx':
                return {'success': True, 'data': {'tx': info.get('tx_power', '?')}}
            elif param in ('coords', 'lat', 'lon'):
                return {'success': True, 'data': {'lat': info.get('adv_lat', 0), 'lon': info.get('adv_lon', 0)}}
            elif param == 'bat':
                bat = self.get_battery()
                return {'success': True, 'data': bat or {}}
            elif param == 'radio':
                return {'success': True, 'data': {
                    'freq': info.get('radio_freq', '?'),
                    'bw': info.get('radio_bw', '?'),
                    'sf': info.get('radio_sf', '?'),
                    'cr': info.get('radio_cr', '?'),
                }}
            elif param == 'stats':
                stats = self.get_device_stats()
                return {'success': True, 'data': stats}
            elif param == 'custom':
                event = self.execute(self.mc.commands.get_custom_vars(), timeout=5)
                if event and hasattr(event, 'payload'):
                    return {'success': True, 'data': event.payload}
                return {'success': False, 'error': 'No custom vars response'}
            elif param == 'advert_loc_policy':
                return {'success': True, 'data': {'advert_loc_policy': info.get('adv_loc_policy', '?')}}
            elif param == 'path_hash_mode':
                # get_path_hash_mode() returns int, not Event
                value = self.execute(self.mc.commands.get_path_hash_mode(), timeout=5)
                return {'success': True, 'data': {'path_hash_mode': value}}
            elif param == 'help':
                return {'success': True, 'help': 'get'}
            else:
                return {'success': False, 'error': f"Unknown param: {param}. Type 'get help' for list."}
        except Exception as e:
            logger.error(f"get_param failed: {e}")
            return {'success': False, 'error': str(e)}

    def _rename_device(self, value: str) -> Dict:
        """Rename the device and adopt the name it reports back.

        Our copy has to match the device's name byte for byte (see
        _set_device_name), so it is read back rather than assumed. That goes
        for a refused or unanswered command too: a lost reply says nothing
        about whether the device took the name.
        """
        from meshcore.events import EventType

        # The firmware keeps 31 bytes of a name and cuts wherever that lands,
        # inside a character too, which the lib then drops on read-back. Cut
        # on a character boundary first, so the device holds what we sent.
        name = value.strip().encode('utf-8')[:31].decode('utf-8', 'ignore')
        if not name:
            return {'success': False, 'error': 'Name cannot be empty'}

        error = None
        # A message in flight finishes under the name it went out with:
        # send_channel_message reads the name under the same lock
        with self._send_lock:
            try:
                event = self.execute(self.mc.commands.set_name(name), timeout=5)
                if event is None or getattr(event, 'type', None) == EventType.ERROR:
                    error = _event_error_text(event)
            except FuturesTimeoutError:
                error = 'no response from device'
            info = self._read_self_info(timeout=5)

        # Without a read-back, a name the device accepted is the one it holds
        adopted = info.get('name') or (name if error is None else None)
        if adopted:
            self._set_device_name(adopted)
            if info.get('public_key'):
                try:
                    self.db.set_device_info(public_key=info['public_key'], name=adopted,
                                            self_info=json.dumps(info, default=str))
                    if self.observer:
                        self.observer.set_identity(adopted, info['public_key'])
                except Exception as e:
                    logger.warning(f"Could not record the new device name: {e}")

        if error:
            logger.warning(f"set name {name!r} failed: {error}")
            return {'success': False, 'error': f'Name not set: {error}'}
        return {'success': True, 'message': f'Name set to: {adopted}', 'name': adopted}

    def set_param(self, param: str, value: str) -> Dict:
        """Set a device parameter."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        # Invalidate cached self_info so next get_param reads fresh data
        self._self_info = None
        try:
            if param == 'name':
                return self._rename_device(value)
            elif param == 'tx':
                self.execute(self.mc.commands.set_tx_power(value), timeout=5)
                return {'success': True, 'message': f'TX power set to: {value}'}
            elif param == 'coords':
                parts = value.split(',')
                if len(parts) != 2:
                    return {'success': False, 'error': 'Format: set coords <lat>,<lon>'}
                lat, lon = float(parts[0].strip()), float(parts[1].strip())
                self.execute(self.mc.commands.set_coords(lat, lon), timeout=5)
                return {'success': True, 'message': f'Coords set to: {lat}, {lon}'}
            elif param == 'lat':
                # The firmware takes both coordinates at once, so the other
                # one is read back first. Without it there is nothing safe to
                # send: 0 would move the node, not keep it where it is.
                info = self.get_device_info()
                if info.get('adv_lon') is None:
                    return {'success': False,
                            'error': 'Could not read the current longitude from the device'}
                lon = info['adv_lon']
                self.execute(self.mc.commands.set_coords(float(value), lon), timeout=5)
                return {'success': True, 'message': f'Lat set to: {value}'}
            elif param == 'lon':
                info = self.get_device_info()
                if info.get('adv_lat') is None:
                    return {'success': False,
                            'error': 'Could not read the current latitude from the device'}
                lat = info['adv_lat']
                self.execute(self.mc.commands.set_coords(lat, float(value)), timeout=5)
                return {'success': True, 'message': f'Lon set to: {value}'}
            elif param == 'radio':
                parts = value.split(',')
                if len(parts) != 4:
                    return {'success': False, 'error': 'Format: set radio <freq>,<bw>,<sf>,<cr>'}
                freq, bw = float(parts[0].strip()), float(parts[1].strip())
                sf, cr = int(parts[2].strip()), int(parts[3].strip())
                self.execute(self.mc.commands.set_radio(freq, bw, sf, cr), timeout=5)
                return {'success': True, 'message': f'Radio set to: freq={freq}, bw={bw}, sf={sf}, cr={cr}'}
            elif param == 'pin':
                self.execute(self.mc.commands.set_devicepin(value), timeout=5)
                return {'success': True, 'message': 'PIN set'}
            elif param == 'telemetry_mode_base':
                self.execute(self.mc.commands.set_telemetry_mode_base(int(value)), timeout=5)
                return {'success': True, 'message': f'Telemetry mode base set to: {value}'}
            elif param == 'telemetry_mode_loc':
                self.execute(self.mc.commands.set_telemetry_mode_loc(int(value)), timeout=5)
                return {'success': True, 'message': f'Telemetry mode loc set to: {value}'}
            elif param == 'telemetry_mode_env':
                self.execute(self.mc.commands.set_telemetry_mode_env(int(value)), timeout=5)
                return {'success': True, 'message': f'Telemetry mode env set to: {value}'}
            elif param == 'advert_loc_policy':
                self.execute(self.mc.commands.set_advert_loc_policy(int(value)), timeout=5)
                return {'success': True, 'message': f'Advert loc policy set to: {value}'}
            elif param == 'manual_add_contacts':
                enabled = value.lower() in ('true', '1', 'yes', 'on')
                self.execute(self.mc.commands.set_manual_add_contacts(enabled), timeout=5)
                return {'success': True, 'message': f'Manual add contacts: {enabled}'}
            elif param == 'multi_acks':
                enabled = value.lower() in ('true', '1', 'yes', 'on')
                self.execute(self.mc.commands.set_multi_acks(enabled), timeout=5)
                return {'success': True, 'message': f'Multi acks: {enabled}'}
            elif param == 'path_hash_mode':
                # Lib's internal default_timeout is 15s; give the outer wrapper
                # enough headroom so we don't surface a bare TimeoutError when
                # the device just needs a moment to acknowledge.
                phm = int(value)
                self.execute(self.mc.commands.set_path_hash_mode(phm), timeout=20)
                # Keep cache in sync so subsequent raw_packet snapshots use
                # the new hash size without needing a reconnect.
                self._path_hash_mode = phm
                return {'success': True, 'message': f'Path hash mode set to: {value}'}
            elif param == 'help':
                return {'success': True, 'help': 'set'}
            else:
                # Try as custom variable
                self.execute(self.mc.commands.set_custom_var(param, value), timeout=20)
                return {'success': True, 'message': f'Custom var {param} set to: {value}'}
        except Exception as e:
            # TimeoutError on the outer asyncio future has an empty str(e);
            # surface the type so the log isn't blank.
            err_msg = str(e) or type(e).__name__
            logger.error(f"set_param({param}={value}) failed: {err_msg}")
            return {'success': False, 'error': err_msg}

    def node_discover(self, type_filter: str = None) -> Dict:
        """Discover nodes on the mesh."""
        if not self.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        try:
            from meshcore.events import EventType
            types = 0xFF  # all types
            if type_filter:
                type_map = {'com': 1, 'rep': 2, 'room': 3, 'sensor': 4, 'sens': 4}
                t = type_map.get(type_filter.lower())
                if t:
                    types = t
            res = self.execute(
                self.mc.commands.send_node_discover_req(types),
                timeout=10
            )
            # Collect responses with timeout
            results = []
            try:
                while True:
                    ev = self.execute(
                        self.mc.wait_for_event(EventType.DISCOVER_RESPONSE, timeout=5),
                        timeout=10
                    )
                    if ev and hasattr(ev, 'payload'):
                        results.append(ev.payload)
                    else:
                        break
            except Exception:
                pass  # timeout = no more responses
            return {'success': True, 'data': results}
        except Exception as e:
            logger.error(f"node_discover failed: {e}")
            return {'success': False, 'error': str(e)}
