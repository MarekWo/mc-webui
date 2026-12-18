"""Wire shapes of /api/v1 resources (R16): allow-lists, never a row as is.

Repositories return whole rows (``SELECT *``: channel secrets, raw packets,
raw JSON); every resource a client sees is built here field by field, so a
column added to a table never leaks by itself. tests/test_auth_web.py walks
every viewer route looking for secrets.
"""

import calendar
import json
import math
import time
from typing import Dict, List, Optional

from app.domain.contacts import device_path
from app.domain.device import (LOCATION_POLICIES, TELEMETRY_FIELDS, TELEMETRY_MODES, mode_name,
                               signed_dbm)
from app.domain.ids import (conversation_for_channel, conversation_for_dm, conversation_of_dm,
                            is_sender_prefix)
from app.geo import advert_position, sanitize_latlon
from app.services.message_meta import path_shape


def _int(value) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):     # inf
        return None


def _num(value) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None    # JSON has no Infinity or NaN


def _str(value) -> Optional[str]:
    return value if isinstance(value, str) else None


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

def _repeaters(row: Dict) -> List[str]:
    hops = row.get('echo_repeaters')
    return [h for h in hops if isinstance(h, str)] if isinstance(hops, list) else []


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
        'sender_prefix': None,
        'txt_type': _int(row.get('txt_type')) or 0,
        'snr': _num(row.get('snr')),
        'path_len': _int(row.get('path_len')),
        'echoes': _int(row.get('echo_count')) or 0,
        'repeaters': _repeaters(row) if row.get('is_own') else None,
        'delivery': None,
        'author': None,
        'hops': _int(row.get('hops')),
        'hash_size': _int(row.get('hash_size')),
        'region': row.get('region') or None,
        'packet_hash': row.get('packet_hash') or None,
        'can_resend': bool(row.get('can_resend')),
        # revision 13 (T25): whether a repeater echoed an own message
        'echo_state': _echo_state(row) if row.get('is_own') else None,
        'auto_resent': bool(row.get('auto_resent')) if row.get('is_own') else False,
        'rssi': None,
    }


ECHO_STATES = ('waiting', 'resent', 'heard', 'failed')


def _echo_state(row: Dict) -> Optional[str]:
    state = row.get('echo_state')
    if state not in ECHO_STATES:
        return None
    # An echo stored by another path (the payload link of a late repeat)
    if state == 'failed' and (_int(row.get('echo_count')) or 0) > 0:
        return 'heard'
    return state


def direct_message(row: Dict) -> Dict:
    own = row.get('direction') == 'out'
    delivery = None
    if own:
        # An ACK row of this DM means delivered, whatever the stored status says
        acked = row.get('ack_id') is not None
        delivery = {
            'status': 'delivered' if acked else row.get('delivery_status') or 'pending',
            'attempt': _int(row.get('delivery_attempt')),
            'max_attempts': _int(row.get('delivery_max_attempts')),
            'path': _str(row.get('delivery_path')) or None,
            'hash_size': _int(row.get('delivery_path_hash_size')) or 1,
            'snr': _num(row.get('ack_snr')),
            'route': _str(row.get('ack_route')) or None,
        }
    hops, hash_size = path_shape(row.get('path_len'))
    # An incoming DM stored without a contact: its sender's key prefix
    sender_prefix = row.get('sender_prefix') if not row.get('contact_pubkey') else None
    if not is_sender_prefix(sender_prefix):
        sender_prefix = None
    return {
        'id': f"dm:{row['id']}",
        'conversation': conversation_of_dm(row.get('contact_pubkey'), sender_prefix),
        'kind': 'direct',
        'ts': _int(row.get('timestamp')) or 0,
        'sender_ts': _int(row.get('sender_timestamp')),
        'text': row.get('content') or '',
        'own': own,
        'sender': None,
        'sender_prefix': sender_prefix,
        'txt_type': _int(row.get('txt_type')) or 0,
        'snr': _num(row.get('snr')),
        'path_len': _int(row.get('path_len')),
        # revision 13 (T23): the heard copies of an incoming DM's packet
        'echoes': _int(row.get('echo_count')) if not own else None,
        'repeaters': None,
        'delivery': delivery,
        'author': _author(row.get('author')),
        'hops': hops,
        'hash_size': hash_size,
        'region': None,
        'packet_hash': (row.get('packet_hash') or None) if not own else None,
        'can_resend': False,
        'echo_state': None,
        'auto_resent': False,
        'rssi': _int(row.get('rssi')) if not own else None,
    }


