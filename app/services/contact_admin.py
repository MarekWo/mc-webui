"""Contacts, their device path and their saved paths as /api/v1 changes them (G4).

Flask-free. Typed errors, the radio's replies checked, and every change of the
radio made only on the radio and in the database the request saw (``Expected``).

A contact write is read back, as a channel's (app/services/channels.py): a
reply of the radio names no command, so an OK or an error may be another
command's, and a reply may be lost. The contact itself tells what happened;
where it cannot be read the reply decides.

Order of a change that needs the radio and the database: the radio first, then
what is stored here, so an error means that nothing was stored. Only the
switches of a contact go the other way (``set_state``): blocking must take
effect without the radio.

The 2.x forms are in contacts.py and paths.py.
"""
import logging
import sqlite3
import threading
import time
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
from typing import Callable, Dict, List, Optional

from app.domain.contacts import (CONTACT_FLAG_REMOTE_CLI, check_contact_path, contact_card,
                                 contact_uri, _device_contact_record, parse_advert_blob,
                                 parse_meshcore_uri, short_name)
from app.radio.commands import NotConnected, RadioError, RadioRejected, RadioTimeout
from app.services.channels import ProtectedChannel, _checked, check_name
from app.services.conversations import is_public_key
from app.services.sends import (DatabaseSwapped, Expected, RadioChanged, db_path, in_database,
                                live_radio)

logger = logging.getLogger(__name__)

# Serialises the contact writes of /api/v1. Taken before the send lock.
write_lock = threading.RLock()

ERR_NOT_FOUND = 2
ERR_TABLE_FULL = 3
READ_TIMEOUT = 5
WRITE_TIMEOUT = 10
MAX_SAVED_PATHS = 50
MAX_LABEL = 50
MAX_URI = 1000
MAX_PENDING = 500
MAX_BATCH = 100
MAX_NAME = 64                # characters of a blocked sender name
MAX_LISTED_NAME = 1000       # 2.x had no limit
MAX_ID = 2 ** 63 - 1
TYPES = (1, 2, 3, 4)
SCOPES = ('device', 'cache', 'all')


class ContactExists(Exception):
    """The contact is already where it should go."""


class ContactsFull(Exception):
    """The radio holds as many contacts as it can."""


class OwnKey(Exception):
    """The key is the radio's own."""


class ContactHidden(Exception):
    """An ignored or blocked contact is not put on the radio."""


class ProtectedContact(ProtectedChannel):
    """A protected contact is not removed, ignored or blocked."""


class NotOnDevice(Exception):
    """The contact is not on the radio."""


class OnDevice(Exception):
    """The contact is on the radio."""


class DuplicatePath(Exception):
    """The contact has this saved path."""


class TooManyPaths(Exception):
    """The contact has as many saved paths as it may."""


class FlagsStored(Exception):
    """The switches are stored, but the radio still has the contact; ``cause``."""

    def __init__(self, cause: BaseException):
        super().__init__(str(cause))
        self.cause = cause


# -- checks of what a client sends --------------------------------------------------

def check_key(value) -> str:
    key = value.strip().lower() if isinstance(value, str) else ''
    if not is_public_key(key):
        raise ValueError('public_key must be 64 hex characters')
    return key


def check_keys(value) -> List[str]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_BATCH:
        raise ValueError(f'public_keys must be a list of 1 to {MAX_BATCH} public keys')
    keys = []
    for item in value:
        key = check_key(item)
        if key not in keys:
            keys.append(key)
    return keys


def check_blocked_name(value) -> str:
    name = value.strip() if isinstance(value, str) else ''
    if not name or len(name) > MAX_NAME or '\x00' in name:
        raise ValueError(f'name must be 1 to {MAX_NAME} characters')
    name.encode('utf-8')                 # a lone surrogate is a ValueError
    return name


