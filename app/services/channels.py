"""Channel slots: list, create, join, remove (stage 3, R9; G2 for /api/v1).

Moved from app/meshcore/cli.py. ``list``/``create``/``join``/``remove`` are
the 2.x forms: the device commands are on the facade and answer 2.x dicts.
``add``/``delete``/``share`` are the /api/v1 forms: channels by their stable
id, typed errors, and the radio's reply checked.

A channel write is read back: a reply of the radio names no command, so an OK
or an error may be another command's, and a reply may be lost. The slot itself
tells what happened; without it the reply decides.

The scan at connect (app/services/messaging.py) writes what it reads to the
same rows. /api/v1 writes wait a little for its end (RadioStarting); they and the
others announce themselves (``note_write``), so the scan drops what it read before
them, also of a write that began before the scan.

The channel key is in no event, log or error text; ``share`` alone returns it.
"""
import logging
import re
import secrets
import threading
import unicodedata
from concurrent.futures import TimeoutError as FuturesTimeoutError
from hashlib import sha256
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote

from app.domain.ids import channel_id as make_channel_id
from app.radio.commands import (NotConnected, RadioError, RadioRejected, RadioTimeout,
                                _event_error_text, _event_failed, failure_kind)
from app.services.sends import (DatabaseSwapped, Expected, RadioChanged, RadioStarting, db_path,
                                in_database)

logger = logging.getLogger(__name__)

# Serialises the routes of both APIs that pick or free a slot: two creates must
# never find the same free slot or miss each other's channel. The console's
# set_channel / remove_channel and the scan at connect do not take it. Taken
# before the send lock (DeviceManager._send_lock), never while holding it.
write_lock = threading.RLock()

_generation = 0

MAX_NAME_BYTES = 31              # the firmware keeps 31 bytes and a NUL
READ_TIMEOUT = 3
WRITE_TIMEOUT = 10
SCAN_WAIT = 3.0                  # for the scan of a connection, before RadioStarting
MAX_FAILED_READS = 3             # 2.x create: a dead link, stop asking slot after slot
ERR_NOT_FOUND = 2                # the firmware's answer about a slot it does not have

_KEY = re.compile(r'[0-9a-f]{32}')
_GENERATED_KEY_NAME = re.compile(r'[a-zA-Z0-9_\-]+')     # as 2.x create
# What encodeURIComponent leaves alone: the share cards of the web UI
_URI_SAFE = "-_.!~*'()"


class ChannelExists(Exception):
    """The radio has this channel already; ``channel_id`` names it."""

    def __init__(self, channel_id: Optional[str]):
        super().__init__('this channel is on the radio already')
        self.channel_id = channel_id


class ChannelChanged(Exception):
    """The radio holds another channel in that slot."""


class NoFreeSlot(Exception):
    """Every channel slot of the radio is taken."""


class ProtectedChannel(Exception):
    """Slot 0 (Public) cannot be removed."""


class SlotsUnreadable(Exception):
    """2.x join: no free slot was found, but not every slot could be read."""


class KeyUnknown(Exception):
    """The server does not know the key of this channel."""


def generation() -> int:
    """Grows with every channel change made here (the 2.x list cache asks)."""
    return _generation


def _changed() -> None:
    global _generation
    with write_lock:
        _generation += 1


def check_name(value) -> str:
    """A name the firmware stores as it is, or ValueError."""
    if not isinstance(value, str):
        raise ValueError('name must be a string')
    name = value.strip()
    if not name or name == '#':
        raise ValueError('name must not be empty')
    if any(unicodedata.category(c) in ('Cc', 'Cs') for c in name):
        raise ValueError('name must not contain control characters')
    if len(name.encode('utf-8')) > MAX_NAME_BYTES:
        raise ValueError(f'name must be at most {MAX_NAME_BYTES} bytes of UTF-8')
    return name


def check_key(value) -> Optional[bytes]:
    """The 16-byte key of 32 hex characters (the firmware takes 128-bit keys
    only), None when there is none, or ValueError."""
    if value is None or value == '':
        return None
    if not isinstance(value, str) or not _KEY.fullmatch(value.strip().lower()):
        raise ValueError('key must be 32 hex characters')
    key = bytes.fromhex(value.strip())
    if not any(key):
        # A slot with a null key catches every foreign packet sent with one
        raise ValueError('an all-zero channel key is not allowed')
    return key


def hashtag_key(name: str) -> bytes:
    """The key of a #channel: SHA-256 of its name, # included, 16 bytes."""
    return sha256(name.encode('utf-8')).digest()[:16]


