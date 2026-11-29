"""Wire shapes of /api/v1 resources (R16): allow-lists, never a row as is.

Repositories return whole rows (``SELECT *``: channel secrets, raw packets,
raw JSON); every resource a client sees is built here field by field, so a
column added to a table never leaks by itself. tests/test_auth_web.py walks
every viewer route looking for secrets.
"""

import calendar
import json
import time
from typing import Dict, Optional

from app.domain.ids import conversation_for_channel, conversation_for_dm
from app.geo import sanitize_latlon


def _int(value) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _num(value) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _unix(value) -> Optional[int]:
    """Unix seconds of an int, a numeric string or SQLite's 'YYYY-MM-DD HH:MM:SS' (UTC)."""
    as_int = _int(value)
    if as_int is not None:
        return as_int
    if not isinstance(value, str) or not value:
        return None
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%dT%H:%M:%S'):
        try:
            return calendar.timegm(time.strptime(value[:19], fmt))
        except ValueError:
            continue
    return None


# -- messages -------------------------------------------------------------------

def channel_message(row: Dict) -> Dict:
    return {
        'id': f"cm:{row['id']}",
        'conversation': conversation_for_channel(row.get('channel_id')),
        'kind': 'channel',
        'ts': _int(row.get('timestamp')) or 0,
        'sender_ts': _int(row.get('sender_timestamp')),
        'text': row.get('content') or '',
        'own': bool(row.get('is_own')),
        'sender': row.get('sender') or None,
        'txt_type': _int(row.get('txt_type')) or 0,
        'snr': _num(row.get('snr')),
        'path_len': _int(row.get('path_len')),
        'echoes': _int(row.get('echo_count')) or 0,
        'delivery': None,
    }


def direct_message(row: Dict) -> Dict:
    own = row.get('direction') == 'out'
    delivery = None
    if own:
        delivery = {
            'status': row.get('delivery_status') or 'pending',
            'attempt': _int(row.get('delivery_attempt')),
            'max_attempts': _int(row.get('delivery_max_attempts')),
            'path': row.get('delivery_path') or None,
        }
    return {
        'id': f"dm:{row['id']}",
        'conversation': conversation_for_dm(row.get('contact_pubkey')),
        'kind': 'direct',
        'ts': _int(row.get('timestamp')) or 0,
        'sender_ts': _int(row.get('sender_timestamp')),
        'text': row.get('content') or '',
        'own': own,
        'sender': None,
        'txt_type': _int(row.get('txt_type')) or 0,
        'snr': _num(row.get('snr')),
        'path_len': _int(row.get('path_len')),
        'echoes': None,
        'delivery': delivery,
    }


def message(space: str, row: Dict) -> Dict:
    return channel_message(row) if space == 'cm' else direct_message(row)


# -- conversations ------------------------------------------------------------------

def conversation(item: Dict) -> Dict:
    """``item``: a channel_summaries / dm_summaries row plus kind and last."""
    if item['kind'] == 'c':
        last = item.get('last')
        return {
            'id': conversation_for_channel(item['channel_id']),
            'kind': 'channel',
            'name': item.get('name') or '',
            'channel': item['channel_id'],
            'contact': None,
            'read_ts': _int(item.get('read_ts')) or 0,
            'unread_count': _int(item.get('unread_count')) or 0,
            'attention_count': _int(item.get('attention_count', item.get('unread_count'))) or 0,
            'muted': bool(item.get('muted')),
            'favorite': bool(item.get('favorite')),
            'notify_profile': item.get('notify_profile') or None,
            'last_message': channel_message(last) if last else None,
        }
    last = item.get('last')
    return {
        'id': conversation_for_dm(item['pk']),
        'kind': 'direct',
        'name': item.get('name') or item['pk'][:12],
        'channel': None,
        'contact': item['pk'],
        'read_ts': _int(item.get('read_ts')) or 0,
        'unread_count': _int(item.get('unread_count')) or 0,
        'attention_count': _int(item.get('attention_count', item.get('unread_count'))) or 0,
        'muted': False,
        'favorite': False,
        'notify_profile': None,
        'last_message': direct_message(last) if last else None,
    }


# -- channels, contacts, device -----------------------------------------------------

def channel(item: Dict) -> Dict:
    """A channel_summaries row. Never the key: ``id`` is a hash of it."""
    return {
        'id': item['channel_id'],
        'slot': _int(item.get('idx')),
        'name': item.get('name') or '',
        'conversation': conversation_for_channel(item['channel_id']),
        'region': item.get('region') or None,
    }


def contact(row: Dict, *, ignored: bool = False, blocked: bool = False) -> Dict:
    pk = (row.get('public_key') or '').lower()
    lat, lon = sanitize_latlon(row.get('adv_lat'), row.get('adv_lon'))
    out_len = _int(row.get('out_path_len'))
    return {
        'public_key': pk,
        'name': row.get('name') or '',
        'type': _int(row.get('type')) or 0,
        'flags': _int(row.get('flags')) or 0,
        'lat': lat,
        'lon': lon,
        'last_advert': _unix(row.get('last_advert')),
        'first_seen': _unix(row.get('first_seen')),
        'last_seen': _unix(row.get('last_seen')),
        'source': row.get('source') or None,
        'out_path_len': out_len,
        'protected': bool(row.get('is_protected')),
        'no_auto_flood': bool(row.get('no_auto_flood')),
        'ignored': bool(ignored),
        'blocked': bool(blocked),
        'conversation': conversation_for_dm(pk),
    }


DEVICE_RADIO = ('tx_power', 'max_tx_power', 'radio_freq', 'radio_bw', 'radio_sf', 'radio_cr')


def device(row: Optional[Dict], connected: bool, owner: bool = False) -> Dict:
    """The radio this server drives: the stored identity row and SELF_INFO.
    Its position only for the owner: it is where the owner's radio stands."""
    row = row or {}
    info = {}
    raw = row.get('self_info')
    if raw:
        try:
            info = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except (TypeError, ValueError):
            info = {}
        if not isinstance(info, dict):
            info = {}
    lat, lon = sanitize_latlon(info.get('adv_lat'), info.get('adv_lon')) if owner else (None, None)
    out = {
        'public_key': (row.get('public_key') or info.get('public_key') or '').lower() or None,
        'name': row.get('name') or info.get('name') or None,
        'connected': bool(connected),
        'lat': lat,
        'lon': lon,
    }
    for key in DEVICE_RADIO:
        out[key] = _num(info.get(key))
    return out