def _author(value) -> Optional[Dict]:
    """A room post's author (R18; resolved by ConversationService)."""
    if not isinstance(value, dict) or not value.get('prefix'):
        return None
    return {'prefix': value['prefix'], 'public_key': value.get('public_key') or None,
            'name': value.get('name') or None}


def message(space: str, row: Dict) -> Dict:
    return channel_message(row) if space == 'cm' else direct_message(row)


def echo(row: Dict) -> Dict:
    """One heard copy of a channel message's (or incoming DM's) packet."""
    path = _str('' if row.get('path') is None else row['path'])
    hash_size = row.get('hash_size') or 1
    if hash_size not in (1, 2, 3):
        hash_size = None
    return {
        'path': path,
        'hops': len(path) // (2 * hash_size) if path is not None and hash_size else None,
        'hash_size': hash_size,
        'snr': _num(row.get('snr')),
        'ts': _unix(row.get('received_at')),
        'direction': 'sent' if row.get('direction') == 'sent' else 'incoming',
        'rssi': _int(row.get('rssi')),      # revision 13
    }


def analyzer(row: Dict) -> Dict:
    return {
        'id': row['id'],
        'name': row.get('name') or '',
        'url_template': row.get('url_template') or '',
        'is_default': bool(row.get('is_default')),
        'is_disabled': bool(row.get('is_disabled')),     # revision 10
    }


# -- observer (revision 10) ---------------------------------------------------------

def observer_settings(s: Dict) -> Dict:
    return {
        'enabled': bool(s.get('enabled')),
        'iata': _str(s.get('iata')) or '',
        'advert_interval_hours': _int(s.get('advert_interval_hours')) or 0,
    }


def observer_broker(b: Dict) -> Dict:
    """A broker of ObserverManager.get_status(): never a password or token."""
    return {
        'id': b['id'],
        'name': b.get('name') or '',
        'preset': b.get('preset') or None,
        'token_auth': bool(b.get('token_auth')),
        'host': b.get('host') or '',
        'port': _int(b.get('port')),
        'username': b.get('username') or '',
        'has_password': bool(b.get('has_password')),
        'use_tls': bool(b.get('use_tls')),
        'tls_verify': bool(b.get('tls_verify')),
        'is_disabled': bool(b.get('is_disabled')),
        'connected': bool(b.get('connected')),
        'last_error': _str(b.get('last_error')) or None,
    }


def observer_preset(p: Dict) -> Dict:
    return {
        'id': p['id'],
        'label': p.get('label') or p['id'],
        'url': p.get('url') or None,
        'host': p.get('host') or '',
        'port': _int(p.get('port')),
        'auth': p.get('auth') or 'none',
        'requires_iata': bool(p.get('requires_iata')),
        'approval_contact': p.get('approval_contact') or None,
    }


def observer_live(s: Dict) -> Dict:
    """The live part of the status (also the /ws observer_status frame)."""
    return {
        'enabled': bool(s.get('enabled')),
        'running': bool(s.get('running')),
        'reason': _str(s.get('reason')) or None,
        'origin': _str(s.get('origin')) or None,
        'origin_id': _str(s.get('origin_id')) or None,
        'packets_seen': _int(s.get('packets_seen')) or 0,
        'packets_published': _int(s.get('packets_published')) or 0,
    }


