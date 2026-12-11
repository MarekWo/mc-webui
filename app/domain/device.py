"""What the companion radio is and takes: limits, modes and settings (G5).

Firmware references (companion 1.18): MAX_TEXT_LEN and sendGroupMessage in
src/helpers/BaseChatMesh, the CMD_SET_* handlers in
examples/companion_radio/MyMesh.cpp, the packet sizes in src/MeshCore.h.
Pure functions: no Flask, no database, no radio.
"""

import math
from typing import Dict, Optional

# -- what fits on air ---------------------------------------------------------------

MAX_TRANS_UNIT = 255
MAX_PATH_SIZE = 64
MAX_PACKET_PAYLOAD = 184
CIPHER_BLOCK_SIZE = 16
MAX_TEXT_LEN = 10 * CIPHER_BLOCK_SIZE
_TEXT_HEAD = 5                  # timestamp and type, encrypted with the text
_GROUP_HEAD = 1 + 2             # channel hash and MAC
# Attempts after the fourth hide their number behind the text
_RETRY_TAIL = 2


def channel_text_max(name: Optional[str], scoped: bool = False) -> Optional[int]:
    """Bytes of UTF-8 of a channel message that reach the others whole; None
    when the name of the radio is not known.

    The radio puts "<name>: " in front and cuts what does not fit, without an
    error. A region scope adds four bytes of transport codes to the packet;
    they are outside the encrypted text, and a packet with the longest path
    still has room for them, so it does not change the result (a test holds
    that down, see the arithmetic).
    """
    if not name:
        return None
    head = 1 + 1 + MAX_PATH_SIZE + (4 if scoped else 0)        # header, path length, path, codes
    payload = min(MAX_PACKET_PAYLOAD, MAX_TRANS_UNIT - head)
    plain = (payload - _GROUP_HEAD) // CIPHER_BLOCK_SIZE * CIPHER_BLOCK_SIZE
    text = min(MAX_TEXT_LEN, plain - _TEXT_HEAD)
    return max(0, text - len(f'{name}: '.encode('utf-8')))


def dm_text_max() -> int:
    """Bytes of UTF-8 of a direct message every attempt of which the radio
    sends: it refuses a longer one (the first four attempts take 160)."""
    return MAX_TEXT_LEN - _RETRY_TAIL


# -- modes ------------------------------------------------------------------------------

TELEMETRY_MODES = ('nobody', 'contacts', 'everyone')    # contacts: those with the flag
LOCATION_POLICIES = ('none', 'share', 'prefs')
TELEMETRY_FIELDS = {'base': 'telemetry_mode_base', 'location': 'telemetry_mode_loc',
                    'environment': 'telemetry_mode_env'}

# DEVICE_INFO fields that are kept; never ble_pin
DEVICE_INFO_FIELDS = ('fw ver', 'ver', 'fw_build', 'model', 'max_contacts', 'max_channels',
                      'path_hash_mode', 'repeat')


def mode_name(names, value) -> Optional[str]:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < len(names):
        return None
    return names[value]


def signed_dbm(value):
    """The library reads the signed TX power byte as unsigned."""
    if isinstance(value, int) and not isinstance(value, bool) and 127 < value < 256:
        return value - 256
    return value


def kept_device_info(payload) -> Dict:
    """The allowed fields of a DEVICE_INFO; {} when it is none."""
    if not isinstance(payload, dict) or 'fw ver' not in payload:
        return {}
    return {k: payload[k] for k in DEVICE_INFO_FIELDS if payload.get(k) is not None}


# -- settings: checks of what a client sends -----------------------------------------------

MIN_TX_POWER, MAX_TX_POWER = -9, 127
MAX_NAME_BYTES = 31
FREQ_MHZ, BW_KHZ, SF, CR = (150, 2500), (7, 500), (5, 12), (5, 8)


