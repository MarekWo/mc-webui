"""Contact records and flags: pure helpers (moved from app/device_manager.py in R9)."""
from typing import Dict, Optional
from urllib.parse import parse_qs, urlparse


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


def _to_str(val) -> str:
    """Convert bytes or other types to string. Used for expected_ack, pkt_payload, etc."""
    if val is None:
        return ''
    if isinstance(val, bytes):
        return val.hex()
    return str(val)
