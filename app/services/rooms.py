"""Room server sessions and posts (stage 3, R18). No Flask here.

A room server is a type-3 contact. Logging in is a repeater login
(RepeaterService.login: the same request slot, the same ``sessions`` dict);
this service adds what a room needs on top:

- ``login(pk, password=None, save=False)``: None = the saved password (none
  saved: a blank one, which resumes an existing ACL entry), '' = blank, a
  string = that one. The granted role (app/domain/rooms.py) and the room's
  clock are stored with ``update_room_login``. A wrong password and an
  unreachable room look the same (RadioTimeout), except that a room with
  ``allow.read.only`` grants role 0 (guest) to any password.
- ``logout(pk)``: the companion's CMD_LOGOUT is local only (the room keeps
  the ACL entry and may still push), so logout also switches auto-login off
  (Marek, 2026-11-29). Posts that still arrive are stored.
- ``post(pk, text)``: refused before anything is sent when there is no
  session (LoginRequired) or the role cannot post (ReadOnly: the firmware
  drops a guest's post without an ACK, so the retry engine would burn its
  attempts). The timestamp is max(now, previous + 1) per room: the room
  drops (but ACKs) a post whose timestamp repeats the previous one.
- Session state beyond the login (last heard, stale after a radio
  disconnect) lives here, not in RepeaterService.sessions, which the 2.x
  session route serves as is.
- Auto re-login of rooms with ``auto_login`` on and a saved password: after
  every connect and every ``MC_ROOM_RELOGIN_HOURS`` hours, on a worker
  thread (a login blocks for up to 75 s), one room at a time, spaced apart.

The password is a call argument only: never logged, never in an operation's
target, result or error (the ``room.login`` capability is ``sensitive``).
"""
import logging
import threading
import time
from typing import Callable, Dict, Optional

from app.domain.rooms import can_post, role_from_login
from app.storage.radio_db.rooms import room_key

logger = logging.getLogger(__name__)

ROOM_TYPE = 3
# A post older than the login by more than this is the room's backlog burst
BACKLOG_SLACK_SEC = 60
RELOGIN_SPACING_SEC = 5.0
CONNECT_DELAY_SEC = 5.0


class NotARoom(LookupError):
    """The key names no room server contact on the radio."""


class LoginRequired(Exception):
    """Posting needs a login first."""


class ReadOnly(Exception):
    """The session's role cannot post (the room would drop it without an ACK)."""


class RoomPasswordUnreadable(Exception):
    """The saved password was sealed under another instance key."""


