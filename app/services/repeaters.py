"""Remote repeater administration (stage 3, R8).

Moved from app/device_manager.py (login, logout, CLI commands, binary
requests) and app/routes/api.py (settings batches, region tree read and the
safe region move). The routes keep HTTP status mapping, input validation and
the "logged in / admin" gates.

The companion firmware tracks a single pending remote request (each new send
clears the previous one), so every remote call holds ``lock``. A CLI reply
carries no correlation id: it is matched by sender prefix to the one waiter
in ``cli()``; ``offer_cli_reply()`` runs on the radio loop thread and takes
no lock.

The operations of /api/v1 (app/services/repeater_admin.py) pass a
``RemoteCall``: the exact contact, a shorter and cancellable wait for the
lock, a check right before each command, and the radio's replies checked.
Without one everything is as the 2.x routes and the console know it.
"""
import hashlib
import hmac
import logging
import os
import threading
import time
from concurrent.futures import TimeoutError as FuturesTimeoutError
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, Optional

from app.domain.repeater_cli import (
    _parse_region_tree, _region_descendants, _region_tree_truncated, classify_set_reply,
    parse_default_scope, read_get_reply, region_outcome, region_result, set_command,
)
from app.geo import sanitize_latlon
from app.radio import repeater as radio_repeater
from app.radio.commands import (NotConnected, RadioError, RadioRejected, RadioTimeout, _event_failed,
                                failure_kind)
from app.services.base import RadioBusy, RadioService, RequestSlot
from app.services.operations import OperationCancelled

logger = logging.getLogger(__name__)

BUSY_ERROR = 'Another repeater operation is in progress'


class RepeaterBusy(RadioBusy):
    def __init__(self, message: str = BUSY_ERROR):
        super().__init__(message)


class ContactNotFound(LookupError):
    pass


class RepeaterRefused(RadioRejected):
    """The repeater answered, with `Err...` (e.g. the region tree)."""


class FloodUnsure(RadioTimeout):
    """A region that denies flood was told to move, no answer came, and that it
    still denies flood is not known."""


class RegionMoveRefused(ValueError):
    """A region move that would break the tree, refused before anything is sent."""


# Per CLI round-trip in a batch; a lost packet should not stall it for long.
FIELD_TIMEOUT = 30.0
SEND_TIMEOUT = 15
# How long after a command of /api/v1 a reply that came too late is dropped
# instead of being stored as a message: it may hold a password
LATE_REPLY = 120.0

# Action key -> CLI command. `advert` alone floods the whole mesh;
# `advert.zerohop` reaches direct neighbours only. `reboot` and `poweroff`
# never reply: the firmware acts immediately without building one.
#
# `discover.neighbors` asks the repeater to broadcast a zero-hop discovery
# request; neighbours answer over the next ~60 s, so the caller has to refresh
# the list afterwards. It lives in the repeater firmware only (examples/
# simple_repeater/MyMesh.cpp), not in the shared CommonCLI, so other node types
# answer with an error.
#
# `poweroff` (firmware v1.17+) is the only action here with no way back over
# the mesh: a powered-off node cannot be woken remotely, so `confirm_name`
# demands the caller echo the repeater's name. That guard is deliberately
# server-side as well as in the UI: an accidental or replayed POST must not
# be enough to strand a node that needs a site visit to recover.
#
# `clock_sync` deliberately does NOT send the firmware's `clock sync`. That
# command sets the repeater's RTC from the CLI packet's sender_timestamp, and
# the companion overwrites that field with its own RTC before transmitting
# ("Use node's RTC instead of app timestamp to avoid tripping replay
# protection", companion_radio/MyMesh.cpp), so `clock sync` propagates the
# companion's drift, not our NTP-backed host clock. `time <epoch>` carries the
# value in the command text, which we control end to end. Both are handled by
# the same CommonCLI branch and answer with the same `OK - clock set: ...`.
REPEATER_ACTIONS = {
    'zerohop_advert': {'cmd': 'advert.zerohop'},
    'discover_neighbours': {'cmd': 'discover.neighbors'},
    'flood_advert':   {'cmd': 'advert'},
    'clock_sync':     {'cmd': lambda: f'time {int(time.time())}'},
    'reboot':         {'cmd': 'reboot', 'no_reply': True,
                       'no_reply_msg': 'Reboot command sent — the repeater should be '
                                       'restarting (no reply is expected)'},
    'poweroff':       {'cmd': 'poweroff', 'no_reply': True, 'confirm_name': True,
                       'no_reply_msg': 'Power-off command sent — the repeater should be '
                                       'shutting down (no reply is expected). It cannot '
                                       'be powered back on over the mesh.'},
}


