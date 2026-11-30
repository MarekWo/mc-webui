"""Contact records and flags: pure helpers (moved from app/device_manager.py in R9)."""
import struct
from typing import Dict, Optional, Tuple
from urllib.parse import parse_qs, quote, urlparse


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

# Node type of a chat (COM) contact. A repeater, room server or sensor runs a
# plain-text DM from a client that is admin on it as a CLI command
# (simple_repeater MyMesh.cpp: PAYLOAD_TYPE_TXT_MSG && isAdmin ->
# handleCommand), so non-owners DM, and see DM threads with, chat contacts only.
CHAT_CONTACT_TYPE = 1


def is_chat_type(contact_type) -> bool:
    """True when a contact's type is chat. None and unknown are not."""
    try:
        return int(contact_type) == CHAT_CONTACT_TYPE
    except (TypeError, ValueError):
        return False

# Companion CLI over the app link (CMD_RUN_CLI_COMMAND) needs firmware 1.18.


# Contact flags as named fields (R15; the /api/v1 contact resource).
CONTACT_FLAG_FIELDS = {
    'favourite': 0x01,
    'telemetry_base': 0x02,
    'telemetry_location': 0x04,
    'telemetry_environment': 0x08,
    'remote_cli': CONTACT_FLAG_REMOTE_CLI,
}


def flags_to_fields(flags: int) -> dict:
    flags = int(flags or 0)
    return {name: bool(flags & bit) for name, bit in CONTACT_FLAG_FIELDS.items()}


def fields_to_flags(current: int, **fields) -> int:
    """``current`` with the named fields set or cleared (None = unchanged);
    unknown bits are kept."""
    flags = int(current or 0) & 0xFF
    for name, value in fields.items():
        if name not in CONTACT_FLAG_FIELDS:
            raise ValueError(f'Unknown contact flag {name!r}')
        if value is None:
            continue
        if not isinstance(value, bool):
            raise ValueError(f'{name} must be true or false')
        bit = CONTACT_FLAG_FIELDS[name]
        flags = (flags | bit) if value else (flags & ~bit)
    return flags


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


MAX_DEVICE_NAME = 31            # bytes: the firmware keeps 32 with the NUL
MAX_PATH_HOPS = {1: 63, 2: 32, 3: 21}      # 64 bytes; the hop count has 6 bits
_URI_SAFE = "-_.!~*'()"         # what encodeURIComponent leaves alone


def short_name(name: str) -> str:
    """``name`` cut to what the firmware stores, between characters."""
    raw = (name or '').replace('\x00', '').strip().encode('utf-8', 'ignore')[:MAX_DEVICE_NAME]
    return raw.decode('utf-8', 'ignore')


def check_contact_path(path, hash_size=None, empty: bool = False) -> Tuple[str, int]:
    """(lower-case hex, bytes per hop) of a route, or ValueError. ``empty``:
    '' is allowed (direct)."""
    size = 1 if hash_size is None else hash_size
    if isinstance(size, bool) or not isinstance(size, int) or size not in MAX_PATH_HOPS:
        raise ValueError('hash_size must be 1, 2 or 3')
    if not isinstance(path, str):
        raise ValueError('path must be a string of hex characters')
    path = path.strip().lower()
    if not path and empty:
        return '', size
    if not path or set(path) - set('0123456789abcdef'):
        raise ValueError('path must be hex characters')
    if len(path) % (2 * size):
        raise ValueError(f'path must be a multiple of {2 * size} hex characters (hash_size {size})')
    if len(path) // (2 * size) > MAX_PATH_HOPS[size]:
        raise ValueError(f'path must be at most {MAX_PATH_HOPS[size]} hops (hash_size {size})')
    return path, size


def device_path(out_path, out_path_len) -> Tuple[Optional[str], Optional[int]]:
    """(hex, bytes per hop) of a stored device path: (None, None) for flood or
    unknown, ('', None) for direct."""
    if not isinstance(out_path_len, int) or out_path_len < 0:
        return None, None
    if out_path_len == 0:
        return '', None
    path = out_path.lower() if isinstance(out_path, str) else ''
    size, rest = divmod(len(path), 2 * out_path_len)
    if rest or size not in MAX_PATH_HOPS:
        return path or None, None
    return path, size


def contact_uri(public_key: str, name: str, contact_type: int) -> str:
    """The contact URI of QR codes (MeshCore docs/qr_codes.md)."""
    kind = contact_type if contact_type in (1, 2, 3, 4) else 1
    return (f'meshcore://contact/add?name={quote(name, safe=_URI_SAFE)}'
            f'&public_key={public_key}&type={kind}')


def contact_card(public_key: str, name: str, contact_type: int) -> Optional[str]:
    """The share card of the web UI (static/js/share-tokens.js), for the text
    of a message; None without a name."""
    for char in '>\n\r':
        name = name.replace(char, '')
    kind = contact_type if contact_type in (1, 2, 3, 4) else 1
    return f'<{public_key}:{kind}:{name.strip()}>' if name.strip() else None