class RoomService:

    def __init__(self, radio, repeaters, db: Callable, clock: Callable[[], float] = None):
        self._radio = radio              # the DeviceManager facade
        self._repeaters = repeaters      # RepeaterService: sessions, lock, login
        self._db = db                    # callable -> Database
        self._clock = clock
        self._lock = threading.Lock()    # guards _state and _last_post_ts
        self._state: Dict[str, dict] = {}        # pk -> {last_heard, stale}
        self._last_post_ts: Dict[str, int] = {}
        self._gen = 0                    # bumped per re-login pass: a newer pass stops an older one
        self._stop = threading.Event()
        self._timer: Optional[threading.Thread] = None
        self.spacing = RELOGIN_SPACING_SEC

    def _now(self) -> float:
        return self._clock() if self._clock else time.time()

    # -- the room contact -------------------------------------------------

    def _room_contact(self, key: str) -> dict:
        find = getattr(self._radio, 'find_contact', None)
        contact, _err = find(key) if find else (None, None)
        if not contact or (contact.get('public_key') or '').lower() != key:
            raise NotARoom(f'No room server {key[:12]} on the radio')
        if contact.get('type') != ROOM_TYPE:
            raise NotARoom(f'{key[:12]} is not a room server')
        return contact

    # -- login / logout -----------------------------------------------------

    def login(self, public_key: str, password: Optional[str] = None, save: bool = False) -> dict:
        """Log in; returns {role, can_post, server_timestamp, logged_in_at}.
        Raises NotARoom, RoomPasswordUnreadable, RadioTimeout (no answer: an
        unreachable room or a wrong password), NotConnected."""
        key = room_key(public_key)
        if not getattr(self._radio, 'is_connected', False):
            from app.radio.commands import NotConnected
            raise NotConnected('Device not connected')
        self._room_contact(key)
        given = password
        if password is None:
            saved = self._db().get_room_password(key)
            if saved == '':
                raise RoomPasswordUnreadable(
                    'The saved room password cannot be read (another instance key); '
                    'log in with the password once more')
            password = saved or ''
        result = self._repeaters.login(key, password)
        role = role_from_login(result)
        now = self._now()
        with self._lock:
            self._state[key] = {'last_heard': now, 'stale': False}
        db = self._db()
        db.update_room_login(key, int(now), role, result.get('server_timestamp'))
        if save and given:
            db.set_room_password(key, given)
        logger.info(f"Room {key[:12]}: logged in as {role}")
        session = self._repeaters.session(key) or {}
        return {'role': role, 'can_post': can_post(role),
                'server_timestamp': result.get('server_timestamp'),
                'logged_in_at': session.get('logged_in_at')}

    def logout(self, public_key: str) -> None:
        """Local logout (when connected), drop the session, auto-login off."""
        key = room_key(public_key)
        try:
            if getattr(self._radio, 'is_connected', False):
                try:
                    self._repeaters.logout(key)
                except LookupError:
                    pass
        finally:
            # Even when the radio refused or timed out: logout means no
            # session and no auto re-login here
            self._repeaters.sessions.pop(key, None)
            with self._lock:
                self._state.pop(key, None)
            self._db().save_room_settings(key, auto_login=False)

    # -- posting --------------------------------------------------------------

    def post(self, public_key: str, text: str) -> dict:
        """Send a post through the DM path (delivery, ACK and retries as for
        any DM); returns the facade's send_dm result dict."""
        key = room_key(public_key)
        session = self._repeaters.session(key)
        if session is None:
            raise LoginRequired('Log in to the room before posting')
        role = role_from_login(session)
        if not can_post(role):
            raise ReadOnly(f'The room granted the {role} role, which cannot post')
        with self._lock:
            ts = max(int(self._now()), self._last_post_ts.get(key, 0) + 1)
            self._last_post_ts[key] = ts
        return self._radio.send_dm(key, text, timestamp=ts)

    # -- session state ----------------------------------------------------------

    def session_state(self, public_key: str) -> dict:
        key = room_key(public_key)
        session = self._repeaters.session(key)
        with self._lock:
            mine = dict(self._state.get(key) or {})
        if session is None:
            return {'logged_in': False, 'role': None, 'logged_in_at': None,
                    'last_heard': mine.get('last_heard'), 'stale': False}
        return {'logged_in': True, 'role': role_from_login(session),
                'logged_in_at': session.get('logged_in_at'),
                'last_heard': mine.get('last_heard'), 'stale': bool(mine.get('stale'))}

    def can_post(self, public_key: str) -> bool:
        session = self._repeaters.session(room_key(public_key))
        return session is not None and can_post(role_from_login(session))

    def heard(self, public_key: str) -> None:
        """A post (or any text) arrived from the room: it still pushes to us."""
        key = (public_key or '').lower()
        with self._lock:
            self._state[key] = {'last_heard': self._now(), 'stale': False}

    def mark_stale(self) -> None:
        """The radio connection went away: the room may have stopped pushing."""
        with self._lock:
            for state in self._state.values():
                state['stale'] = True
            for key in list(self._repeaters.sessions):
                self._state.setdefault(key, {'last_heard': None})['stale'] = True

    def is_backlog(self, public_key: str, sender_ts, saved_server_ts=None) -> bool:
        """True for a post the room re-sends right after a login (older than
        the login by more than BACKLOG_SLACK_SEC on the room's clock). The
        live session's server time first (the burst can beat the database
        write), then the saved one; neither (old firmware): never."""
        session = self._repeaters.session((public_key or '').lower()) or {}
        server_ts = session.get('server_timestamp') or saved_server_ts
        if not isinstance(sender_ts, int) or not isinstance(server_ts, int):
            return False
        return sender_ts < server_ts - BACKLOG_SLACK_SEC

    # -- auto re-login --------------------------------------------------------------

    def on_connected(self) -> None:
        """Called at the end of every successful connect (on the radio loop):
        earlier sessions are stale, and a re-login pass starts off the loop."""
        self.mark_stale()
        self._start_pass(CONNECT_DELAY_SEC)

    def _start_pass(self, delay: float) -> None:
        with self._lock:
            self._gen += 1
            gen = self._gen
        threading.Thread(target=self.relogin_pass, args=(gen, delay), name='room-relogin',
                         daemon=True).start()

    def _candidates(self):
        try:
            rooms = self._db().get_rooms() or []
        except Exception as e:
            logger.warning(f"Room re-login: rooms not readable: {e}")
            return []
        return [r['public_key'] for r in rooms if r.get('auto_login') and r.get('has_password')]

    def relogin_pass(self, gen: Optional[int] = None, delay: float = 0.0) -> int:
        """Log in again to every auto-login room with a saved password, one at
        a time. Stops when a newer pass starts or the radio goes away.
        Returns the number of successful logins."""
        if delay and self._stop.wait(delay):
            return 0
        done = 0
        for i, key in enumerate(self._candidates()):
            if gen is not None and gen != self._gen:
                return done
            if self._stop.is_set() or not getattr(self._radio, 'is_connected', False):
                return done
            if i and self.spacing and self._stop.wait(self.spacing):
                return done
            try:
                self.login(key)
                done += 1
            except Exception as e:
                # Never switch auto-login off here: a timeout is often just range
                logger.warning(f"Room {key[:12]}: auto re-login failed "
                               f"({type(e).__name__}: {e})")
        return done

    def start_periodic(self, hours: float) -> bool:
        """Re-login every ``hours`` hours on a daemon thread; 0 = off."""
        if not hours or hours <= 0 or self._timer is not None:
            return False
        interval = float(hours) * 3600.0

        def run():
            while not self._stop.wait(interval):
                if getattr(self._radio, 'is_connected', False):
                    with self._lock:
                        self._gen += 1
                        gen = self._gen
                    try:
                        self.relogin_pass(gen)
                    except Exception as e:
                        logger.warning(f"Room re-login pass failed: {e}")
        self._timer = threading.Thread(target=run, name='room-relogin-timer', daemon=True)
        self._timer.start()
        logger.info(f"Room auto re-login every {hours:g} h")
        return True

    def stop(self) -> None:
        self._stop.set()
