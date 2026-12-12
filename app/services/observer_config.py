"""Observer (MQTT packet capture) configuration: settings and brokers.

Shared by the web routes (app/routes/api.py, /api/observer/...) and /api/v1
(revision 10). No Flask here: failures are exceptions (BrokerNotFound a
LookupError, BrokerExists and bad input ValueErrors). Every write is followed
by ``observer.reload()`` (it applies the change on a daemon thread).

Broker passwords are write-only: no view here carries one, only has_password.
Presets come from app/observer_auth.py, which stays the same on dev and v3.
"""
import re
import sqlite3
from typing import Dict

from app import observer_auth
from app.services.invalid import InvalidField

IATA = re.compile(r'[a-z]{3}')
MAX_ADVERT_HOURS = 8760


class BrokerNotFound(LookupError):
    pass


class BrokerExists(ValueError):
    field, reason = 'name', 'taken'


def broker_view(row: Dict) -> Dict:
    """A broker row for API responses: never the stored password."""
    preset = observer_auth.get_preset(row.get('preset'))
    return {
        'id': row['id'],
        'name': row['name'],
        'preset': row.get('preset') or '',
        'token_auth': bool(preset and preset.get('auth') == 'token'),
        'host': preset['host'] if preset else row['host'],
        'port': preset['port'] if preset else row['port'],
        'username': row.get('username', ''),
        'has_password': bool(row.get('password')),
        'use_tls': bool(row.get('use_tls')),
        'tls_verify': bool(row.get('tls_verify', 1)),
        'is_disabled': bool(row.get('is_disabled')),
    }


def broker_fields(data: Dict, partial: bool = False) -> Dict:
    """Validated, normalized broker fields from a request body (ValueError).

    ``preset``: an id from observer_auth.PRESETS fills host, port and TLS and
    clears username/password (the preset logs in by itself); '' makes the
    broker a typed-in one again.
    """
    fields = {}
    if data.get('preset'):
        preset = observer_auth.get_preset(data.get('preset'))
        if not preset:
            raise InvalidField('preset', 'unknown', f"Unknown preset '{data.get('preset')}'")
        name = (data.get('name') or '').strip() or preset['label']
        if 'name' in data or not partial:
            fields['name'] = name
        fields.update(preset=data['preset'], host=preset['host'], port=preset['port'],
                      username='', password='', use_tls=bool(preset.get('tls')),
                      tls_verify=True)
        if 'is_disabled' in data:
            fields['is_disabled'] = bool(data.get('is_disabled'))
        return fields
    if 'preset' in data:
        fields['preset'] = ''
    if 'name' in data or not partial:
        name = (data.get('name') or '').strip()
        if not name:
            raise InvalidField('name', 'required', 'Name is required')
        fields['name'] = name
    if 'host' in data or not partial:
        host = (data.get('host') or '').strip()
        if not host:
            raise InvalidField('host', 'required', 'Host is required')
        fields['host'] = host
    if 'port' in data or not partial:
        try:
            port = int(data.get('port') or 1883)
        except (TypeError, ValueError):
            raise InvalidField('port', 'invalid_type', 'Port must be a number') from None
        if not 1 <= port <= 65535:
            raise InvalidField('port', 'out_of_range', 'Port must be between 1 and 65535')
        fields['port'] = port
    if 'username' in data:
        fields['username'] = (data.get('username') or '').strip()
    if 'password' in data:
        # Present key with an empty value clears the password; an absent key
        # leaves it unchanged (passwords are never returned, so an edit form
        # cannot round-trip them).
        fields['password'] = data.get('password') or ''
    for flag in ('use_tls', 'tls_verify', 'is_disabled'):
        if flag in data:
            fields[flag] = bool(data.get(flag))
    return fields


def changed_settings(current: Dict, data: Dict) -> Dict:
    """``current`` with the fields of ``data`` applied (partial; ValueError)."""
    settings = dict(current)
    if 'enabled' in data:
        settings['enabled'] = bool(data.get('enabled'))
    if 'iata' in data:
        iata = (data.get('iata') or '').strip().lower()
        if iata and not IATA.fullmatch(iata):
            raise InvalidField('iata', 'invalid', 'IATA must be empty or exactly 3 letters')
        settings['iata'] = iata
    if 'advert_interval_hours' in data:
        try:
            hours = int(data.get('advert_interval_hours') or 0)
        except (TypeError, ValueError):
            raise InvalidField('advert_interval_hours', 'invalid_type',
                               'Advert interval must be a number') from None
        if not 0 <= hours <= MAX_ADVERT_HOURS:
            raise InvalidField('advert_interval_hours', 'out_of_range',
                               f'Advert interval must be 0-{MAX_ADVERT_HOURS} hours')
        settings['advert_interval_hours'] = hours
    return settings


def _reload(observer) -> None:
    if observer is not None:
        observer.reload()


def save_settings(db, observer, data: Dict) -> Dict:
    settings = changed_settings(observer.get_settings(), data)
    db.set_setting_json(observer.SETTINGS_KEY, settings)
    _reload(observer)
    return settings


def get_broker(db, broker_id: int) -> Dict:
    row = db.get_observer_broker(broker_id)
    if row is None:
        raise BrokerNotFound('Broker not found')
    return row


def create_broker(db, observer, data: Dict) -> Dict:
    fields = broker_fields(data, partial=False)
    try:
        bid = db.create_observer_broker(
            fields['name'], fields['host'], fields['port'],
            username=fields.get('username', ''),
            password=fields.get('password', ''),
            use_tls=fields.get('use_tls', False),
            tls_verify=fields.get('tls_verify', True),
            preset=fields.get('preset') or None,
            is_disabled=fields.get('is_disabled', False))
    except sqlite3.IntegrityError:
        raise BrokerExists(f'Broker "{fields["name"]}" already exists') from None
    _reload(observer)
    return db.get_observer_broker(bid)


def update_broker(db, observer, broker_id: int, data: Dict) -> Dict:
    get_broker(db, broker_id)
    fields = broker_fields(data, partial=True)
    try:
        db.update_observer_broker(broker_id, **fields)
    except sqlite3.IntegrityError:
        raise BrokerExists(f'Broker "{fields.get("name")}" already exists') from None
    _reload(observer)
    return db.get_observer_broker(broker_id)


def delete_broker(db, observer, broker_id: int) -> None:
    get_broker(db, broker_id)
    db.delete_observer_broker(broker_id)
    _reload(observer)