def share_uri(name: str, key: str, region: Optional[str]) -> str:
    """The share card URI of the web UI (static/js/share-tokens.js)."""
    uri = f'meshcore://channel/add?name={quote(name, safe=_URI_SAFE)}&secret={key}'
    if region:
        uri += f'&region_scope={quote(region, safe=_URI_SAFE)}'
    return uri


def _checked(event):
    """``event`` when it is a success; a refusal only when the radio sent one."""
    if not _event_failed(event):
        return event
    text = _event_error_text(event) if event is not None else 'no reply'
    if event is None or failure_kind(event) == 'timeout':
        raise RadioTimeout(text)
    raise RadioRejected(text, (getattr(event, 'payload', None) or {}).get('error_code'))


class ChannelsService:

    def __init__(self, radio, db):
        self._radio = radio
        self._db = db   # callable -> Database

    def list(self) -> List[Dict]:
        """Configured channels from the local cache, by slot.

        The channels table is kept in step with the device by
        _load_channel_secrets() on connect, set_channel()/remove_channel() and
        the per-send refresh. Iterating device slots here used to cost 40 USB
        round-trips per /api/channels hit and returned only "Public" when the
        firmware stalled mid-iteration. The DB is the authoritative cache.
        """
        channels = [
            {'index': row['idx'], 'name': row['name'] or '', 'key': row['secret'] or ''}
            for row in self._db().get_channels()
            if row.get('name')
        ]
        channels.sort(key=lambda c: c['index'])
        return channels

    # -- 2.x ---------------------------------------------------------------

    def create(self, name: str) -> Tuple[bool, str]:
        """Create a channel in the first free slot (1+; slot 0 is Public)."""
        dm = self._radio
        failed = unread = 0
        with write_lock:
            for idx in range(1, dm._max_channels):
                info = dm.get_channel_info(idx)
                if info is None:
                    # A failed read says nothing about the slot: never free
                    unread += 1
                    failed += 1
                    if failed >= MAX_FAILED_READS:
                        break
                    continue
                failed = 0
                if not info.get('name'):
                    result = dm.set_channel(idx, name)
                    if result['success']:
                        _changed()
                        return True, f"Channel '{name}' created at slot {idx}"
                    return False, result.get('error', 'Failed')
        if unread:
            return False, 'Could not read the channel slots of the device'
        return False, "No free channel slots available"

    def free_slot(self, used) -> Optional[int]:
        """2.x join: the lowest slot not in ``used`` that the radio itself
        reports as empty, None when there is none. A channel found in one is
        stored; a slot that cannot be read is not free (SlotsUnreadable when it
        might have been). Call under write_lock.
        Without a radio the first slot: the join fails on it."""
        dm = self._radio
        failed = unread = 0
        for idx in range(1, min(dm._max_channels, 41)):
            if idx in used:
                continue
            if not dm.is_connected:
                return idx
            info = dm.get_channel_info(idx)
            if info is None:
                unread += 1
                failed += 1
                if failed >= MAX_FAILED_READS:
                    break
                continue
            failed = 0
            if not info.get('name'):
                return idx
            key = info.get('secret') or ''
            key = key if _KEY.fullmatch(key) and any(bytes.fromhex(key)) else ''
            self._db().upsert_channel(idx, info['name'], key or None)
            if key:
                dm._channel_secrets[idx] = key
            _changed()
        if unread:
            raise SlotsUnreadable('Could not read the channel slots of the device')
        return None

    def join(self, index: int, name: str, key: Optional[str] = None) -> Dict:
        secret = bytes.fromhex(key) if key else None
        with write_lock:
            result = self._radio.set_channel(index, name, secret)
            _changed()
        return result

    def remove(self, index: int) -> Dict:
        """Remove the channel and its history (one database job)."""
        if index == 0:
            return {'success': False, 'error': "Cannot remove Public channel (channel 0)"}
        with write_lock:
            result = self._radio.remove_channel(index, history=True)
            _changed()
        return result

    # -- /api/v1 (G2) --------------------------------------------------------

    def add(self, name, key=None, region=None, expect: Optional[Expected] = None) -> str:
        """Put a channel on the radio, in a slot of the server's choice; its id.

        Without a key a #name gets its own (hashtag) key, any other name a
        random one. ValueError for a bad name, key or region, ChannelExists,
        NoFreeSlot, NotConnected, RadioTimeout, RadioRejected, RadioChanged.
        """
        name, secret = check_name(name), check_key(key)
        by_name = False
        if name.startswith('#'):
            if secret is not None and secret != hashtag_key(name):
                raise ValueError('the key of a #channel comes from its name: leave it out')
            secret = hashtag_key(name)
        elif secret is None:
            if not _GENERATED_KEY_NAME.fullmatch(name):
                raise ValueError('without a key the name may only contain letters, numbers, _ and -')
            secret, by_name = secrets.token_bytes(16), True
        db = self._db()
        region_id = self.region_id(region)
        key_hex = secret.hex()
        cid = make_channel_id(key_hex, name)
        with write_lock:
            self._refuse_known(db, name, key_hex, cid, by_name)
            mc = self._connection()
            slot = self._free_slot(db, mc, expect,
                                   lambda: self._refuse_known(db, name, key_hex, cid, by_name))
            with self._radio._send_lock:
                self._same(expect, mc, db)
                note = self._radio.messaging.note_write
                note(slot)
                self._write(mc, slot, name, secret)
                note(slot)
                self._store(expect, db, db.add_channel, slot, name, key_hex, region_id)
                self._radio._channel_secrets[slot] = key_hex
            _changed()
        return cid

    def delete(self, channel_id: str, expect: Optional[Expected] = None) -> None:
        """Take a channel off the radio and delete its history.

        Of a channel in two slots the highest goes; channel and history stay.
        The slot is read first: another channel in it raises ChannelChanged
        (the row here follows the radio, nothing is deleted), RadioTimeout
        when it cannot be told. An empty slot needs no command.
        """
        db = self._db()
        with write_lock:
            row = max((c for c in db.get_channels() if c.get('channel_id') == channel_id),
                      key=lambda c: c['idx'], default=None)
            if row is None:
                raise LookupError(f'No channel {channel_id}')
            slot = row['idx']
            if slot == 0:
                raise ProtectedChannel('the Public channel (slot 0) cannot be removed')
            mc = self._connection()
            messaging = self._radio.messaging
            with self._radio._send_lock:
                self._same(expect, mc, db, slot)
                name, key = self._read_slot(mc, slot) or ('', '')
                if name and not self._is(row, name, key):
                    messaging.note_write(slot)
                    self._store(expect, db, self._replace, db, slot, name, key)
                    _changed()
                    raise ChannelChanged('the radio has another channel in that slot now: '
                                         'nothing was deleted')
                if name:
                    self._same(expect, mc, db, slot)
                    messaging.note_write(slot)
                    self._write(mc, slot, '', None)
                messaging.note_write(slot)
                self._store(expect, db, db.delete_channel_and_messages, slot)
                self._radio._channel_secrets.pop(slot, None)
            _changed()

    @staticmethod
    def _is(row: Dict, name: str, key: str) -> bool:
        """The channel of ``row`` is the one the radio reports: its key tells,
        its name when either side knows no key."""
        secret = (row.get('secret') or '').lower()
        return key == secret if key and secret else name == row.get('name')

    def _replace(self, db, slot: int, name: str, key: str) -> None:
        """On the writer thread: the row follows the radio; messages stay."""
        if not key:
            db.delete_channel(slot)         # an upsert would keep the old key
        db.upsert_channel(slot, name, key or None)
        if key:
            self._radio._channel_secrets[slot] = key
        else:
            self._radio._channel_secrets.pop(slot, None)

    def share(self, channel_id: str) -> Dict:
        """{'name', 'key', 'uri', 'region'}: owners only, never stored anywhere."""
        db = self._db()
        row = next((c for c in db.get_channels() if c.get('channel_id') == channel_id), None)
        if row is None:
            raise LookupError(f'No channel {channel_id}')
        key = (row.get('secret') or '').lower()
        if not _KEY.fullmatch(key):
            raise KeyUnknown('the server does not know the key of this channel')
        region = (db.get_channel_scope(row['idx']) or {}).get('name') or None
        name = row.get('name') or ''
        return {'name': name, 'key': key, 'uri': share_uri(name, key, region), 'region': region}

    def region_id(self, region) -> Optional[int]:
        """Id of a region by name; None or '' is no region."""
        if region is None or region == '':
            return None
        row = self._db().get_region_by_name(region) if isinstance(region, str) else None
        if row is None:
            raise ValueError('region must be the name of an existing region, or null')
        return row['id']

    # -- the radio -------------------------------------------------------------

    def _connection(self):
        mc = self._radio.mc
        if mc is None or not self._radio.is_connected:
            raise NotConnected('the radio is not connected')
        self._scanned(SCAN_WAIT)
        return mc

    def _scanned(self, wait: float = 0) -> None:
        if not self._radio.messaging.scan_over(wait):
            raise RadioStarting('the radio is starting: its channels are being read, try again')

    def _same(self, expect: Optional[Expected], mc, db, slot: Optional[int] = None) -> None:
        """Raise when the radio, its database or the channel is another one
        than the request saw."""
        self._scanned()                 # a reconnect meanwhile
        refused = expect.refusal(self._radio, mc, db, slot) if expect is not None else None
        if refused is None:
            return
        if refused['error_kind'] == 'not_connected':
            raise NotConnected('the radio is not connected')
        raise RadioChanged('the radio or the channel changed meanwhile: nothing was changed')

    @staticmethod
    def _store(expect: Optional[Expected], db, fn, *args):
        """A write, in the database the request saw or not at all. (The radio
        was swapped while it answered: the next connect to the one written to
        reads its channels.)"""
        try:
            return in_database(db, db_path(db) if expect is None else expect.db_path, fn, *args)
        except DatabaseSwapped as e:
            raise RadioChanged('the radio changed while it was written to') from e

    @staticmethod
    def _refuse_known(db, name: str, key_hex: str, cid: str, by_name: bool) -> None:
        """ChannelExists for the same key; for a key made up here also for the
        same name (as in 2.x): a repeat after a lost answer adds no second one."""
        nameless_key = make_channel_id(None, name)
        for row in db.get_channels():
            if not row.get('name'):
                continue
            if (row.get('channel_id') in (cid, nameless_key)
                    or (row.get('secret') or '').lower() == key_hex
                    or by_name and row['name'].strip().lower() == name.lower()):
                raise ChannelExists(row.get('channel_id'))

    def _free_slot(self, db, mc, expect, refuse_known) -> int:
        """The lowest slot the radio itself reports as empty. A channel found
        in a slot the database holds empty is stored (and may be the one asked
        for). A slot that cannot be read is neither free nor skipped: it may
        hold the channel asked for, after a lost answer."""
        taken = {c['idx'] for c in db.get_channels() if c.get('name')}
        for slot in range(1, self._radio._max_channels):
            if slot in taken:
                continue
            found = self._read_slot(mc, slot)
            if found is None:
                continue                    # no such slot on this radio
            name, key = found
            if not name:
                return slot
            self._same(expect, mc, db)
            self._store(expect, db, db.upsert_channel, slot, name, key or None)
            if key:
                self._radio._channel_secrets[slot] = key
            _changed()
            refuse_known()
        raise NoFreeSlot('the radio has no free channel slot')

    def _execute(self, coro, timeout: float):
        try:
            return _checked(self._radio.execute(coro, timeout=timeout))
        except RadioError:
            raise
        except FuturesTimeoutError:
            raise RadioTimeout('no answer from the radio', timeout=timeout) from None

    def _read_slot(self, mc, slot: int) -> Optional[Tuple[str, str]]:
        """(name, key hex) of a slot, None when the radio does not have it: it
        said so (not found) to two reads in a row, as one error may be another
        command's. RadioTimeout when neither can be told."""
        missing = 0
        for _ in range(2):
            try:
                return self._read(mc, slot)
            except NotConnected:
                raise
            except RadioError as e:
                missing += getattr(e, 'code', None) == ERR_NOT_FOUND
        if missing == 2:
            return None
        raise RadioTimeout(f'channel slot {slot} could not be read')

    def _read(self, mc, slot: int) -> Tuple[str, str]:
        """(name, key hex) of a slot; ('', ...) when empty."""
        event = self._execute(mc.commands.get_channel(slot), READ_TIMEOUT)
        data = getattr(event, 'payload', None) or {}
        name = data.get('channel_name')
        # A late reply to an earlier question is about another slot
        if not isinstance(name, str) or data.get('channel_idx') != slot:
            raise RadioTimeout(f'no answer about channel slot {slot}')
        key = data.get('channel_secret') or b''
        key = key.hex() if isinstance(key, (bytes, bytearray)) else str(key).lower()
        if not _KEY.fullmatch(key) or key == '0' * 32:
            key = ''
        return name.strip('\x00').strip(), key

    def _write(self, mc, slot: int, name: str, secret: Optional[bytes]) -> None:
        """Set (or with no name clear) a slot and make sure that it happened."""
        failure = None
        try:
            self._execute(mc.commands.set_channel(slot, name, secret), WRITE_TIMEOUT)
        except NotConnected:
            raise
        except RadioError as e:
            failure = e
        try:
            now_name, now_key = self._read(mc, slot)
        except RadioError as e:
            logger.debug('Channel slot %d could not be read back: %s', slot, e)
            if failure is not None:
                raise failure
            return
        done = now_name and now_key == secret.hex() if name else not now_name
        if done:
            return
        raise failure or RadioRejected('the radio did not store the change')