_PAYLOAD_TYPE_ADVERT = 4
_MAX_ADVERT_DATA = 32


def parse_advert_blob(uri: str) -> Dict:
    """The contact in a ``meshcore://<hex>`` URI (or the hex alone): a whole
    advert packet, its signature checked. ValueError.

    Decoded here instead of by the radio (CMD_IMPORT_CONTACT): that one only
    queues the packet, as if heard, and whether a contact comes of it depends
    on the auto-add settings.
    """
    bad = ValueError('uri must be a meshcore:// contact or a signed advert in hex')
    text = uri[len('meshcore://'):] if uri.startswith('meshcore://') else uri
    try:
        raw = bytes.fromhex(text)
        i = 1
        if (raw[0] >> 2) & 0x0F != _PAYLOAD_TYPE_ADVERT:
            raise bad
        if raw[0] & 0x03 in (0, 3):             # transport codes
            i += 4
        i += 1 + (raw[i] & 0x3F) * ((raw[i] >> 6) + 1)
        payload = raw[i:]
        key, stamp, signature, data = payload[:32], payload[32:36], payload[36:100], payload[100:]
        data = data[:_MAX_ADVERT_DATA]
        flags = data[0]
    except (ValueError, IndexError):
        raise bad from None
    _check_signature(key, signature, key + stamp + data)
    i = 1
    lat = lon = None
    if flags & 0x10:
        if len(data) < 9:
            raise bad
        lat, lon = (v / 1e6 for v in struct.unpack('<ii', data[1:9]))
        if abs(lat) > 90 or abs(lon) > 180:
            lat = lon = None
        i += 8
    i += 2 * bool(flags & 0x20) + 2 * bool(flags & 0x40)
    name = short_name(data[i:].decode('utf-8', 'ignore')) if flags & 0x80 else ''
    if not name:
        raise ValueError('the advert has no name')
    kind = flags & 0x0F
    return {'public_key': key.hex(), 'adv_name': name, 'type': kind if kind in (1, 2, 3, 4) else 1,
            'adv_lat': lat, 'adv_lon': lon, 'last_advert': struct.unpack('<I', stamp)[0]}


def _check_signature(key: bytes, signature: bytes, message: bytes) -> None:
    from Crypto.Signature import eddsa
    try:
        eddsa.new(eddsa.import_public_key(key), 'rfc8032').verify(message, signature)
    except ValueError:
        raise ValueError('the advert is not signed by its sender') from None


def _to_str(val) -> str:
    """Convert bytes or other types to string. Used for expected_ack, pkt_payload, etc."""
    if val is None:
        return ''
    if isinstance(val, bytes):
        return val.hex()
    return str(val)


# Auto-add policy (firmware 1.18 CMD_SET/GET_AUTOADD_CONFIG, R15). The type
# bits count only with manual approval on (then the companion adds those
# types by itself); the hop limit applies in both modes.
AUTOADD_OVERWRITE_OLDEST = 0x01
AUTOADD_TYPE_BITS = {'chat': 0x02, 'repeater': 0x04, 'room': 0x08, 'sensor': 0x10}
MAX_HOP_LIMIT = 63


def autoadd_from_config(config: int, max_hops) -> dict:
    """Firmware bytes -> fields. hop_limit None = no limit, 0 = direct only,
    k = up to k hops (firmware max_hops = k + 1, 0 = no limit)."""
    config = int(config or 0)
    hop_limit = None if not max_hops else int(max_hops) - 1
    return {
        'types': {name: bool(config & bit) for name, bit in AUTOADD_TYPE_BITS.items()},
        'overwrite_oldest': bool(config & AUTOADD_OVERWRITE_OLDEST),
        'hop_limit': hop_limit,
    }


def autoadd_to_config(current_config: int, current_max_hops, *, types=None,
                      overwrite_oldest=None, hop_limit='unchanged') -> tuple:
    """Fields -> (config, max_hops), starting from the current values."""
    config = int(current_config or 0) & 0xFF
    max_hops = int(current_max_hops or 0)
    for name, value in (types or {}).items():
        if name not in AUTOADD_TYPE_BITS:
            raise ValueError(f'Unknown contact type {name!r} (chat, repeater, room, sensor)')
        if not isinstance(value, bool):
            raise ValueError(f'types.{name} must be true or false')
        bit = AUTOADD_TYPE_BITS[name]
        config = (config | bit) if value else (config & ~bit)
    if overwrite_oldest is not None:
        if not isinstance(overwrite_oldest, bool):
            raise ValueError('overwrite_oldest must be true or false')
        config = (config | AUTOADD_OVERWRITE_OLDEST) if overwrite_oldest else (config & ~AUTOADD_OVERWRITE_OLDEST)
    if hop_limit != 'unchanged':
        if hop_limit is None:
            max_hops = 0
        elif isinstance(hop_limit, bool) or not isinstance(hop_limit, int) or not 0 <= hop_limit <= MAX_HOP_LIMIT:
            raise ValueError(f'hop_limit must be null or 0-{MAX_HOP_LIMIT}')
        else:
            max_hops = hop_limit + 1
    return config, max_hops