def _number(value, name: str, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high:
        raise ValueError(f'{name} must be a number from {low} to {high}')       # NaN too
    return float(value)


def _integer(value, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f'{name} must be an integer from {low} to {high}')
    return value


def _one_of(value, name: str, names) -> str:
    if not isinstance(value, str) or value not in names:
        raise ValueError(f"{name} must be one of {', '.join(names)}")
    return value


def _name(value, _) -> str:
    name = value.strip() if isinstance(value, str) else ''
    if not name or any(ord(c) < 32 or ord(c) == 127 for c in name):
        raise ValueError('name must be a text without control characters')
    if len(name.encode('utf-8')) > MAX_NAME_BYTES:
        raise ValueError(f'name must be at most {MAX_NAME_BYTES} bytes of UTF-8')
    return name


def _radio(value, _) -> Dict:
    if not isinstance(value, dict) or set(value) - {'repeat'} != {'freq', 'bw', 'sf', 'cr'}:
        raise ValueError('radio must have freq, bw, sf and cr, all four, and may have repeat')
    repeat = {'repeat': _flag(value['repeat'], 'radio.repeat')} if 'repeat' in value else {}
    return {**repeat, 'freq': _number(value['freq'], 'radio.freq', *FREQ_MHZ),
            'bw': _number(value['bw'], 'radio.bw', *BW_KHZ),
            'sf': _integer(value['sf'], 'radio.sf', *SF),
            'cr': _integer(value['cr'], 'radio.cr', *CR)}


def _telemetry(value, _) -> Dict:
    if not isinstance(value, dict) or not value or not set(value) <= set(TELEMETRY_FIELDS):
        raise ValueError('telemetry must have any of ' + ', '.join(TELEMETRY_FIELDS))
    return {k: _one_of(v, f'telemetry.{k}', TELEMETRY_MODES) for k, v in value.items()}


def _flag(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f'{name} must be true or false')
    return value


SETTINGS = {
    'name': _name,
    'lat': lambda v, n: _number(v, n, -90, 90),
    'lon': lambda v, n: _number(v, n, -180, 180),
    'advert_location': lambda v, n: _one_of(v, n, LOCATION_POLICIES),
    'telemetry': _telemetry,
    'multi_acks': _flag,
    'hash_size': lambda v, n: _integer(v, n, 1, 3),
    'tx_power': lambda v, n: _integer(v, n, MIN_TX_POWER, MAX_TX_POWER),
    'radio': _radio,
}


def check_settings(params: Dict) -> Dict:
    """The settings to change, checked; ValueError (nothing may be sent then)."""
    unknown = sorted(str(k)[:40] for k in params if k not in SETTINGS)
    if unknown or not params:
        raise ValueError('Give any of ' + ', '.join(SETTINGS)
                         + (f"; not {', '.join(unknown[:5])}" if unknown else ''))
    return {name: SETTINGS[name](params[name], name) for name in SETTINGS if name in params}


def scaled(value: float, scale: int) -> float:
    """A float the library turns into the nearest integer of ``value * scale``
    (it cuts the fraction off: 869.618 MHz would become 869617 kHz)."""
    whole = round(value * scale)
    out = whole / scale
    while int(out * scale) != whole:
        out = math.nextafter(out, math.inf if whole > 0 else -math.inf)
    return out


# -- statistics -------------------------------------------------------------------------

STATS_RADIO = ('noise_floor', 'last_rssi', 'last_snr', 'tx_air_secs', 'rx_air_secs')
STATS_PACKETS = ('recv', 'sent', 'flood_tx', 'direct_tx', 'flood_rx', 'direct_rx', 'recv_errors')


def _finite(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value


def stats_view(kept: Optional[Dict]) -> Dict:
    """The last known statistics field by field; everything null before the
    first read, a part the firmware does not have null."""
    kept = kept or {}
    core, battery = kept.get('core') or {}, kept.get('battery') or {}
    radio, packets = kept.get('radio') or {}, kept.get('packets') or {}
    level = _finite(battery.get('level'))
    core_mv = _finite(core.get('battery_mv'))
    read_at = _finite(kept.get('read_at'))
    # battery_mv comes from get_bat when there is one (with its own time),
    # else from the core counters (read with the rest, at read_at)
    battery_read_at = (_finite(kept.get('battery_read_at')) if level is not None
                       else read_at if core_mv is not None else None)
    return {
        'read_at': read_at,
        'battery_mv': level if level is not None else core_mv,
        'battery_read_at': battery_read_at,
        'storage': {k: _finite(battery[k]) for k in ('used_kb', 'total_kb')}
        if 'used_kb' in battery and 'total_kb' in battery else None,
        'uptime_secs': _finite(core.get('uptime_secs')),
        'errors': _finite(core.get('errors')),
        'queue_len': _finite(core.get('queue_len')),
        'radio': {k: _finite(radio.get(k)) for k in STATS_RADIO} if radio else None,
        'packets': {k: _finite(packets.get(k)) for k in STATS_PACKETS} if packets else None,
    }