def observer(status: Dict) -> Dict:
    """GET /observer from ObserverManager.get_status()."""
    live = observer_live(status)
    live['last_advert_at'] = _int(status.get('last_advert_at')) or None
    return {
        'settings': observer_settings(status.get('settings') or {}),
        'status': live,
        'brokers': [observer_broker(b) for b in status.get('brokers') or ()],
        'presets': [observer_preset(p) for p in status.get('presets') or ()],
    }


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
            'contact_prefix': None,
            'read_ts': _int(item.get('read_ts')) or 0,
            'unread_count': _int(item.get('unread_count')) or 0,
            'attention_count': _int(item.get('attention_count', item.get('unread_count'))) or 0,
            'muted': bool(item.get('muted')),
            'favorite': bool(item.get('favorite')),
            'notify_profile': item.get('notify_profile') or None,
            'last_message': channel_message(last) if last else None,
            'room': None,
        }
    last = item.get('last')
    is_room = _int(item.get('peer_type')) == 3
    # A prefix conversation (d:<12 hex>): the sender's full key is not known
    prefix = item['pk'] if is_sender_prefix(item['pk']) else None
    return {
        'id': conversation_of_dm(None, prefix) if prefix else conversation_for_dm(item['pk']),
        'kind': 'room' if is_room else 'direct',
        'name': item.get('name') or item['pk'][:12],
        'channel': None,
        'contact': None if prefix else item['pk'],
        'contact_prefix': prefix,
        'read_ts': _int(item.get('read_ts')) or 0,
        'unread_count': _int(item.get('unread_count')) or 0,
        'attention_count': _int(item.get('attention_count', item.get('unread_count'))) or 0,
        'muted': bool(item.get('room_muted')) if is_room else False,
        # the contact's favourite flag on the radio (contact.flags bit 0), revision 9
        'favorite': bool((_int(item.get('contact_flags')) or 0) & 1),
        'notify_profile': None,
        'last_message': direct_message(last) if last else None,
        'room': _conversation_room(item.get('room')) if is_room else None,
    }


def _conversation_room(value) -> Optional[Dict]:
    """The caller's view of a room conversation (R18): owners get the
    session, viewers only whether they may post. Allow-listed."""
    if not isinstance(value, dict):
        return None
    out = {'can_post': bool(value.get('can_post'))}
    if 'logged_in' in value:                      # the owner's view
        out['logged_in'] = bool(value.get('logged_in'))
        out['role'] = value.get('role') or None
        out['viewers'] = value.get('viewers') or 'hidden'
    return out


# -- channels, contacts, device -----------------------------------------------------

def channel(item: Dict) -> Dict:
    """A channel_summaries row. Never the key: ``id`` is a hash of it."""
    return {
        'id': item['channel_id'],
        'slot': _int(item.get('idx')),
        'name': item.get('name') or '',
        'conversation': conversation_for_channel(item['channel_id']),
        'region': item.get('region') or None,
        'is_public': _int(item.get('idx')) == 0,
    }


def region(row: Dict) -> Dict:
    """A regions row. Its key stays here: a client has no use for it. (It is
    made from the name, so whoever knows the name of a public region has it.)"""
    return {'id': int(row['id']), 'name': row['name'], 'is_default': bool(row['is_default'])}


def contact(row: Dict, *, ignored: bool = False, blocked: bool = False,
            on_device: bool = False, pending: bool = False) -> Dict:
    pk = (row.get('public_key') or '').lower()
    lat, lon = advert_position(row.get('adv_lat'), row.get('adv_lon'))
    out_len = _int(row.get('out_path_len'))
    # A path is the radio's: what is left in the row of a cached contact is none
    path, hash_size = device_path(row.get('out_path'), out_len) if on_device else (None, None)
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
        'path': path,
        'hash_size': hash_size,
        'on_device': bool(on_device),
        'pending': bool(pending),
    }


def pending_contact(c: Dict) -> Dict:
    """An entry of the radio library's pending list."""
    lat, lon = advert_position(c.get('adv_lat'), c.get('adv_lon'))
    return {'public_key': c['public_key'], 'name': c.get('name') or '',
            'type': _int(c.get('type')) or 0, 'lat': lat, 'lon': lon,
            'last_advert': _int(c.get('last_advert'))}


def saved_path(row: Dict) -> Dict:
    return {'id': row['id'], 'path': row.get('path_hex') or '',
            'hash_size': _int(row.get('hash_size')) or 1, 'label': row.get('label') or '',
            'primary': bool(row.get('is_primary')), 'order': _int(row.get('sort_order')) or 0}


DEVICE_RADIO = ('tx_power', 'max_tx_power', 'radio_freq', 'radio_bw', 'radio_sf', 'radio_cr')


