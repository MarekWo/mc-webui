"""Repeaters and room servers as /api/v1 administers them (G9).

Flask-free, over RepeaterService (the request slot, the sessions, the CLI
waiter). What this adds for the operations ``repeater.*``:

- the exact contact: a repeater or a room server on the radio, by its whole key;
- the session the firmware wants, asked for before an operation is created and
  again right before every command (without one the node just stays silent);
- the radio and the database the request saw (``Expected``), right before every
  command, and for what is stored afterwards;
- results that hold no reply of the node, except where the kind says so. A CLI
  reply names no command, so a late one may be another command's: every kind
  that sends CLI text is ``sensitive`` (app/services/capabilities.py).

Passwords, commands and replies are never logged, and no error text holds them.
"""
import logging
import time
from typing import Callable, Dict, List, Optional

from app.domain.repeater_cli import (SECRET_FIELDS, anonymous_regions, applied_status,
                                     check_command_length, check_setting, cli_needs_name,
                                     read_get_reply, region_outcome, region_result,
                                     repeater_clock, reply_outcome, set_command, status_view)
from app.domain.rooms import acl_role, repeater_role, role_from_login
from app.geo import advert_position
from app.radio.commands import NotConnected, RadioError, RadioRejected, RadioTimeout
from app.redact import redact_reply
from app.services.base import RadioBusy
from app.services.contact_admin import NotOnDevice
from app.services.operations import OperationCancelled
from app.services.repeaters import (FIELD_TIMEOUT, REPEATER_ACTIONS, RegionMoveRefused,
                                    RemoteCall, action_command, name_confirmed, neighbours_view)
from app.services.rooms import LoginRequired, RoomPasswordUnreadable
from app.services.sends import (DatabaseSwapped, Expected, RadioChanged, db_path, in_database,
                                live_radio)

logger = logging.getLogger(__name__)

REPEATER_TYPE, ROOM_TYPE = 2, 3
TYPES = (REPEATER_TYPE, ROOM_TYPE)
LOGIN, ADMIN = 'login', 'admin'     # what a command needs of the session


OWNER_INFO_LEVEL = 2     # FIRMWARE_VER_LEVEL with request 0x07


class AdminRequired(Exception):
    """The session is not an admin's: the node would ignore the command."""


class PasswordRequired(Exception):
    """No password given and none saved."""


class Revoked(Exception):
    """Whoever started the operation may not do so any more."""


class RepeaterExists(Exception):
    """The repeater is in the list already."""


# Error codes of a field that was not read or written
CODES = ((OperationCancelled, 'cancelled'), (NotConnected, 'not_connected'),
         (RadioChanged, 'radio_changed'), (LoginRequired, 'login_required'),
         (AdminRequired, 'admin_required'), (NotOnDevice, 'not_on_device'),
         (RadioBusy, 'radio_busy'), (RadioTimeout, 'radio_timeout'),
         (RadioRejected, 'radio_rejected'))
# After one of these no other field is tried
FATAL = (OperationCancelled, NotConnected, RadioChanged, LoginRequired, AdminRequired,
         NotOnDevice, RadioBusy)


def _code(failure: BaseException) -> str:
    return next((code for cls, code in CODES if isinstance(failure, cls)), 'failed')


