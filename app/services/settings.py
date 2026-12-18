"""Settings of this server the app may change (docs/v3/api-v1-gaps.md G8). Flask-free.

Three groups: ``dm_retry`` (the DM retry engine, app/services/direct.py reads
it), ``contacts`` (manual approval, which the radio holds too, and what happens
to adverts of unknown nodes) and ``channel_resend`` (revision 13: the automatic
resend of an own channel message no repeater echoed, messaging.py). The 2.x routes keep their own forms; the defaults
are shared.
"""

from typing import Callable, Dict, Optional

from app.services.contacts import MANUAL_ADD, MANUAL_ADD_UNKNOWN
from app.services.sends import DatabaseSwapped, Expected, RadioChanged, in_database

DM_RETRY_KEY = 'dm_retry_settings'
DM_RETRY_DEFAULTS = {
    'direct_max_retries': 3,       # DIRECT retries before switching to FLOOD
    'direct_flood_retries': 1,     # FLOOD retries after DIRECT exhausted
    'flood_max_retries': 3,        # FLOOD retries when no path known
    'direct_interval': 30,         # seconds between DIRECT retries
    'flood_interval': 60,          # seconds between FLOOD retries
    'grace_period': 60,            # seconds to wait for late ACKs after exhaustion
}
# What /api/v1 takes: from 0 as the 2.x route, at most what its page offers
DM_RETRY_MAX = {
    'direct_max_retries': 20, 'direct_flood_retries': 5, 'flood_max_retries': 10,
    'direct_interval': 300, 'flood_interval': 300, 'grace_period': 300,
}
# T25 (revision 13): an own channel message no repeater echoed is put on air
# again once, ``delay`` seconds after the first check window (messaging.py)
CHANNEL_RESEND_KEY = 'channel_resend_settings'
CHANNEL_RESEND_DEFAULTS = {'enabled': True, 'delay': 10}
CHANNEL_RESEND_MAX_DELAY = 120
CONTACTS = {
    'manual_approval': MANUAL_ADD,
    'auto_ignore_new_adverts': 'auto_ignore_new_adverts',
}


def dm_retry(db) -> Dict:
    """The stored values over the defaults, as 2.x serves them."""
    return {**DM_RETRY_DEFAULTS, **db.get_setting_json(DM_RETRY_KEY, {})}


def channel_resend(db) -> Dict:
    """The stored values over the defaults; a value of the wrong type reads
    as the default."""
    stored = db.get_setting_json(CHANNEL_RESEND_KEY, {}) if db else {}
    stored = stored if isinstance(stored, dict) else {}
    enabled, delay = stored.get('enabled'), stored.get('delay')
    return {
        'enabled': enabled if isinstance(enabled, bool) else CHANNEL_RESEND_DEFAULTS['enabled'],
        'delay': delay if isinstance(delay, int) and not isinstance(delay, bool)
        and 1 <= delay <= CHANNEL_RESEND_MAX_DELAY else CHANNEL_RESEND_DEFAULTS['delay'],
    }


def _group(body: Dict, name: str, known) -> Dict:
    group = body.get(name, {})
    if not isinstance(group, dict):
        raise ValueError(f'{name} must be an object')
    for field in group:
        if field not in known:
            raise ValueError(f'unknown setting {name}.{field[:80]}')
    return group


