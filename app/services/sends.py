"""One client id, one packet (docs/v3/api-v1-gaps.md J1), on the radio it was
meant for (J3). Flask-free.

A client that lost the answer of a send repeats it with the same
``client_id`` and the same text:

- the first one went through: its message again, nothing is transmitted;
- still at it: ``SendInProgress`` (409);
- the radio refused it: RadioRejected (502) again. Its replies name no
  command, so the refusal may be another command's and the packet on air;
- the radio never answered, or the server died meanwhile: RadioTimeout (504)
  again. The packet may be on air, so only the user decides to send it once
  more, with a new id;
- nothing was handed to the radio (``NotSent``): the id is free, it is sent now.

Ids are per caller (paired device, browser session, address without either)
and per radio database.

The outcome of a send whose row could not be updated is kept in this process
(``_outcomes``), so a repeat still learns it; after a restart such a row reads
as unknown.
"""

import hashlib
import logging
import re
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Optional

from app.radio.commands import NotConnected, RadioRejected, RadioTimeout

logger = logging.getLogger(__name__)

CLIENT_ID_PATTERN = '[A-Za-z0-9._:-]{1,64}'
_CLIENT_ID = re.compile(CLIENT_ID_PATTERN)
BOOT_ID = uuid.uuid4().hex

MAX_OUTCOMES = 200
IN_PROGRESS_SECONDS = 300       # a send of this process older than this counts as unknown
_monotonic = time.monotonic

_lock = threading.Lock()
# key = (database path, caller, client id)
_outcomes: 'OrderedDict[tuple, tuple]' = OrderedDict()   # -> (state or None, message)
_started: dict = {}                                      # -> process-local start time
_FREE = object()


class SendInProgress(Exception):
    """The same client_id is being sent right now."""


class ClientIdReused(Exception):
    """The client_id was used for another text or conversation."""


class MessageGone(Exception):
    """Sent before, but the message is not there (any more)."""


class RadioChanged(Exception):
    """The radio, its database or the channel is not the one the request saw."""


class RadioStarting(NotConnected):
    """Connected, but what the radio holds is still being read."""


class DatabaseSwapped(Exception):
    """The database behind the facade is another radio's file meanwhile."""


class ScopeTimeout(RadioTimeout):
    """The radio did not answer the region command that comes before a channel
    message: nothing was sent."""


class NotSent(Exception):
    """Wraps a failure after which nothing can be on air; ``cause`` is raised."""

    def __init__(self, cause: BaseException):
        super().__init__(str(cause))
        self.cause = cause


# -- the right radio (J3) ------------------------------------------------------------

def live_radio(manager) -> str:
    """Public key of the radio on the line, '' when it is not known (which
    makes it no other radio)."""
    key = getattr(manager, 'radio_key', None)
    if isinstance(key, str):
        return key
    info = getattr(manager, 'self_info', None)      # a stand-in without one
    return str(info.get('public_key') or '').lower() if isinstance(info, dict) else ''


def db_path(db) -> str:
    return str(getattr(db, 'db_path', ''))


def in_database(db, path: str, fn, *args, **kwargs):
    """Run a write as one writer job, if ``db`` is still the file ``path``
    (the file is switched on the writer thread, so it cannot change meanwhile);
    else DatabaseSwapped. For request threads."""
    def job():
        if db_path(db) != path:
            raise DatabaseSwapped('another radio was connected meanwhile')
        return fn(*args, **kwargs)
    submit = getattr(db, 'submit', None)
    return job() if submit is None else submit(job).result()


@dataclass(frozen=True)
class Expected:
    """What a request saw when it came in; checked right before the packet
    command, after everything that may wait or reconnect."""
    radio: str
    db_path: str
    channel_id: Optional[str] = None

    def refusal(self, manager, mc, db, slot: Optional[int] = None) -> Optional[dict]:
        """None, or the failure dict of a send service: nothing is sent. ``mc``
        is the connection the command will go to, taken before this check: a
        reconnect after it leaves a dead one, never another radio's."""
        if mc is None or not manager.is_connected:
            return {'success': False, 'error_kind': 'not_connected',
                    'error': 'Device not connected'}
        live = live_radio(manager)
        if self.radio and not live and db_path(db) == self.db_path:
            return {'success': False, 'error_kind': 'not_connected',
                    'error': 'The radio has not said yet which one it is'}
        same = live == self.radio and db_path(db) == self.db_path
        if same and self.channel_id is not None:
            same = any(c['idx'] == slot and c.get('channel_id') == self.channel_id
                       for c in db.get_channels())
        if same:
            return None
        return {'success': False, 'error_kind': 'radio_changed',
                'error': 'the radio or the channel changed meanwhile: nothing was sent'}