def action_command(action):
    """(command, seconds to wait for its reply) of a REPEATER_ACTIONS key."""
    spec = REPEATER_ACTIONS[action]
    # A callable `cmd` is built per request (clock_sync needs a fresh epoch).
    cmd = spec['cmd']
    return (cmd() if callable(cmd) else cmd), (15.0 if spec.get('no_reply') else 45.0)


def name_confirmed(supplied, expected) -> bool:
    expected = (expected or '').strip()
    return bool(expected) and (supplied or '').strip().casefold() == expected.casefold()


def neighbours_view(data, on_device: Callable, stored: Callable):
    """Neighbour entries with contact names and positions. They carry only a
    4-byte key prefix, looked up among the radio's contacts (``on_device``)
    and then the cached ones (``stored``); unknown ones stay prefix-only."""
    entries = []
    for n in (data or {}).get('neighbours', []):
        prefix = (n.get('pubkey') or '').lower()
        entry = {'pubkey_prefix': prefix, 'secs_ago': n.get('secs_ago'), 'snr': n.get('snr'),
                 'name': '', 'lat': None, 'lon': None}
        contact = on_device(prefix)
        name = 'adv_name' if contact else 'name'
        contact = contact or stored(prefix)
        if contact:
            entry['name'] = contact.get(name, '') or ''
            lat, lon = sanitize_latlon(contact.get('adv_lat'), contact.get('adv_lon'))
            if lat and lon:
                entry['lat'], entry['lon'] = lat, lon
        entries.append(entry)
    return entries


@dataclass
class RemoteCall:
    """How an /api/v1 operation reaches a remote node."""
    op: Any                         # Operation or None: cancels the waits
    guard: Callable[[], Any]        # -> the connection to send on, or raises
    contact: Optional[Callable[[], dict]] = None    # -> the contact; None: by name or key
    wait: float = 30.0              # for the request slot
    abortable: bool = True          # a cancel ends the wait for a CLI reply too
    sent: bool = False              # the last command was handed to the radio

    def cancelled(self) -> bool:
        return self.op is not None and self.op.cancel_requested


def _failure(event, what: str) -> RadioError:
    if event is None or failure_kind(event) == 'timeout':
        return RadioTimeout(f'no answer from the radio to the {what}')
    payload = getattr(event, 'payload', None) or {}
    return RadioRejected(f'the radio refused the {what}', payload.get('error_code'))


def _batch_fatal(exc) -> bool:
    """True when a failure will also hit every remaining field of a batch."""
    return isinstance(exc, RepeaterBusy) or 'not connected' in str(exc).lower()


# Binary requests that go through the session (the rest are anonymous)
SESSION_REQUESTS = frozenset(('status', 'telemetry', 'mma', 'acl', 'neighbours', 'owner_info'))