def check_listed_name(value) -> str:
    """A name to take off the block list: as it is listed, whatever it is."""
    if not isinstance(value, str) or not value or len(value) > MAX_LISTED_NAME:
        raise ValueError(f'name must be 1 to {MAX_LISTED_NAME} characters')
    value.encode('utf-8')
    return value


def _label(value) -> str:
    label = '' if value is None else value.strip() if isinstance(value, str) else None
    if label is None or len(label) > MAX_LABEL:
        raise ValueError(f'label must be a string of at most {MAX_LABEL} characters')
    label.encode('utf-8')
    return label


def _int_in(value, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f'{name} must be an integer from {low} to {high}')
    return value


def contact_from(fields: dict) -> Dict:
    """The contact record a POST /contacts describes; ``path`` in it only when
    the body has one. ValueError."""
    uri = fields.get('uri')
    if uri is not None and uri != '':
        if any(fields.get(k) is not None for k in
               ('public_key', 'name', 'type', 'flags', 'path', 'hash_size')):
            raise ValueError('send either uri or the fields of the contact')
        if not isinstance(uri, str) or len(uri) > MAX_URI:
            raise ValueError(f'uri must be a string of at most {MAX_URI} characters')
        uri = uri.strip()
        parsed = parse_meshcore_uri(uri)
        if parsed is not None:
            return {'public_key': check_key(parsed['public_key']),
                    'adv_name': check_name(parsed['name']), 'type': parsed['type']}
        return parse_advert_blob(uri)
    record = {'public_key': check_key(fields.get('public_key')),
              'adv_name': check_name(fields.get('name')),
              'type': _int_in(fields.get('type', 1), 'type', 1, 4)}
    if fields.get('flags') is not None:
        record['flags'] = _int_in(fields['flags'], 'flags', 0, 255)
    if fields.get('path') is not None:
        path, size = check_contact_path(fields['path'], fields.get('hash_size'), empty=True)
        record.update(out_path=path, out_path_len=len(path) // (2 * size),
                      out_path_hash_mode=size - 1)
    elif fields.get('hash_size') is not None:
        raise ValueError('hash_size needs a path')
    return record