# -- one id, one packet (J1) ---------------------------------------------------------

def check_client_id(value) -> Optional[str]:
    if value is None or value == '':
        return None
    if not isinstance(value, str) or not _CLIENT_ID.fullmatch(value):
        raise ValueError('client_id must be 1 to 64 characters of A-Z a-z 0-9 . _ : -')
    return value


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def same_conversation(stored: str, asked: str) -> bool:
    """A prefix conversation d:<12 hex> and the contact's d:<public key> it
    moved to are one conversation for a repeat (revision 4): a client that
    followed conversation.relinked repeats on the new id."""
    if stored == asked:
        return True
    a, b = sorted((stored or '', asked or ''), key=len)
    return (a.startswith('d:') and b.startswith('d:') and len(a) == 14 and len(b) == 66
            and b.startswith(a))


def previous(db, caller: str, client_id: Optional[str], conversation: str,
             text: str) -> Optional[str]:
    """The message id of this very send when it was made before, None when it
    was not; raises what a repeat of it answers. Needs no target: asked before
    the conversation, the recipient or the radio is looked at."""
    if client_id is None:
        return None
    row = db.get_send(caller, client_id)
    if (row is None or not same_conversation(row['conversation'], conversation)
            or row['text_hash'] != _digest(text)):
        return None
    found = _outcome(db, (db_path(db), caller, client_id), row)
    return None if found is _FREE else found


def _outcome(db, key: tuple, row: dict):
    """The message id of a sent row, _FREE when the id may be used again, else
    raises the answer of a repeat."""
    _, caller, client_id = key
    state, message = row['state'], row['message']
    if state == 'sending' and row['boot_id'] == BOOT_ID:
        with _lock:
            kept = _outcomes.get(key)
            if kept is not None and kept[0] is None:
                del _outcomes[key]              # one repeat takes the id over
            started = _started.get(key)
        if kept is not None:
            state, message = kept
            if state is None:
                try:
                    db.finish_send(caller, client_id, None)
                except Exception:
                    _remember(key, None, None)
                    raise
                return _FREE
            try:
                db.finish_send(caller, client_id, state, message)
            except Exception as e:
                logger.error('Outcome of a send still not stored: %s', e)
            else:
                with _lock:
                    _outcomes.pop(key, None)
        else:
            age = (_monotonic() - started if started is not None
                   else abs(time.time() - row['created_at']))
            if age <= IN_PROGRESS_SECONDS:
                raise SendInProgress('this client_id is being sent')
    if state == 'sent':
        return message
    if state == 'refused':
        raise RadioRejected('the radio refused the first attempt; '
                            'use a new client_id to try again')
    raise RadioTimeout('the radio did not answer the first attempt; '
                       'the message may have gone out')


def _remember(key: tuple, state: Optional[str], message: Optional[str]) -> None:
    with _lock:
        _outcomes[key] = (state, message)
        _outcomes.move_to_end(key)
        while len(_outcomes) > MAX_OUTCOMES:
            _outcomes.popitem(last=False)


def _finish(db, key: tuple, state: Optional[str], message: Optional[str] = None) -> None:
    """Store the outcome; never fails a send that is already decided."""
    path, caller, client_id = key
    try:
        if db_path(db) != path:
            raise RuntimeError('the radio database changed')
        db.finish_send(caller, client_id, state, message)
    except Exception as e:
        logger.error('Outcome %s of a send not stored, kept in memory: %s', state or 'not sent', e)
        _remember(key, state, message)
    finally:
        with _lock:
            _started.pop(key, None)


def send_once(db, caller: str, client_id: Optional[str], conversation: str, text: str,
              send: Callable[[], str]):
    """(message id, True when this call sent it). ``send()`` returns the
    message id, raises NotSent when nothing went out, RadioRejected when the
    radio refused the packet, anything else when it may be on air."""
    if client_id is None:
        try:
            return send(), True
        except NotSent as e:
            raise e.cause
    key = (db_path(db), caller, client_id)
    digest = _digest(text)
    while True:
        mine, row = db.begin_send(caller, client_id, conversation, digest, BOOT_ID,
                                  int(time.time()))
        if mine:
            break
        if not same_conversation(row['conversation'], conversation) or row['text_hash'] != digest:
            raise ClientIdReused('this client_id was used for another message')
        found = _outcome(db, key, row)
        if found is not _FREE:
            return found, False
    with _lock:
        _started[key] = _monotonic()
    try:
        message = send()
    except NotSent as e:
        _finish(db, key, None)
        raise e.cause
    except RadioRejected:
        _finish(db, key, 'refused')
        raise
    except BaseException:
        _finish(db, key, 'unknown')
        raise
    _finish(db, key, 'sent', message)
    return message, True