def stored_json(raw) -> Dict:
    info = {}
    if raw:
        try:
            info = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except (TypeError, ValueError):
            info = {}
        if not isinstance(info, dict):
            info = {}
    return info


def device(row: Optional[Dict], connected: bool, owner: bool = False,
           limits: Optional[Dict] = None) -> Dict:
    """The radio this server drives: the stored identity row, SELF_INFO and
    DEVICE_INFO. Its position and what it tells whom only for the owner: it is
    where the owner's radio stands."""
    row = row or {}
    info, about = stored_json(row.get('self_info')), stored_json(row.get('device_info'))
    lat, lon = sanitize_latlon(info.get('adv_lat'), info.get('adv_lon')) if owner else (None, None)
    out = {
        'public_key': (row.get('public_key') or info.get('public_key') or '').lower() or None,
        'name': row.get('name') or info.get('name') or None,
        'connected': bool(connected),
        'lat': lat,
        'lon': lon,
    }
    for key in DEVICE_RADIO:
        out[key] = _num(signed_dbm(info.get(key)) if key.endswith('tx_power') else info.get(key))
    mode = _int(about.get('path_hash_mode'))
    telemetry = {name: mode_name(TELEMETRY_MODES, info.get(theirs))
                 for name, theirs in TELEMETRY_FIELDS.items()}
    acks, manual = info.get('multi_acks'), info.get('manual_add_contacts')
    out.update({
        'model': _str(about.get('model')) or None,
        'firmware': {'version': _str(about.get('ver')) or None, 'code': _int(about.get('fw ver'))},
        'hash_size': mode + 1 if mode is not None and 0 <= mode <= 2 else None,
        'limits': {k: _int((limits or {}).get(k)) for k in DEVICE_LIMITS},
        'advert_location': mode_name(LOCATION_POLICIES, info.get('adv_loc_policy'))
        if owner else None,
        'telemetry': telemetry if owner and any(telemetry.values()) else None,
        'multi_acks': bool(acks) if owner and acks is not None else None,
        'manual_add': bool(manual) if owner and manual is not None else None,
    })
    return out


DEVICE_LIMITS = ('contacts_max', 'contacts_used', 'channels_max', 'channels_used',
                 'text_max_bytes', 'channel_text_max', 'dm_text_max')
DATABASE_COUNTS = ('contacts', 'channels', 'channel_messages', 'direct_messages', 'acks',
                   'echoes', 'paths', 'contact_paths', 'advertisements', 'read_status',
                   'db_size_bytes')


def device_stats(view: Dict, counts: Dict) -> Dict:
    """app/domain/device.py stats_view and the row counts of the database."""
    return {**view, 'database': {k: _int(counts.get(k)) for k in DATABASE_COUNTS}}


# -- room servers (R18) ---------------------------------------------------------------

def room(row: Dict, state: Dict, owner: bool, viewer_send: Optional[bool] = None) -> Dict:
    """A room_summaries row and the radio's session with it. Viewers get an
    allow-list of their own (never has_password, auto_login, the session)."""
    from app.domain.rooms import can_post as role_can_post
    pk = (row.get('public_key') or '').lower()
    viewers = row.get('viewers') or 'hidden'
    state = state or {}
    may = bool(state.get('logged_in')) and role_can_post(state.get('role'))
    out = {
        'public_key': pk,
        'name': row.get('name') or pk[:12],
        'conversation': conversation_for_dm(pk),
        'viewers': viewers,
        'can_post': may if owner else (may and viewers == 'post' and bool(viewer_send)),
    }
    if not owner:
        return out
    out.update({
        'has_password': bool(row.get('has_password')),
        'auto_login': bool(row.get('auto_login')),
        'muted': bool(row.get('muted')),
        'last_login_at': _int(row.get('last_login_at')),
        'last_login_role': row.get('last_login_role') or None,
        'session': {
            'logged_in': bool(state.get('logged_in')),
            'role': state.get('role') or None,
            'logged_in_at': _num(state.get('logged_in_at')),
            'last_heard': _num(state.get('last_heard')),
            'stale': bool(state.get('stale')),
        },
    })
    return out