class ContactAdmin:

    def __init__(self, radio, db):
        self._radio = radio
        self._db = db   # callable -> Database

    # -- where contacts are ---------------------------------------------------

    @property
    def _mc(self):
        return getattr(self._radio, 'mc', None)

    def live_keys(self) -> Optional[set]:
        """Keys on the radio as the library lists them; None when it has no list."""
        contacts = getattr(self._mc, 'contacts', None)
        return {k.lower() for k in list(contacts)} if contacts else None

    def pending_keys(self) -> set:
        """Keys heard and not on the radio, waiting for the owner; the ignored
        and blocked ones are left out (dto and list alike)."""
        pending = getattr(self._mc, 'pending_contacts', None)
        if not pending or not getattr(self._radio, 'is_connected', False):
            return set()
        db = self._db()
        keys = {k.lower() for k in list(pending)}
        keys = keys - (self.live_keys() or set()) - db.get_ignored_keys() - db.get_blocked_keys()
        contacts = getattr(self._radio, 'contacts', None)
        if keys and contacts is not None:
            contacts.listed = True      # an emptied list is worth an event (pending_reset)
        return keys

    @staticmethod
    def is_on_device(row: Dict, live: Optional[set], pending: set) -> bool:
        key = row['public_key']
        if live is not None:
            return key in live
        return row.get('source') == 'device' and key not in pending

    def _on_device(self, key: str, row: Optional[Dict]) -> bool:
        return self.is_on_device(row or {'public_key': key}, self.live_keys(), self.pending_keys())

    def _on_radio(self, key: str, row: Optional[Dict], expect: Expected,
                  unsure: Optional[Dict] = None) -> Optional[Dict]:
        """The contact as the radio itself holds it, None when it has none
        (said twice: one error may be another command's). The list in memory
        is only as new as the last look at the radio; it decides ({} for a
        contact on it) without a radio or when that cannot be asked (then
        ``unsure`` when given). Call under write_lock."""
        known = {} if self._on_device(key, row) else None
        if not getattr(self._radio, 'is_connected', False):
            return known
        mc = self._connection()
        self._same(expect, mc, self._db())
        try:
            found = self._read(mc, key) or self._read(mc, key)
        except RadioTimeout as e:
            logger.debug('Contact %s: %s', key[:12], e)
            return known if unsure is None else unsure
        if found is not None and key not in (self.live_keys() or ()):
            self._learn(mc, key, found, expect)
        return found

    def _learn(self, mc, key: str, found: Dict, expect: Expected) -> None:
        """Another app put it on the radio."""
        record = _device_contact_record({**found, 'public_key': key})
        db = self._db()
        self._store(db, expect, db.upsert_contact, key, record['adv_name'], heard=False, type=record['type'],
                    flags=record['flags'], out_path=record['out_path'],
                    out_path_len=record['out_path_len'], adv_lat=record['adv_lat'],
                    adv_lon=record['adv_lon'], last_advert=_stamp(record), source='device')

        def merge():
            if mc.contacts is not None:
                mc.contacts[key] = record
        self._remember(merge)
        self._drop_pending(key)
        self._radio_contacts_changed()

    def _refuse_own(self, key: str) -> None:
        stored = (self._db().get_device_info() or {}).get('public_key') or ''
        if key in (live_radio(self._radio), stored.lower()):
            raise OwnKey('this is the public key of the radio itself')

    def _row(self, key: str) -> Dict:
        row = self._db().get_contact(key)
        if row is None:
            raise LookupError(f'No contact {key}')
        return row

    # -- the switches ------------------------------------------------------------

    def set_state(self, key: str, expect: Optional[Expected] = None, **state) -> None:
        """protected, ignored, blocked, no_auto_flood (None = unchanged).

        All switches are stored first, in one transaction. A contact that is
        now ignored or blocked is then taken off the radio, as in 2.x; when
        that fails the switches stay and FlagsStored carries the failure, so
        the same request again finishes it.
        """
        row = self._row(key)
        hide = bool(state.get('ignored') or state.get('blocked'))
        if state.get('ignored') and state.get('blocked'):
            raise ValueError('a contact is either ignored or blocked')
        protected = state.get('protected')
        if hide and (row.get('is_protected') if protected is None else protected):
            raise ProtectedContact('a protected contact cannot be ignored or blocked')
        expect = self._expect(expect)
        db = self._db()
        self._store(db, expect, db.set_contact_state, key, **state)
        self._radio_contacts_changed()
        if not hide:
            return
        try:
            # After a push or an approval under way: those look at the
            # switches under the same lock
            with write_lock:
                if self._on_radio(key, row, expect) is not None or self._on_device(key, row):
                    self.remove_from_device(key, expect)
        except (RadioError, RadioChanged) as e:
            raise FlagsStored(e) from e

    # -- adding and removing --------------------------------------------------------

    def add(self, fields: dict, target='device', expect: Optional[Expected] = None) -> str:
        """Add a contact to the radio or to the cache; its key."""
        if target not in ('device', 'cache'):
            raise ValueError('target must be device or cache')
        record = contact_from(fields)
        key = record['public_key']
        self._refuse_own(key)
        expect = self._expect(expect)
        with write_lock:
            db = self._db()
            row = db.get_contact(key)
            if target == 'cache':
                if any(k in record for k in ('flags', 'out_path')):
                    raise ValueError('flags and path need target device')
                if row is not None:
                    raise ContactExists('the contact is known already')
                self._store(db, expect, db.upsert_contact, key, record['adv_name'], heard=False,
                            type=record['type'], adv_lat=record.get('adv_lat'),
                            adv_lon=record.get('adv_lon'), last_advert=_stamp(record),
                            source='manual')
                self._radio_contacts_changed()
                return key
            if self._on_radio(key, row, expect) is not None:
                raise ContactExists('the contact is on the radio already')
            self._add_to_device(record, expect)
        return key

    def push(self, key: str, expect: Optional[Expected] = None) -> None:
        """Put a cached contact on the radio; nothing to do when it is there."""
        self._refuse_own(key)
        expect = self._expect(expect)
        with write_lock:
            row = self._row(key)
            db = self._db()
            if db.is_contact_blocked(key) or db.is_contact_ignored(key):
                raise ContactHidden('the contact is blocked or ignored')
            if self._on_radio(key, row, expect) is not None:
                return
            name = short_name(row.get('name') or '')
            if not name:
                raise ValueError('a contact without a name cannot go on the radio')
            # Without its earlier flags, as 2.x: they are permissions
            record = {'public_key': key, 'adv_name': name, 'type': row.get('type') or 1,
                      'adv_lat': row.get('adv_lat'), 'adv_lon': row.get('adv_lon'),
                      'last_advert': row.get('last_advert')}
            self._add_to_device(record, expect)

    def move_to_cache(self, key: str, expect: Optional[Expected] = None) -> None:
        self.delete(key, 'device', expect)

    def delete(self, key: str, scope: str, expect: Optional[Expected] = None) -> None:
        """device: off the radio, kept in the cache; cache: forget a contact
        that is not on the radio; all: both. The radio first: after an error
        nothing is forgotten here. all needs the radio (another app may have
        put the contact on it); without one cache goes by what is known."""
        if scope not in SCOPES:
            raise ValueError(f"scope must be one of {', '.join(SCOPES)}")
        expect = self._expect(expect)
        with write_lock:
            row = self._row(key)
            if row.get('is_protected'):
                raise ProtectedContact('the contact is protected')
            if scope == 'all':
                self._connection()
            there = self._on_radio(key, row, expect, {} if scope == 'all' else None) is not None
            if there and scope == 'cache':
                raise OnDevice('the contact is on the radio')
            if there or self._on_device(key, row):
                self.remove_from_device(key, expect)
            if scope != 'device':
                db = self._db()
                self._store(db, expect, db.hard_delete_contact, key)
                self._drop_pending(key)
                self._radio_contacts_changed()

    def remove_from_device(self, key: str, expect: Expected) -> None:
        with self._radio_write(expect) as (mc, db):
            self._write(mc, key, lambda: mc.commands.remove_contact(key),
                        lambda record: record is None, gone_is_done=True)
            self._store(db, expect, db.delete_contact, key)       # source 'advert': cache only
            self._remember(lambda: (mc.contacts or {}).pop(key, None))
        self._radio_contacts_changed()

    def _add_to_device(self, record: Dict, expect: Expected) -> None:
        key = record['public_key']
        record = _device_contact_record(record)
        record['last_advert'] = min(max(record['last_advert'], 0), 0xFFFFFFFF)
        with self._radio_write(expect) as (mc, db):
            try:
                found = self._write(mc, key, lambda: mc.commands.add_contact(dict(record)),
                                    lambda record: record is not None)
            except RadioRejected as e:
                if e.code == ERR_TABLE_FULL:
                    raise ContactsFull('the radio holds as many contacts as it can') from e
                raise
            record.update(found or {})
            self._store(db, expect, db.upsert_contact, key, record['adv_name'], heard=False,
                        type=record['type'], flags=record['flags'],
                        out_path=record['out_path'], out_path_len=record['out_path_len'],
                        adv_lat=record['adv_lat'], adv_lon=record['adv_lon'],
                        last_advert=_stamp(record), source='device')
            self._store(db, expect, db.relink_orphaned_dms, key, name=record['adv_name'])

            def merge():
                if mc.contacts is not None:
                    mc.contacts[key] = {**(mc.contacts.get(key) or {}), **record}
            self._remember(merge)
        if record['flags'] & CONTACT_FLAG_REMOTE_CLI:
            logger.warning(f"Remote CLI permission GRANTED to {record['adv_name']} ({key[:12]}...)")
        self._drop_pending(key)
        self._radio_contacts_changed()

    # -- sharing ------------------------------------------------------------------------

    def share(self, key: str, expect: Optional[Expected] = None) -> None:
        """Send the contact's last advert again, to direct neighbours only."""
        row = self._row(key)
        if not self._on_device(key, row):
            raise NotOnDevice('only a contact on the radio can be shared over the air')
        with self._radio_write(self._expect(expect)) as (mc, _):
            try:
                self._execute(mc.commands.share_contact(key), WRITE_TIMEOUT)
            except RadioRejected as e:
                if e.code == ERR_NOT_FOUND:
                    raise NotOnDevice('the radio does not have this contact') from e
                raise

    def uri(self, key: str) -> Dict:
        """{'uri', 'card'}: for a QR code, and for the text of a message (the
        card of the web UI; None without a name)."""
        row = self._row(key)
        name, kind = row.get('name') or '', row.get('type') or 1
        return {'uri': contact_uri(key, name or key[:12], kind),
                'card': contact_card(key, name, kind)}

    # -- pending contacts ----------------------------------------------------------------

    def pending(self) -> List[Dict]:
        """The newest MAX_PENDING pending contacts, newest first."""
        visible = self.pending_keys()
        out = []
        for key, c in list((getattr(self._mc, 'pending_contacts', None) or {}).items()):
            if key.lower() in visible and isinstance(c, dict):
                out.append({**c, 'public_key': key.lower(),
                            'name': c.get('adv_name') or c.get('name') or '',
                            'type': c.get('type', c.get('adv_type', 0))})
        out.sort(key=lambda c: (-_number(c.get('last_advert')), c['public_key']))
        return out[:MAX_PENDING]

    def approve(self, keys: List[str], op=None, progress: Optional[Callable] = None) -> Dict:
        """Add pending contacts to the radio one by one; never raises for one
        of them: {'outcomes': [{'public_key', 'outcome'}]}. After the radio is
        full, gone or another one, the rest is not tried."""
        expect = self._expect(getattr(op, 'expect', None))
        outcomes, stop = [], None
        for n, key in enumerate(keys):
            if stop is None and op is not None:
                op.check_cancelled()
            outcome = stop
            if outcome is None:
                outcome = self._approve_one(key, expect)
                if outcome in ('contacts_full', 'not_connected', 'radio_changed'):
                    stop = outcome
            outcomes.append({'public_key': key, 'outcome': outcome})
            if progress is not None:
                progress(done=n + 1, total=len(keys), public_key=key, outcome=outcome)
        return {'outcomes': outcomes}

    def _approve_one(self, key: str, expect: Expected) -> str:
        try:
            with write_lock:
                if self._on_device(key, None):
                    return 'on_device'
                mc = self._mc
                contact = (getattr(mc, 'pending_contacts', None) or {}).get(key)
                if contact is None or key not in self.pending_keys():
                    return 'not_pending'
                name = short_name(contact.get('adv_name') or contact.get('name') or '')
                # Flags are permissions: a new contact has none, whatever it says
                self._add_to_device({**contact, 'public_key': key, 'adv_name': name,
                                     'flags': 0}, expect)
            return 'approved'
        except ContactsFull:
            return 'contacts_full'
        except NotConnected:
            return 'not_connected'
        except RadioChanged:
            return 'radio_changed'
        except RadioTimeout:
            return 'radio_timeout'
        except RadioRejected:
            return 'radio_rejected'
        except Exception as e:
            logger.error(f"Approving {key[:12]} failed: {e}")
            return 'failed'

    def reject(self, keys: List[str], expect: Optional[Expected] = None) -> Dict:
        """Take contacts off the pending list; the next advert of one brings
        it back (ignore it to keep it out)."""
        mc = self._connection()
        self._same(self._expect(expect), mc, self._db())
        gone = {}

        def drop():
            for key in keys:
                gone[key] = (mc.pending_contacts or {}).pop(key, None) is not None
        self._on_loop(drop)
        self._radio.contacts.no_longer_pending([k for k in keys if gone.get(k)])
        return {'outcomes': [{'public_key': k, 'outcome': 'rejected' if gone.get(k)
                              else 'not_pending'} for k in keys]}

    def _drop_pending(self, key: str) -> None:
        mc = self._mc
        if key not in (getattr(mc, 'pending_contacts', None) or {}):
            return
        self._remember(lambda: mc.pending_contacts.pop(key, None))
        self._radio.contacts.no_longer_pending([key])

    # -- saved paths ---------------------------------------------------------------------

    def saved_paths(self, key: str) -> List[Dict]:
        self._row(key)
        return self._db().get_contact_paths(key)

    def saved_path(self, key: str, path_id) -> Dict:
        row = next((p for p in self.saved_paths(key) if p['id'] == path_id), None)
        if row is None:
            raise LookupError('No such path of this contact')
        return row

    def add_path(self, key: str, fields: dict, expect: Optional[Expected] = None) -> Dict:
        path, size = check_contact_path(fields.get('path'), fields.get('hash_size'))
        label = _label(fields.get('label'))
        primary = fields.get('primary', False)
        if not isinstance(primary, bool):
            raise ValueError('primary must be true or false')
        with write_lock:
            db = self._db()
            if len(self.saved_paths(key)) >= MAX_SAVED_PATHS:
                raise TooManyPaths(f'a contact has at most {MAX_SAVED_PATHS} saved paths')
            self._refuse_duplicate(db, key, path, size)
            path_id = self._store_path(db, expect, db.add_contact_path, key, path, size, label,
                                       primary)
        return self.saved_path(key, path_id)

    def change_path(self, key: str, path_id: int, fields: dict,
                    expect: Optional[Expected] = None) -> Dict:
        with write_lock:
            db = self._db()
            current = self.saved_path(key, path_id)
            changes = {}
            if fields.get('path') is not None or fields.get('hash_size') is not None:
                path, size = fields.get('path'), fields.get('hash_size')
                path, size = check_contact_path(
                    current['path_hex'] if path is None else path,
                    current['hash_size'] if size is None else size)
                self._refuse_duplicate(db, key, path, size, path_id)
                changes.update(path_hex=path, hash_size=size)
            if 'label' in fields:
                changes['label'] = _label(fields['label'])
            if fields.get('primary') is not None:
                if not isinstance(fields['primary'], bool):
                    raise ValueError('primary must be true or false')
                changes['is_primary'] = int(fields['primary'])
            if not changes:
                raise ValueError('nothing to change: send path, hash_size, label and/or primary')
            if not self._store_path(db, expect, db.update_contact_path, path_id,
                                    contact_pubkey=key, **changes):
                raise LookupError('No such path of this contact')
        return self.saved_path(key, path_id)

    def delete_path(self, key: str, path_id: int, expect: Optional[Expected] = None) -> None:
        self.saved_path(key, path_id)
        db = self._db()
        if not self._store(db, expect, db.delete_contact_path, path_id, contact_pubkey=key):
            raise LookupError('No such path of this contact')

    def clear_paths(self, key: str, expect: Optional[Expected] = None) -> int:
        self._row(key)
        db = self._db()
        return self._store(db, expect, db.delete_all_contact_paths, key)

    def order_paths(self, key: str, ids, expect: Optional[Expected] = None) -> List[Dict]:
        if not isinstance(ids, list) or not all(
                isinstance(i, int) and not isinstance(i, bool) for i in ids):
            raise ValueError('ids must be a list of path ids')
        with write_lock:
            if sorted(ids) != sorted(p['id'] for p in self.saved_paths(key)):
                raise ValueError('ids must name every saved path of the contact once')
            db = self._db()
            self._store(db, expect, db.reorder_contact_paths, key, ids)
        return self.saved_paths(key)

    @staticmethod
    def _refuse_duplicate(db, key, path, size, exclude=None) -> None:
        if db.find_contact_path(key, path, size, exclude_id=exclude):
            raise DuplicatePath('this path is saved for the contact already')

    def _store_path(self, db, expect, fn, *args, **kwargs):
        try:
            return self._store(db, expect, fn, *args, **kwargs)
        except sqlite3.IntegrityError as e:      # a 2.x request was faster
            raise DuplicatePath('this path is saved for the contact already') from e

    # -- the block list --------------------------------------------------------------------

    def block_name(self, name: str, blocked: bool, expect: Optional[Expected] = None) -> None:
        db = self._db()
        self._store(db, expect, db.set_name_blocked, name, blocked)

    def unblock_name(self, name: str, expect: Optional[Expected] = None) -> None:
        """As listed, else without the blanks around it."""
        listed = {n['name'] for n in self._db().get_blocked_names_list()}
        self.block_name(name if name in listed else name.strip(), False, expect)

    # -- the path on the radio --------------------------------------------------------------

    def set_path(self, key: str, path, hash_size, expect: Optional[Expected] = None) -> None:
        """'' is direct (no repeater in between)."""
        path, size = check_contact_path(path, hash_size, empty=True)
        hops = len(path) // (2 * size)

        def command(mc, record):
            return mc.commands.change_contact_path(record, path, path_hash_mode=size - 1)

        def done(record):
            return record is not None and record.get('out_path_len') == hops and (
                not hops or (record.get('out_path', '').lower() == path
                             and record.get('out_path_hash_mode') == size - 1))
        self._set_device_path(key, expect, command, done, path, hops, size - 1)

    def reset_path(self, key: str, expect: Optional[Expected] = None) -> None:
        """Back to flood."""
        self._set_device_path(
            key, expect, lambda mc, record: mc.commands.reset_path(key),
            lambda record: record is not None and record.get('out_path_len') == -1, '', -1, -1)

    def apply_path(self, key: str, path_id: int, expect: Optional[Expected] = None) -> None:
        saved = self.saved_path(key, path_id)
        self.set_path(key, saved['path_hex'], saved['hash_size'], expect)

    def _set_device_path(self, key, expect, command, done, path, hops, mode) -> None:
        row = self._row(key)
        expect = self._expect(expect)
        with write_lock:
            if not self._on_device(key, row):
                raise NotOnDevice('the contact is not on the radio')
            with self._radio_write(expect) as (mc, db):
                known = (mc.contacts or {}).get(key)
                before = dict(known or {})
                try:
                    fresh = self._read(mc, key)
                except RadioTimeout:
                    fresh = None if known is None else before
                if fresh is None:
                    raise NotOnDevice('the contact is not on the radio')
                record = _device_contact_record({**before, **fresh, 'public_key': key})
                record['adv_name'] = short_name(record['adv_name'])
                try:
                    self._write(mc, key, lambda: command(mc, record), done)
                except RadioRejected:
                    # The library changes its record before it asks the radio
                    if known is not None:
                        self._remember(lambda: known.update(
                            {k: before[k] for k in _PATH_FIELDS if k in before}))
                    raise
                if known is not None:
                    self._remember(lambda: known.update(out_path=path, out_path_len=hops,
                                                        out_path_hash_mode=mode))
                self._same_database(expect, db)
                self._radio.paths.store_device_path(key, path, hops)
        self._radio_contacts_changed()

    # -- the radio and the database it belongs to ----------------------------------------------

    def _expect(self, expect: Optional[Expected]) -> Expected:
        if expect is not None:
            return expect
        return Expected(radio=live_radio(self._radio), db_path=db_path(self._db()))

    def _connection(self):
        mc = self._mc
        if mc is None or not getattr(self._radio, 'is_connected', False):
            raise NotConnected('the radio is not connected')
        return mc

    def _same(self, expect: Expected, mc, db) -> None:
        refused = expect.refusal(self._radio, mc, db)
        if refused is None:
            return
        if refused['error_kind'] == 'not_connected':
            raise NotConnected('the radio is not connected')
        raise RadioChanged('the radio changed meanwhile: nothing was changed')

    @staticmethod
    def _same_database(expect: Expected, db) -> None:
        if db_path(db) != expect.db_path:
            raise RadioChanged('the radio changed while it was written to')

    @contextmanager
    def _radio_write(self, expect: Expected):
        with write_lock:
            mc, db = self._connection(), self._db()
            with self._radio._send_lock:
                self._same(expect, mc, db)
                yield mc, db

    def _store(self, db, expect: Optional[Expected], fn, *args, **kwargs):
        """A write, in the database the request saw or not at all."""
        try:
            return in_database(db, self._expect(expect).db_path, fn, *args, **kwargs)
        except DatabaseSwapped as e:
            raise RadioChanged('the radio changed meanwhile') from e

    def _execute(self, coro, timeout: float):
        try:
            return _checked(self._radio.execute(coro, timeout=timeout))
        except RadioError:
            raise
        except FuturesTimeoutError:
            raise RadioTimeout('no answer from the radio', timeout=timeout) from None

    def _on_loop(self, fn) -> None:
        """Change what the radio library keeps in memory, on its own thread."""
        async def run():
            fn()
        try:
            self._radio.execute(run(), timeout=READ_TIMEOUT)
        except FuturesTimeoutError:
            raise RadioTimeout('the radio loop is busy', timeout=READ_TIMEOUT) from None

    def _remember(self, fn) -> None:
        """_on_loop after the radio did the work: never fails it. The next
        contact list of the radio brings the memory in step."""
        try:
            self._on_loop(fn)
        except RadioError as e:
            logger.warning(f'Contact list in memory not updated: {e}')

    def _read(self, mc, key: str) -> Optional[Dict]:
        """The contact as the radio holds it, None when it has none; RadioTimeout
        when that cannot be told (no answer, an answer about another contact, a
        radio that cannot be asked)."""
        last = None
        for _ in range(2):
            try:
                event = self._execute(mc.commands.get_contact_by_key(bytes.fromhex(key)),
                                      READ_TIMEOUT)
            except RadioRejected as e:
                if e.code == ERR_NOT_FOUND:
                    return None
                raise RadioTimeout('the radio cannot be asked for a contact') from e
            except RadioTimeout as e:
                last = e
                continue
            data = getattr(event, 'payload', None)
            if isinstance(data, dict) and str(data.get('public_key') or '').lower() == key:
                return dict(data)
            last = RadioTimeout('no answer about this contact')
        raise last

    def _write(self, mc, key: str, command: Callable, done: Callable, *,
               gone_is_done: bool = False) -> Optional[Dict]:
        """Run a contact command and make sure that it happened; the contact
        read back, when it could be."""
        failure = None
        try:
            self._execute(command(), WRITE_TIMEOUT)
        except NotConnected:
            raise
        except RadioError as e:
            failure = e
        try:
            record = self._read(mc, key)
        except NotConnected:
            raise failure or RadioTimeout('the radio went away')
        except RadioError as e:
            logger.debug('Contact %s could not be read back: %s', key[:12], e)
            if failure is None or (gone_is_done and getattr(failure, 'code', None) == ERR_NOT_FOUND):
                return None
            raise failure
        if done(record):
            return record
        raise failure or RadioRejected('the radio did not store the change')

    def _radio_contacts_changed(self) -> None:
        publish = getattr(self._radio, '_publish', None)
        if publish is not None:
            publish('contacts.changed')         # the 2.x contact list cache


_PATH_FIELDS = ('out_path', 'out_path_len', 'out_path_hash_mode')


def _number(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _stamp(record: Dict) -> str:
    return str(int(_number(record.get('last_advert'))) or int(time.time()))