class SettingsService:

    def __init__(self, radio, db: Callable):
        self._radio = radio     # DeviceManager
        self._db = db           # callable -> Database

    def get(self) -> Dict:
        """Stored values; nothing is asked of the radio."""
        db = self._db()
        stored = db.get_setting_json(DM_RETRY_KEY, {})
        stored = stored if isinstance(stored, dict) else {}
        retry = {}
        for name, default in DM_RETRY_DEFAULTS.items():
            value = stored.get(name)
            usable = isinstance(value, int) and not isinstance(value, bool) and value >= 0
            retry[name] = value if usable else default
        return {'dm_retry': retry,
                'contacts': {name: bool(db.get_setting_json(key, False))
                             for name, key in CONTACTS.items()},
                'channel_resend': channel_resend(db)}

    @staticmethod
    def check(body) -> Dict:
        """``body`` as {'dm_retry': {...}, 'contacts': {...}}, what is in it
        only; ValueError when any of it is not right."""
        if not isinstance(body, dict):
            raise ValueError('The body must be a JSON object')
        for name in body:
            if name not in ('dm_retry', 'contacts', 'channel_resend'):
                raise ValueError(f'unknown group {name[:80]}')
        retry = _group(body, 'dm_retry', DM_RETRY_DEFAULTS)
        for name, value in retry.items():
            if isinstance(value, bool) or not isinstance(value, int) \
                    or not 0 <= value <= DM_RETRY_MAX[name]:
                raise ValueError(f'dm_retry.{name} must be an integer from 0 to '
                                 f'{DM_RETRY_MAX[name]}')
        contacts = _group(body, 'contacts', CONTACTS)
        for name, value in contacts.items():
            if not isinstance(value, bool):
                raise ValueError(f'contacts.{name} must be a boolean')
        resend = _group(body, 'channel_resend', CHANNEL_RESEND_DEFAULTS)
        if 'enabled' in resend and not isinstance(resend['enabled'], bool):
            raise ValueError('channel_resend.enabled must be a boolean')
        if 'delay' in resend:
            value = resend['delay']
            if isinstance(value, bool) or not isinstance(value, int) \
                    or not 1 <= value <= CHANNEL_RESEND_MAX_DELAY:
                raise ValueError(f'channel_resend.delay must be an integer from 1 to '
                                 f'{CHANNEL_RESEND_MAX_DELAY}')
        if not retry and not contacts and not resend:
            raise ValueError('nothing to change: send dm_retry, contacts and/or channel_resend')
        return {'dm_retry': dict(retry), 'contacts': dict(contacts),
                'channel_resend': dict(resend)}

    def change(self, body, expect: Optional[Expected] = None) -> Dict:
        """Merge ``body`` into the settings. The radio first (manual approval):
        when it fails nothing is stored. Then all of it in one job."""
        groups = self.check(body)
        manual = groups['contacts'].get('manual_approval')
        if manual is not None:
            self._radio.device_admin.set_manual_approval(manual, expect)
        values = {CONTACTS[name]: value for name, value in groups['contacts'].items()}
        if manual is not None:
            values[MANUAL_ADD_UNKNOWN] = False
        merge = {DM_RETRY_KEY: groups['dm_retry']} if groups['dm_retry'] else {}
        if groups['channel_resend']:
            merge[CHANNEL_RESEND_KEY] = groups['channel_resend']
        db = self._db()
        if expect is None:
            db.change_settings(values, merge)
        else:
            try:
                in_database(db, expect.db_path, db.change_settings, values, merge)
            except DatabaseSwapped:
                raise RadioChanged('the radio changed meanwhile') from None
        return self.get()


# -- chat settings (revision 7) ----------------------------------------------------------
# What the web UI's Settings -> Chat stores, and /api/v1/settings/chat serves to
# every signed-in caller: a client quotes and shows routes as the web UI does.

CHAT_KEY = 'chat_settings'
CHAT_DEFAULTS = {
    'quote_max_bytes': 20,              # max UTF-8 bytes of a shortened quote
    'path_popup_timeout_sec': 8,        # the route popup closes after this (channel + DM)
    'path_popup_no_autoclose': False,   # True: the route popup stays until a click outside
}
CHAT_BOOL_KEYS = frozenset({'path_popup_no_autoclose'})
CHAT_MAX = {'quote_max_bytes': 1000, 'path_popup_timeout_sec': 60}


def chat_settings(db) -> Dict:
    """The stored values over the defaults; a stored value of the wrong type
    reads as the default."""
    stored = db.get_setting_json(CHAT_KEY, {}) if db else {}
    stored = stored if isinstance(stored, dict) else {}
    out = {}
    for name, default in CHAT_DEFAULTS.items():
        value = stored.get(name)
        if name in CHAT_BOOL_KEYS:
            out[name] = value if isinstance(value, bool) else default
        else:
            usable = isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 1
            out[name] = int(value) if usable else default
    return out


def check_chat(body, strict: bool = True) -> Dict:
    """The chat settings in ``body`` (only those), checked; ValueError naming
    the first bad one. ``strict`` (/api/v1): integers only, unknown keys and
    the 2.x route's open-ended numbers refused. 2.x ignores unknown keys and
    takes any number from 1 (path popup at most 60 s), as it always did."""
    if not isinstance(body, dict):
        raise ValueError('The body must be a JSON object')
    if strict:
        for name in body:
            if name not in CHAT_DEFAULTS:
                raise ValueError(f'unknown setting {str(name)[:80]}')
    out = {}
    for name in CHAT_DEFAULTS:
        if name not in body:
            continue
        value = body[name]
        if name in CHAT_BOOL_KEYS:
            if not isinstance(value, bool):
                raise ValueError(f'Invalid value for {name}')
            out[name] = value
            continue
        number = (int,) if strict else (int, float)
        if isinstance(value, bool) or not isinstance(value, number) or value < 1:
            raise ValueError(f'Invalid value for {name}')
        top = CHAT_MAX[name] if strict else CHAT_MAX.get(name) if name == 'path_popup_timeout_sec' \
            else None
        if top is not None and value > top:
            raise ValueError(f'Invalid value for {name}' if not strict
                             else f'{name} must be an integer from 1 to {top}')
        out[name] = int(value)
    if not out:
        raise ValueError('nothing to change: send ' + ', '.join(CHAT_DEFAULTS)
                         if strict else 'No valid settings provided')
    return out


def change_chat(db, values: Dict) -> Dict:
    """Merge checked ``values`` into the stored chat settings (2.x replaced
    them, so a partial change reset the others); returns them all."""
    stored = db.get_setting_json(CHAT_KEY, {})
    stored = stored if isinstance(stored, dict) else {}
    db.set_setting_json(CHAT_KEY, {**stored, **values})
    return chat_settings(db)