class RepeaterService(RadioService):
    LOCK_WAIT = 180.0

    def __init__(self, radio, find_contact: Callable):
        super().__init__(radio, logger)
        self._find_contact = find_contact   # name_or_key -> (contact, error)
        self.lock = threading.Lock()
        # {public_key: {is_admin, permissions, acl_permissions, server_timestamp, fw_ver_level,
        #  logged_in_at}}
        self.sessions: Dict[str, dict] = {}
        # Single-slot waiter for a CLI text reply (guarded by ``lock``):
        # {'prefix': 12-hex, 'event': threading.Event, 'reply': str|None}
        self.cli_waiter: Optional[dict] = None
        self._late: Dict[str, float] = {}       # 12-hex -> until when late replies are dropped
        # Beside ``sessions`` (which the 2.x session route serves as they are):
        # whose session it is, and whether the radio reconnected since
        self._session_radio: Dict[str, str] = {}
        self._stale: set = set()
        self._radio_seen = ''
        # Which password a session was opened with, and which logins went
        # unanswered lately: as keyed digests, never the passwords
        self._digest_key = os.urandom(16)
        self._session_digest: Dict[str, bytes] = {}
        self._unanswered: Dict[str, Dict[bytes, float]] = {}
        # T18: how the session's own requests went, {key: {'at': float, 'unanswered': int}}
        self._answers: Dict[str, dict] = {}

    # -- plumbing --------------------------------------------------------

    def _contact(self, name_or_key: str, call: Optional[RemoteCall] = None) -> dict:
        self._require_connected()
        if call is not None and call.contact is not None:
            return call.contact()
        contact, error = self._find_contact(name_or_key)
        if error:
            raise ContactNotFound(error)
        return contact

    @contextmanager
    def _locked(self, call: Optional[RemoteCall] = None):
        if call is not None:
            RequestSlot(self.lock).acquire(call.wait, call.op, 'repeater request')
            call.wait = self.LOCK_WAIT      # a batch that started waits as the 2.x routes do
        elif not self.lock.acquire(timeout=self.LOCK_WAIT):
            raise RepeaterBusy()
        try:
            yield
        finally:
            self.lock.release()

    def _live_radio(self) -> str:
        key = getattr(self._radio, 'radio_key', '')
        return key if isinstance(key, str) else ''

    def session(self, public_key: str) -> Optional[dict]:
        key = (public_key or '').lower()
        session, owner, live = self.sessions.get(key), self._session_radio.get(key), \
            self._live_radio()
        return None if owner and live and owner != live else session

    def is_stale(self, public_key: str) -> bool:
        return (public_key or '').lower() in self._stale

    def mark_stale(self) -> None:
        """The connection to the radio went away: RAM only (radio loop)."""
        self._stale = set(list(self.sessions))

    def radio_is(self, radio: str) -> bool:
        """A connect learned whose radio this is (on the radio loop): the
        sessions of another one end. True when it is another one."""
        swapped = bool(self._radio_seen and radio and self._radio_seen != radio)
        if swapped:
            for d in (self.sessions, self._session_radio, self._late, self._session_digest,
                      self._unanswered, self._answers):
                d.clear()
            self._stale = set()
        if radio:
            self._radio_seen = radio
        return swapped

    def drop_session(self, public_key: str) -> None:
        key = (public_key or '').lower()
        self.sessions.pop(key, None)
        self._session_radio.pop(key, None)
        self._session_digest.pop(key, None)
        self._answers.pop(key, None)
        self._stale.discard(key)

    # -- which password ---------------------------------------------------

    def _digest(self, password: str) -> bytes:
        return hmac.new(self._digest_key, (password or '').encode('utf-8', 'replace'),
                        hashlib.sha256).digest()

    def opened_with(self, public_key: str, password: str) -> bool:
        """The session was opened with this password (known for certain)."""
        return bool(password) and self.session(public_key) is not None and hmac.compare_digest(
            self._session_digest.get((public_key or '').lower(), b''), self._digest(password))

    def login_unsure(self, public_key: str, password: str) -> bool:
        """A login with another password went unanswered within LATE_REPLY: an
        answer that comes now may be the one to that (it names no request)."""
        now, mine = time.time(), self._digest(password)
        tried = self._unanswered.get((public_key or '').lower(), {})
        return any(d != mine and now - at <= LATE_REPLY for d, at in list(tried.items()))

    def _note_unanswered(self, key: str, password: str) -> None:
        now = time.time()
        tried = {d: at for d, at in self._unanswered.get(key, {}).items()
                 if now - at <= LATE_REPLY}
        tried[self._digest(password)] = now
        self._unanswered[key] = tried

    def offer_cli_reply(self, prefix: str, text: str) -> bool:
        """A txt_type=1 DM arrived: hand it to the waiting cli() call if it is the one."""
        waiter = self.cli_waiter
        prefix = (prefix or '').lower()
        if waiter and prefix and waiter['prefix'] == prefix:
            waiter['reply'] = text
            waiter['event'].set()
            logger.debug(f"CLI reply consumed from {prefix}")
            return True
        if self._late.get(prefix, 0) > time.time():
            logger.info(f"Late CLI reply from {prefix} dropped")
            return True
        return False

    def _expect_late(self, prefix: str) -> None:
        now = time.time()
        for key in [k for k, until in list(self._late.items()) if until <= now]:
            self._late.pop(key, None)
        self._late[prefix] = now + LATE_REPLY

    def _send(self, call: RemoteCall, make: Callable):
        """One command on the connection ``call.guard`` allows, with the send
        lock (its reply names no command): the event, also of a failure."""
        with self._radio._send_lock:
            mc = call.guard()
            call.sent = True
            try:
                return self._radio.execute(make(mc.commands), timeout=SEND_TIMEOUT)
            except FuturesTimeoutError:
                return None

    # -- remote calls ----------------------------------------------------

    def login(self, name_or_key: str, password: str, call: Optional[RemoteCall] = None) -> dict:
        """Log in; returns {is_admin, permissions, acl_permissions, server_timestamp, name}
        and records the session (the last two are None on old firmware).

        A wrong password is indistinguishable from an unreachable repeater:
        the firmware never replies, so both raise RadioTimeout.
        """
        contact = self._contact(name_or_key, call)
        with self._locked(call):
            mc = self.mc if call is None else call.guard()
            radio = self._live_radio()
            pubkey = (contact.get('public_key') or '').lower()
            unsure = self.login_unsure(pubkey, password)
            try:
                result = self._radio.execute(radio_repeater.login(mc, contact, password),
                                             timeout=75)
            except Exception as e:
                logger.error(f"Repeater login failed: {e}")
                if not isinstance(e, NotConnected):
                    self._note_unanswered(pubkey, password)
                if call is not None and isinstance(e, FuturesTimeoutError) \
                        and not isinstance(e, RadioError):
                    raise RadioTimeout('no answer from the radio') from None
                raise
            if not result.get('success'):
                if result.get('timeout') or result.get('lost'):
                    self._note_unanswered(pubkey, password)
                if result.get('timeout') or (call is not None and result.get('lost')):
                    raise RadioTimeout(result['error'])
                raise RadioRejected(result['error'])
            if call is not None:
                call.guard()        # the radio that is there now is the one that logged in
            elif radio and self._live_radio() not in ('', radio):
                raise RadioRejected('The radio changed during the login')
            self._stale.discard(pubkey)
            if unsure:
                self._session_digest.pop(pubkey, None)
            else:
                self._session_digest[pubkey] = self._digest(password)
            self._session_radio[pubkey] = radio
            self._answers[pubkey] = {'at': time.time(), 'unanswered': 0}
            self.sessions[pubkey] = {
                'is_admin': result.get('is_admin', False),
                'permissions': result.get('permissions'),
                'acl_permissions': result.get('acl_permissions'),
                'server_timestamp': result.get('server_timestamp'),
                'fw_ver_level': result.get('fw_ver_level'),
                'logged_in_at': time.time(),
            }
        return {k: result.get(k) for k in ('is_admin', 'permissions', 'acl_permissions',
                                           'server_timestamp', 'fw_ver_level', 'name')}

    def logout(self, name_or_key: str, call: Optional[RemoteCall] = None) -> str:
        """Log out; returns the repeater's display name. The firmware command
        is local to the companion: the repeater keeps the ACL entry. With a
        ``call`` the session is gone even when the radio did not answer."""
        contact = self._contact(name_or_key, call)
        with self._locked(call):
            key = (contact.get('public_key') or '').lower()
            if call is None:
                self._run('Repeater logout', lambda: self.mc.commands.send_logout(contact), 15)
                self.drop_session(key)
            else:
                event = self._send(call, lambda c: c.send_logout(contact))
                self.drop_session(key)
                if _event_failed(event):
                    raise _failure(event, 'logout')
        return contact.get('adv_name', name_or_key)

    def send_cmd(self, name_or_key: str, cmd: str) -> str:
        """Fire-and-forget command (the reply arrives as a DM). Returns the display name."""
        contact = self._contact(name_or_key)
        with self._locked():
            self._run('Repeater cmd', lambda: self.mc.commands.send_cmd(contact, cmd), 15)
        return contact.get('adv_name', name_or_key)

    def cli(self, name_or_key: str, cmd: str, timeout: float = 45.0,
            call: Optional[RemoteCall] = None) -> dict:
        """Send a CLI command and wait for its text reply: {reply, elapsed_ms}.

        With a ``call``: RadioRejected when the radio refused the command, and
        a RadioTimeout says with ``sent`` whether the radio took it."""
        contact = self._contact(name_or_key, call)
        with self._locked(call):
            prefix = (contact.get('public_key') or '')[:12].lower()
            waiter = {'prefix': prefix, 'event': threading.Event(), 'reply': None}
            self.cli_waiter = waiter
            try:
                started = time.time()
                sent = True
                if call is not None:
                    call.sent = False
                if call is None:
                    res = self._run('repeater_cmd_wait',
                                    lambda: self.mc.commands.send_cmd(contact, cmd), 15)
                else:
                    res = self._send(call, lambda c: c.send_cmd(contact, cmd))
                    if _event_failed(res):
                        if res is not None and failure_kind(res) == 'device':
                            call.sent = False
                            raise _failure(res, 'command')
                        sent = False        # the answer was lost, the command maybe not
                wait_s = 30.0
                payload = getattr(res, 'payload', None) or {}
                if isinstance(payload, dict) and 'suggested_timeout' in payload:
                    wait_s = payload['suggested_timeout'] / 800
                wait_s = min(max(wait_s, 10.0), float(timeout))

                if self._wait_reply(waiter['event'], wait_s, call):
                    elapsed_ms = int((time.time() - started) * 1000)
                    return {'reply': waiter['reply'] or '', 'elapsed_ms': elapsed_ms}
                timed_out = RadioTimeout(f'No reply from repeater within {wait_s:.0f}s')
                timed_out.sent = sent
                raise timed_out
            finally:
                # Before the waiter goes: a reply between the two is dropped too
                if call is not None and call.sent and not waiter['event'].is_set():
                    self._expect_late(prefix)
                self.cli_waiter = None

    @staticmethod
    def _wait_reply(event, seconds: float, call: Optional[RemoteCall]) -> bool:
        if call is None or call.op is None or not call.abortable:
            return event.wait(timeout=seconds)
        deadline = time.monotonic() + seconds
        while not event.wait(timeout=min(0.5, max(0.0, deadline - time.monotonic()))):
            if call.cancelled():
                raise OperationCancelled('cancelled')
            if time.monotonic() >= deadline:
                return False
        return True

    def request(self, name_or_key: str, kind: str, *args,
                call: Optional[RemoteCall] = None) -> Any:
        """A binary request (status, telemetry, neighbours, clock, ...); returns its data.

        With a ``call`` the wait can be cancelled and ends with the request.
        A refusal of the radio reads as no answer: the library does not tell."""
        factory, label = radio_repeater.BINARY_REQUESTS[kind]
        contact = self._contact(name_or_key, call)
        with self._locked(call):
            if call is None:
                result = self._run(f'req_{kind}', lambda: factory(self.mc, contact, *args), 120)
            else:
                mc = call.guard()
                result = self._call(f'req_{kind}', lambda: factory(mc, contact, *args), 120,
                                    op=call.op)
        if kind in SESSION_REQUESTS:
            self._note_answer((contact.get('public_key') or '').lower(), result is not None)
        if result is None:
            raise RadioTimeout(f'No {label} response (timeout)')
        return result

    def _note_answer(self, key: str, answered: bool) -> None:
        if key not in self.sessions:
            return
        seen = self._answers.setdefault(key, {'at': None, 'unanswered': 0})
        if answered:
            seen.update(at=time.time(), unanswered=0)
        else:
            seen['unanswered'] += 1

    def answers(self, public_key: str) -> dict:
        """{'at': unix seconds of the last answer to this session (the login
        counts) or None, 'unanswered': requests unanswered since}. A node that
        evicted a guest stops answering the session's requests, not the
        anonymous ones."""
        return dict(self._answers.get((public_key or '').lower(),
                                      {'at': None, 'unanswered': 0}))

    # -- batches (moved from the settings and regions routes) ------------

    def read_settings(self, name_or_key: str, fields, progress=None) -> dict:
        """`get` each field in turn: {values, errors, unsupported}.

        One failed field marks only that field; a busy lock or a lost radio
        marks every remaining one with the same error.
        """
        values, errors, unsupported = {}, {}, {}
        abort_error = None
        for field in fields:
            if abort_error:
                errors[field] = abort_error
                continue
            try:
                reply = self.cli(name_or_key, f'get {field}', timeout=FIELD_TIMEOUT)['reply']
            except Exception as e:
                errors[field] = str(e) or 'Request failed'
                if _batch_fatal(e):
                    abort_error = errors[field]
                continue
            kind, text = read_get_reply(reply)
            {'value': values, 'unsupported': unsupported, 'error': errors}[kind][field] = text
            if progress:
                progress(field=field, status=kind)
        return {'values': values, 'errors': errors, 'unsupported': unsupported}

    def apply_settings(self, name_or_key: str, values: dict, progress=None) -> dict:
        """`set` each field in turn: {field: {status, reply?, error?}}."""
        results = {}
        abort_error = None
        for field, raw in values.items():
            if abort_error:
                results[field] = {'status': 'failed', 'error': abort_error}
                continue
            cmd, error = set_command(field, raw)
            if error:
                results[field] = {'status': 'failed', 'error': error}
                continue
            try:
                reply = self.cli(name_or_key, cmd, timeout=FIELD_TIMEOUT)['reply']
            except Exception as e:
                results[field] = {'status': 'failed', 'error': str(e) or 'Request failed'}
                if _batch_fatal(e):
                    abort_error = results[field]['error']
                continue
            results[field] = classify_set_reply(reply)
            if progress:
                progress(field=field, status=results[field]['status'])
        return results

    def read_regions(self, name_or_key: str, call: Optional[RemoteCall] = None) -> dict:
        """The region tree plus the default flood scope (two round-trips).

        A failed tree read raises (RepeaterRefused for an `Err` reply); a
        failed default read is reported next to the tree, not over it.
        """
        raw = self.cli(name_or_key, 'region', timeout=FIELD_TIMEOUT, call=call)['reply'] or ''
        # Every tree begins with the wildcard root
        if raw.strip().lower().startswith('err') or (
                call is not None and not raw.lstrip().startswith('*')):
            raise RepeaterRefused(raw.strip())
        payload = {'entries': _parse_region_tree(raw), 'truncated': _region_tree_truncated(raw),
                   'raw': raw}
        try:
            reply = self.cli(name_or_key, 'region default', timeout=FIELD_TIMEOUT,
                             call=call)['reply']
        except Exception as e:
            if call is not None and (not isinstance(e, RadioError) or isinstance(e, NotConnected)):
                raise           # cancelled, revoked, another radio, no session
            payload['default_error'] = str(e) or 'Request failed'
        else:
            kind, value = parse_default_scope(reply)
            payload['default_scope' if kind == 'scope' else 'default_error'] = value
        return payload

    def move_region(self, name_or_key: str, name: str, parent: str,
                    call: Optional[RemoteCall] = None) -> dict:
        """Re-parent a region, reading the tree first to do it safely.

        `region put <name> <parent>` on an existing name re-parents it
        (RegionMap::putRegion), the only way to move a region without
        deleting and recreating it. Two firmware behaviours make a blind
        `put` unsafe; the one tree read up front settles both:

        1. Cycles are not checked. The firmware refuses only a region as its
           own parent; moving one into its own descendant is accepted and
           detaches the branch from the root: it vanishes from the `region`
           listing but still occupies slots and matches packets. Invisible
           and unrecoverable from the UI, so it is refused here.
        2. `put` resets the flags. Moving a flood-denied region silently
           re-allows flood, and the reply does not say so. The pre-move flag
           is re-applied with `denyf`, so a move moves and nothing else. That
           holds for a move whose answer was lost too: it may be done.

        Raises RegionMoveRefused for a move refused up front, and for a lost
        answer RadioTimeout, or FloodUnsure when the deny is not confirmed.
        """
        tree = self.cli(name_or_key, 'region', timeout=FIELD_TIMEOUT, call=call)
        if call is not None and not (tree['reply'] or '').lstrip().startswith('*'):
            return {**region_result('move', 'region', tree['reply']), 'ok': False, 'dirty': False}
        raw = tree['reply'] or ''
        entries = _parse_region_tree(raw)
        if not raw.endswith('\n'):
            entries = entries[:-1]      # cut off: neither its name nor its flag is sure
        by_name = {e['name']: e for e in entries}
        if name not in by_name:
            raise RegionMoveRefused(f'Unknown region: {name}')
        if parent and parent not in by_name:
            raise RegionMoveRefused(f'Unknown parent: {parent}')
        if parent == name:
            raise RegionMoveRefused('A region cannot be moved into itself')
        if parent and parent in _region_descendants(entries, name):
            raise RegionMoveRefused(f'{name} cannot be moved into {parent}, '
                                    f'which is already nested under it')

        was_denied = not by_name[name]['flood_allowed']
        cmd = f'region put {name} {parent}' if parent else f'region put {name}'
        if call is not None:
            call = replace(call, abortable=False)   # a cancel must not leave flood allowed
        try:
            result = self.cli(name_or_key, cmd, timeout=FIELD_TIMEOUT, call=call)
        except RadioTimeout as e:
            if not was_denied or self._deny_flood(name_or_key, name, call) is None:
                raise
            raise FloodUnsure(f'{e}. {name} may have been moved and may allow flood now: '
                              'read the regions and deny flood again') from e
        payload = region_result('move', cmd, result['reply'], result.get('elapsed_ms'))
        outcome = region_outcome('move', payload['reply'])
        if call is not None and outcome != 'applied':
            payload.update(ok=False, dirty=False)
        # Put cleared the deny flag; put it back so the move changed only the
        # position. After a reply that means nothing known too: put may have run.
        if was_denied and outcome in ('applied', 'failed'):
            error = self._deny_flood(name_or_key, name, call)
            if error is None:
                payload['flood_restored'] = True
            else:
                payload['flood_restore_failed'] = True
                payload['flood_restore_error'] = error
        return payload

    def _deny_flood(self, name_or_key: str, name: str, call: Optional[RemoteCall]
                    ) -> Optional[str]:
        """Deny flood again after a move. None: the node confirmed it, else why
        not. Asked twice, as the first answer may be the late one of the move."""
        error = None
        for _ in range(2):
            try:
                reply = (self.cli(name_or_key, f'region denyf {name}', timeout=FIELD_TIMEOUT,
                                  call=call)['reply'] or '').strip()
            except RadioTimeout as e:
                error = str(e) or 'Request failed'
                continue
            except Exception as e:
                logger.warning(f"Deny flood after a region move: {type(e).__name__}")
                return str(e) or 'Request failed'
            if region_outcome('deny_flood', reply) != 'applied':
                error = reply or 'Empty reply'
                if error.lower().startswith('err'):
                    return error
            elif 'flood allowed' not in reply.lower():
                return None
            else:
                error = 'No answer to region denyf'
        return error