class RepeaterAdmin:

    def __init__(self, radio, repeaters, db: Callable, rooms=None):
        self._radio = radio             # the DeviceManager facade
        self._repeaters = repeaters     # RepeaterService
        self._db = db                   # callable -> Database
        self._rooms = rooms             # RoomService: what a login to a room means to its chat

    # -- the list ---------------------------------------------------------------------

    def row(self, key: str) -> Dict:
        rows = self._db().repeater_summaries(key)
        if not rows:
            raise LookupError(f'No repeater {key}')
        return rows[0]

    def add(self, key: str, password: Optional[str] = None,
            expect: Optional[Expected] = None) -> None:
        db = self._db()
        contact = db.get_contact(key)
        if contact is None:
            raise LookupError(f'No contact {key}')
        if contact.get('type') not in TYPES:
            raise ValueError('only a repeater or a room server can be added')

        def write():
            if not db.add_repeater(key):
                raise RepeaterExists('the repeater is in the list already')
            if password:
                db.set_repeater_password(key, password)
        self._store(expect, write)

    def set_password(self, key: str, password: str, expect: Optional[Expected] = None) -> None:
        db = self._db()
        if not self._store(expect, db.set_repeater_password, key, password):
            raise LookupError(f'No repeater {key}')

    def remove(self, key: str, expect: Optional[Expected] = None) -> None:
        db = self._db()
        if not self._store(expect, db.delete_repeater, key):
            raise LookupError(f'No repeater {key}')

    def session_state(self, key: str) -> Dict:
        session = self._repeaters.session(key)
        if session is None:
            return {'logged_in': False, 'is_admin': False, 'permissions': None, 'role': None,
                    'fw_ver_level': None, 'logged_in_at': None, 'stale': False,
                    'last_answer_at': None, 'unanswered': 0}
        answers = self._repeaters.answers(key)
        return {'logged_in': True, 'is_admin': bool(session.get('is_admin')),
                'permissions': session.get('acl_permissions'), 'role': acl_role(session),
                'fw_ver_level': session.get('fw_ver_level'),
                'logged_in_at': session.get('logged_in_at'),
                'stale': self._repeaters.is_stale(key),
                'last_answer_at': answers['at'], 'unanswered': answers['unanswered']}

    def open_sessions(self) -> List[str]:
        """Keys of the repeaters and room servers this radio has a session
        with, saved on the server or not (revision 7)."""
        return sorted(k for k in list(self._repeaters.sessions) if self._repeaters.session(k))

    def node(self, key: str) -> Dict:
        """The stored contact of a repeater or room server, whether it is
        saved in the list or not: LookupError for anything else."""
        contact = self._db().get_contact(key)
        if contact is None or contact.get('type') not in TYPES:
            raise LookupError(f'No repeater {key}')
        return contact

    # -- before anything is sent ---------------------------------------------------------

    def contact(self, key: str) -> Dict:
        """The contact the radio sends to; ValueError when it is neither a
        repeater nor a room server."""
        if not self._radio.is_connected:
            raise NotConnected('the radio is not connected')
        found, _ = self._radio.find_contact(key)
        if not found or (found.get('public_key') or '').lower() != key:
            raise NotOnDevice('the repeater is not a contact on the radio')
        if found.get('type') not in TYPES:
            raise ValueError('the contact is neither a repeater nor a room server')
        return found

    def require(self, key: str, need: Optional[str]) -> None:
        if need is None:
            return
        session = self._repeaters.session(key)
        if session is None:
            raise LoginRequired('log in to the repeater first')
        if need == ADMIN and not session.get('is_admin'):
            raise AdminRequired('this needs an admin login')

    def check(self, params: Dict, need: Optional[str] = None, rooms: bool = True) -> None:
        """What a request can know before an operation is created."""
        key = params['public_key']
        contact = self.contact(key)
        if not rooms and contact.get('type') == ROOM_TYPE:
            raise ValueError('room servers do not answer this')
        self.require(key, need)

    def check_login(self, params: Dict) -> None:
        self.check(params)
        if params['password'] is None:
            self._saved_password(params['public_key'])

    def check_write(self, params: Dict) -> None:
        self.check(params, ADMIN)
        for field, value in params['values'].items():
            self._fits(check_setting(field, value))

    def check_cli(self, params: Dict) -> None:
        self.check(params, ADMIN)
        self._fits(params['command'])
        if cli_needs_name(params['command']):
            self._confirm(self.contact(params['public_key']), params)

    def _fits(self, command: str) -> None:
        check_command_length(command, self._radio.device.fw_ver_code)

    def check_action(self, params: Dict) -> None:
        self.check(params, ADMIN)
        if REPEATER_ACTIONS[params['action']].get('confirm_name'):
            self._confirm(self.contact(params['public_key']), params)

    @staticmethod
    def _confirm(contact: Dict, params: Dict) -> None:
        if not name_confirmed(params.get('confirm_name'), contact.get('adv_name')):
            raise ValueError('confirm_name must be the name of the repeater')

    # -- sending ---------------------------------------------------------------------------

    def _expect(self, expect: Optional[Expected]) -> Expected:
        if expect is not None:
            return expect
        return Expected(radio=live_radio(self._radio), db_path=db_path(self._db()))

    def call(self, op=None, key: Optional[str] = None, need: Optional[str] = None,
             abortable: bool = True) -> RemoteCall:
        """``key`` None: the contact is looked up by name or key, as in 2.x."""
        expect = self._expect(getattr(op, 'expect', None))

        def guard():
            mc = self._radio.mc
            if mc is None or not self._radio.is_connected:
                raise NotConnected('the radio is not connected')
            refused = expect.refusal(self._radio, mc, self._db())
            if refused is not None:
                if refused['error_kind'] == 'not_connected':
                    raise NotConnected('the radio is not connected')
                raise RadioChanged('the radio changed meanwhile: nothing was sent')
            authorised = getattr(op, 'authorised', None)
            if authorised is not None and not authorised():
                raise Revoked('whoever started this may not do so any more')
            if key is not None:
                self.require(key, need)
            return mc
        return RemoteCall(op=op, guard=guard, abortable=abortable,
                          contact=None if key is None else lambda: self.contact(key))

    def _store(self, expect: Optional[Expected], fn, *args):
        """A write, in the database the request saw or not at all."""
        try:
            return in_database(self._db(), self._expect(expect).db_path, fn, *args)
        except DatabaseSwapped as e:
            raise RadioChanged('the radio changed meanwhile') from e

    # -- the session --------------------------------------------------------------------------

    def _saved_password(self, key: str) -> str:
        """The list's, else a room's own; '' never (that is a blank login)."""
        db = self._db()
        rows = db.repeater_summaries(key)
        if rows and rows[0]['has_password']:
            saved = (db.get_repeater(key) or {}).get('password')
        else:
            saved = db.get_room_password(key)
        if saved is None:
            raise PasswordRequired('no password is saved for this repeater')
        if saved == '':
            raise RoomPasswordUnreadable('the saved password cannot be read (another instance '
                                         'key); log in with the password once more')
        return saved

    def login(self, params: Dict, op=None) -> Dict:
        key, given = params['public_key'], params['password']
        expect = self._expect(getattr(op, 'expect', None))
        room = self.contact(key).get('type') == ROOM_TYPE
        password = self._saved_password(key) if given is None else given
        unsure = self._repeaters.login_unsure(key, password)
        result = self._repeaters.login(key, password, call=self.call(op, key))
        role = repeater_role(result)
        chat = None
        if room:
            chat = self._rooms.note_login(key, result)
            role = role_from_login(result)
        db = self._db()
        # A room that allows read-only access takes any password for a guest's
        wanted = bool(params['save'] and given)
        # An unanswered login with another password: this answer may be its
        save = wanted and not (room and role == 'guest') and not unsure

        def write():
            if save:
                db.add_repeater(key)
                db.set_repeater_password(key, given)
            db.update_repeater_login(key, 'admin' if result.get('is_admin') else 'guest')
            if chat:
                db.update_room_login(key, *chat)
        self._store(expect, write)
        logger.info(f"Repeater {key[:12]}: logged in as {role}")
        return {'role': role, 'is_admin': bool(result.get('is_admin')),
                'permissions': result.get('acl_permissions'),
                'node_time': result.get('server_timestamp'),
                'fw_ver_level': result.get('fw_ver_level'),
                'logged_in_at': (self._repeaters.session(key) or {}).get('logged_in_at'),
                'password_saved': save,
                'warning': 'not_saved' if wanted and not save else None}

    def logout(self, params: Dict, op=None) -> Dict:
        key = params['public_key']
        expect = self._expect(getattr(op, 'expect', None))
        try:
            self._repeaters.logout(key, call=self.call(op, key))
        finally:
            if self._repeaters.session(key) is None:
                db = self._db()
                self._store(expect, db.note_repeater_session, key)
        return {'logged_out': True}

    # -- requests ----------------------------------------------------------------------------

    def _request(self, kind: str, params: Dict, op, need: Optional[str] = LOGIN):
        key = params['public_key']
        return self._repeaters.request(key, kind, call=self.call(op, key, need))

    def status(self, params: Dict, op=None) -> Dict:
        room = self.contact(params['public_key']).get('type') == ROOM_TYPE
        return status_view(self._request('status', params, op), room)

    def telemetry(self, params: Dict, op=None) -> Dict:
        return {'lpp': self._request('telemetry', params, op)}

    def clock(self, params: Dict, op=None) -> Dict:
        """Anonymous request 0x03 (T18 item 4): no login needed, but the node
        answers it on a direct route only, and rate-limits it."""
        data = self._request('clock', params, op, need=None)
        now = int(time.time())
        try:
            value = repeater_clock(data)
        except ValueError:
            value = 0
        if not value:
            raise RadioRejected('the answer holds no time')
        return {'repeater_time': value, 'server_time': now, 'offset': value - now}

    def regions_anonymous(self, params: Dict, op=None) -> Dict:
        """T19: the anonymous request 0x01, for any role or none. A flat list of
        the regions the node forwards flood for; direct route only, and the
        node answers 4 anonymous requests per 3 minutes from everyone."""
        data = self._request('regions_anonymous', params, op, need=None)
        try:
            clock, names = anonymous_regions(data)
        except ValueError:
            raise RadioRejected('the answer holds no time') from None
        return {'regions': names, 'repeater_time': clock}

    def owner_info(self, params: Dict, op=None) -> Dict:
        """T18: request 0x07, any logged-in role; firmware before
        FIRMWARE_VER_LEVEL 2 does not answer it: refused without sending when
        the login said so, RadioTimeout when it did not."""
        level = (self._repeaters.session(params['public_key']) or {}).get('fw_ver_level')
        if isinstance(level, int) and level < OWNER_INFO_LEVEL:
            raise RadioRejected(f'the repeater firmware is too old for owner info '
                                f'(level {level}, needs {OWNER_INFO_LEVEL}); nothing was sent')
        data = self._request('owner_info', params, op)
        return {k: str(data.get(k) or '') for k in ('name', 'owner', 'firmware_version')}

    def neighbours(self, params: Dict, op=None) -> Dict:
        data = self._request('neighbours', params, op)
        db, mc = self._db(), self._radio.mc
        entries = neighbours_view(
            data, lambda p: mc.get_contact_by_key_prefix(p) if mc and p else None,
            lambda p: db.get_contact_by_prefix(p) if p else None)
        out = []
        for e in entries:
            lat, lon = advert_position(e['lat'], e['lon'])
            out.append({'prefix': e['pubkey_prefix'], 'name': e['name'] or None,
                        'lat': lat, 'lon': lon, 'snr': e['snr'], 'secs_ago': e['secs_ago']})
        return {'total': data.get('neighbours_count', len(entries)),
                'fetched': data.get('results_count', len(entries)), 'neighbours': out}

    # -- commands ------------------------------------------------------------------------------

    def _cli(self, params: Dict, op, command: str, timeout: float = 45.0) -> Dict:
        key = params['public_key']
        return self._repeaters.cli(key, command, timeout, call=self.call(op, key, ADMIN))

    @staticmethod
    def _answer(reply: str, outcome: str) -> Dict:
        return {'outcome': outcome, 'message': redact_reply(reply) or None}

    def cli(self, params: Dict, op=None) -> Dict:
        if cli_needs_name(params['command']):
            self._confirm(self.contact(params['public_key']), params)
        got = self._cli(params, op, params['command'])
        return {'reply': redact_reply(got['reply']), 'elapsed_ms': got['elapsed_ms']}

    def neighbour_remove(self, params: Dict, op=None) -> Dict:
        # The trailing space is part of the command; '' after it removes all
        reply = self._cli(params, op, f"neighbor.remove {params['prefix']}")['reply'].strip()
        return {'all': params['all'], **self._answer(reply, reply_outcome(reply))}

    def action(self, params: Dict, op=None) -> Dict:
        """``outcome`` sent: the command went out and the node does not answer
        it (reboot, poweroff)."""
        name = params['action']
        spec = REPEATER_ACTIONS[name]
        if spec.get('confirm_name'):
            self._confirm(self.contact(params['public_key']), params)
        command, timeout = action_command(name)
        try:
            reply = self._cli(params, op, command, timeout)['reply'].strip()
        except RadioTimeout as e:
            if not (spec.get('no_reply') and getattr(e, 'sent', False)):
                raise
            return {'action': name, 'outcome': 'sent', 'message': None}
        return {'action': name, **self._answer(reply, reply_outcome(reply))}

    # -- settings -------------------------------------------------------------------------------

    def _batch(self, names: List[str], op, progress: Optional[Callable], step: Callable) -> Dict:
        """``step(name)`` -> the outcome of one field. One that fails stops no
        other one, unless those would fail too, or the node did not answer: its
        reply may still come and would be taken for the next field's. Nothing
        at all tried raises. A cancel keeps what was done."""
        out, gone = {}, None

        def report(n, name, status):
            if progress is not None:
                progress(field=name, status=status, done=n + 1, total=len(names))
        for n, name in enumerate(names):
            if gone is None and op is not None and op.cancel_requested:
                gone = OperationCancelled('cancelled')
                if not out:
                    raise gone
            if gone is None:
                try:
                    out[name] = step(name)
                except Revoked:
                    for i in range(n, len(names)):
                        report(i, names[i], 'not_tried')
                    raise
                except (RadioError, RadioChanged, LoginRequired, AdminRequired, NotOnDevice,
                        OperationCancelled) as e:
                    if isinstance(e, FATAL):
                        if not out:
                            raise
                    if isinstance(e, FATAL + (RadioTimeout,)):
                        gone = e
                    out[name] = {'status': 'failed', 'error': _code(e)}
                except Exception as e:
                    logger.error(f"{op.kind if op else 'repeater settings'}: {name} failed: "
                                 f"{type(e).__name__}")
                    out[name] = {'status': 'failed', 'error': 'failed'}
            else:
                out[name] = {'status': 'failed', 'error':
                             'cancelled' if isinstance(gone, OperationCancelled) else 'not_tried'}
            report(n, name, out[name]['status'])
        return out

    def read_settings(self, params: Dict, op=None, progress: Optional[Callable] = None) -> Dict:
        key = params['public_key']
        call = self.call(op, key, ADMIN)

        def read(field):
            kind, text = read_get_reply(
                self._repeaters.cli(key, f'get {field}', FIELD_TIMEOUT, call=call)['reply'])
            if kind == 'value':
                return {'status': 'value', 'value': text}
            return {'status': 'unsupported'} if kind == 'unsupported' else \
                {'status': 'failed', 'error': 'unexpected_reply'}
        fields = self._batch(params['fields'], op, progress, read)
        return {'fields': {n: {'status': f['status'], 'value': f.get('value'),
                               'error': f.get('error')} for n, f in fields.items()}}

    def write_settings(self, params: Dict, op=None, progress: Optional[Callable] = None) -> Dict:
        """A reply decides: nothing is read back. A field whose reply was lost
        (``radio_timeout``) may have been written."""
        key, values = params['public_key'], params['values']
        # A command that went out is waited for also after a cancel
        call = self.call(op, key, ADMIN, abortable=False)

        def write(field):
            command, _ = set_command(field, values[field])
            reply = self._repeaters.cli(key, command, FIELD_TIMEOUT, call=call)['reply']
            status, error = applied_status(field, values[field], reply)
            out = {'status': status, 'error': error}
            if error == 'refused' and field not in SECRET_FIELDS:
                out['message'] = redact_reply(reply.strip())
            return out
        # The password last: the others go out while the old one is known to work
        names = sorted(values, key=lambda f: f == 'password')
        fields = self._batch(names, op, progress, write)
        return {'fields': {n: {'status': f['status'], 'error': f.get('error'),
                               'message': f.get('message')} for n, f in fields.items()},
                **self._follow_password(key, values, fields, op)}

    def _follow_password(self, key: str, values: Dict, fields: Dict, op) -> Dict:
        """The saved passwords follow a changed admin password: the list's, as
        the 2.x page has it, and a room's own when it is the one in use (the
        same as the list's, or what the session was opened with). updated or
        not_stored; None: there was nothing to do. A room whose password could
        not be stored is not logged in with the old one again and again."""
        out = {'saved_password': None, 'room_password': None, 'warning': None}
        if (fields.get('password') or {}).get('status') != 'applied':
            return out
        new, expect = str(values['password']).strip(), getattr(op, 'expect', None)

        def store(fn, *args):
            try:
                self._store(expect, fn, *args)
                return 'updated'
            except Exception as e:
                logger.error(f"Saved password of {key[:12]} not updated: {type(e).__name__}")
                return 'not_stored'
        db = self._db()
        room_wanted = False
        try:
            rows = db.repeater_summaries(key)
            listed = (db.get_repeater(key) or {}).get('password') if rows else None
            own = db.get_room_password(key)
            room_wanted = bool(own) and (own == listed or self._repeaters.opened_with(key, own))
            if rows and rows[0]['has_password']:
                out['saved_password'] = store(db.set_repeater_password, key, new)
        except Exception as e:
            logger.error(f"Saved password of {key[:12]} not read: {type(e).__name__}")
            out['saved_password'] = 'not_stored'
        if room_wanted:
            out['room_password'] = store(db.set_room_password, key, new)
            if out['room_password'] == 'not_stored':
                off = store(lambda: db.save_room_settings(key, auto_login=False))
                out['warning'] = 'auto_login_off' if off == 'updated' else 'auto_login_left_on'
        return out

    # -- regions --------------------------------------------------------------------------------

    def read_regions(self, params: Dict, op=None) -> Dict:
        key = params['public_key']
        tree = self._repeaters.read_regions(key, call=self.call(op, key, ADMIN))
        return {'entries': [{k: e[k] for k in ('name', 'depth', 'parent', 'flood_allowed',
                                               'is_home', 'is_root')} for e in tree['entries']],
                'truncated': tree['truncated'],
                'default_known': 'default_scope' in tree,
                'default_scope': tree.get('default_scope')}

    def edit_region(self, params: Dict, op=None) -> Dict:
        key, action = params['public_key'], params['action']
        call = self.call(op, key, ADMIN)
        out = {'action': action, 'name': params['name'] or None,
               'parent': params['parent'] or None, 'flood_restored': None}
        if action == 'move':
            try:
                done = self._repeaters.move_region(key, params['name'], params['parent'], call=call)
            except RegionMoveRefused as e:
                return {**out, 'outcome': 'refused', 'message': str(e), 'unsaved': False}
            if done.get('flood_restored') or done.get('flood_restore_failed'):
                out['flood_restored'] = bool(done.get('flood_restored'))
        else:
            got = self._repeaters.cli(key, params['command'], FIELD_TIMEOUT, call=call)
            done = region_result(action, params['command'], got['reply'])
        outcome = region_outcome(action, done['reply'], params['name'])
        if not done['ok'] and outcome == 'applied':     # a move whose tree was something else
            outcome = 'failed'
        return {**out, **self._answer(done['reply'], outcome),
                'unsaved': done['dirty'] and outcome == 'applied'}
