"""R18: RoomService through the fake radio (app/services/rooms.py).

Login on top of the repeater login (role, room clock, saved password),
local logout, posts with the replay-guard timestamp, session state, and the
auto re-login pass. Also the ``room.login`` capability: the password never
reaches an operation record, a bus payload, the journal or the log.
"""
import logging

import pytest

pytest.importorskip('meshcore', reason='the fake radio is built on meshcore events')

from meshcore.events import EventType  # noqa: E402

from app.radio.commands import NotConnected, RadioTimeout  # noqa: E402
from app.services.rooms import (  # noqa: E402
    LoginRequired, NotARoom, ReadOnly, RoomPasswordUnreadable,
)
from tests.fakes import FakeClock, contact, login_success, msg_sent, ok  # noqa: E402

START = FakeClock.START

ROOM = 'e448c6c57203' + 'ab' * 26
RPT = 'cd' * 32
CANARY = 'canary-pw-7'


@pytest.fixture
def room(device, db):
    device.mc.add(contact(ROOM, 'Room', type=3))
    db.upsert_contact(ROOM, name='Room', type=3, source='device')
    device.mc.add(contact(RPT, 'Rpt', type=2))
    device.mc.wait_for_event = device.dispatcher.wait_for_event
    return device


def grant(device, acl=2, permissions=0, server_ts=START - 5):
    def answer(wait):
        if wait.event_type == EventType.LOGIN_SUCCESS:
            return login_success(wait.attribute_filters.get('pubkey_prefix'),
                                 permissions=permissions, acl_permissions=acl,
                                 server_timestamp=server_ts)
    device.dispatcher.on_wait = answer


def sent_passwords(device):
    return [c.args[1] for c in device.commands.called('send_login')]


class TestLogin:
    def test_given_password(self, room, db):
        grant(room, acl=2)
        out = room.dm.rooms.login(ROOM, 'secret')
        assert out == {'role': 'read_write', 'can_post': True,
                       'server_timestamp': START - 5, 'logged_in_at': room.clock.now}
        assert sent_passwords(room) == ['secret']
        row = db.get_room(ROOM)
        assert (row['last_login_role'], row['last_login_server_ts'], row['has_password']) == (
            'read_write', START - 5, False)
        assert room.dm.rooms.session_state(ROOM) == {
            'logged_in': True, 'role': 'read_write', 'logged_in_at': room.clock.now,
            'last_heard': room.clock.now, 'stale': False}

    def test_save_keeps_the_password(self, room, db):
        grant(room)
        out = room.dm.rooms.login(ROOM, 'secret', save=True)
        assert db.get_room_password(ROOM) == 'secret' and 'warning' not in out

    def test_a_guest_only_password_is_not_saved(self, room, db):
        grant(room, acl=0)
        out = room.dm.rooms.login(ROOM, 'wrong', save=True)
        assert db.get_room_password(ROOM) is None
        assert out['warning'].startswith('password_not_saved')

    def test_none_uses_the_saved_password(self, room, db):
        db.set_room_password(ROOM, 'stored')
        grant(room, acl=3)
        assert room.dm.rooms.login(ROOM)['role'] == 'admin'
        assert sent_passwords(room) == ['stored']

    def test_none_without_a_saved_one_is_blank(self, room):
        grant(room, acl=1)
        assert room.dm.rooms.login(ROOM)['role'] == 'read_only'
        assert sent_passwords(room) == ['']

    def test_blank_resumes(self, room, db):
        db.set_room_password(ROOM, 'stored')
        grant(room)
        room.dm.rooms.login(ROOM, '')
        assert sent_passwords(room) == ['']

    def test_unreadable_saved_password(self, room, db, monkeypatch):
        monkeypatch.setattr(db, 'get_room_password', lambda key: '')
        with pytest.raises(RoomPasswordUnreadable):
            room.dm.rooms.login(ROOM)
        assert room.commands.called('send_login') == []

    def test_guest(self, room):
        grant(room, acl=0)
        assert room.dm.rooms.login(ROOM, 'wrong')['can_post'] is False

    def test_legacy_firmware(self, room, db):
        grant(room, acl=None, permissions=0, server_ts=None)
        assert room.dm.rooms.login(ROOM, 'x')['role'] == 'read_write'
        assert db.get_room(ROOM)['last_login_server_ts'] is None

    def test_timeout(self, room, db):
        with pytest.raises(RadioTimeout):
            room.dm.rooms.login(ROOM, 'x')
        assert room.dm.rooms.session_state(ROOM)['logged_in'] is False
        assert db.get_room(ROOM) is None

    def test_not_a_room(self, room):
        with pytest.raises(NotARoom):
            room.dm.rooms.login(RPT, 'x')
        with pytest.raises(NotARoom):
            room.dm.rooms.login('ef' * 32, 'x')

    def test_bad_key(self, room):
        with pytest.raises(ValueError):
            room.dm.rooms.login('xyz', 'x')

    def test_not_connected(self, room):
        room.dm._connected = False
        with pytest.raises(NotConnected):
            room.dm.rooms.login(ROOM, 'x')


class TestLogout:
    def test_local_logout_turns_auto_login_off(self, room, db):
        db.save_room_settings(ROOM, auto_login=True)
        grant(room)
        room.dm.rooms.login(ROOM, 'x')
        room.dm.rooms.logout(ROOM)
        assert len(room.commands.called('send_logout')) == 1
        assert room.dm.repeaters.session(ROOM) is None
        assert db.get_room(ROOM)['auto_login'] is False
        assert room.dm.rooms.session_state(ROOM)['logged_in'] is False

    def test_failed_logout_still_forgets(self, room, db):
        db.save_room_settings(ROOM, auto_login=True)
        room.dm.repeaters.sessions[ROOM] = {'acl_permissions': 2}
        room.commands.reply('send_logout', RadioTimeout('no answer'))
        with pytest.raises(RadioTimeout):
            room.dm.rooms.logout(ROOM)
        assert room.dm.repeaters.session(ROOM) is None
        assert db.get_room(ROOM)['auto_login'] is False

    def test_a_logout_the_radio_never_answered_is_a_radio_timeout(self, room, db):
        """Live, 2026-12-01: a bare TimeoutError of the gateway became a 500."""
        room.dm.repeaters.sessions[ROOM] = {'acl_permissions': 2}
        room.commands.reply('send_logout', TimeoutError())
        with pytest.raises(RadioTimeout):
            room.dm.rooms.logout(ROOM)
        assert room.dm.repeaters.session(ROOM) is None

    def test_offline_logout_still_forgets(self, room, db):
        room.dm.repeaters.sessions[ROOM] = {'acl_permissions': 2}
        room.dm._connected = False
        room.dm.rooms.logout(ROOM)
        assert room.commands.called('send_logout') == []
        assert room.dm.repeaters.session(ROOM) is None
        assert db.get_room(ROOM)['auto_login'] is False


class TestPost:
    def test_needs_a_login(self, room):
        with pytest.raises(LoginRequired):
            room.dm.rooms.post(ROOM, 'hi')
        assert room.commands.called('send_msg') == []

    def test_guest_cannot_post(self, room):
        grant(room, acl=0)
        room.dm.rooms.login(ROOM, 'x')
        with pytest.raises(ReadOnly):
            room.dm.rooms.post(ROOM, 'hi')
        assert room.commands.called('send_msg') == []

    @pytest.mark.parametrize('acl', [1, 2, 3])
    def test_posting_roles(self, room, acl):
        grant(room, acl=acl)
        room.dm.rooms.login(ROOM, 'x')
        room.commands.reply('send_msg', msg_sent('00000001'))
        assert room.dm.rooms.post(ROOM, 'hi')['success'] is True

    def test_timestamps_never_repeat(self, room, db):
        grant(room)
        room.dm.rooms.login(ROOM, 'x')
        for i in range(3):
            room.commands.reply('send_msg', msg_sent(f'0000000{i + 1}'))
            room.dm.rooms.post(ROOM, f'post {i}')
        stamps = [c.kwargs['timestamp'] for c in room.commands.called('send_msg')]
        # No radio clock reading: the host clock; the login took START (+1 margin)
        assert stamps == [int(START) + 2, int(START) + 3, int(START) + 4]

    def test_radio_clock_ahead(self, room):
        # The room compares against OUR radio's clock: a radio 500 s ahead of
        # the host must post above the login it stamped, not at host time
        grant(room)
        room.commands.reply('get_time', ok({'time': int(START) + 500}))
        room.dm.rooms.login(ROOM, 'x')
        room.commands.reply('send_msg', msg_sent('00000001'))
        room.dm.rooms.post(ROOM, 'p')
        assert room.commands.called('send_msg')[0].kwargs['timestamp'] == int(START) + 502
        room.clock.advance(100)
        room.commands.reply('send_msg', msg_sent('00000002'))
        room.dm.rooms.post(ROOM, 'q')
        assert room.commands.called('send_msg')[1].kwargs['timestamp'] == int(START) + 600

    def test_radio_clock_behind(self, room):
        grant(room)
        room.commands.reply('get_time', ok({'time': int(START) - 50}))
        room.dm.rooms.login(ROOM, 'x')
        assert room.dm.rooms.next_timestamp(ROOM) == int(START) - 48
        room.clock.advance(60)
        assert room.dm.rooms.next_timestamp(ROOM) == int(START) + 10

    def test_console_login_floor(self, room):
        room.dm.repeaters.sessions[ROOM] = {'acl_permissions': 2,
                                             'logged_in_at': room.clock.now + 30}
        assert room.dm.rooms.next_timestamp(ROOM) == int(START) + 32

    def test_2x_dm_route_to_a_room_is_stamped(self, room):
        grant(room)
        room.commands.reply('get_time', ok({'time': int(START) + 500}))
        room.dm.rooms.login(ROOM, 'x')
        room.commands.reply('send_msg', msg_sent('00000001'), msg_sent('00000002'))
        assert room.dm.send_dm(ROOM[:12], 'via 2.x')['success'] is True
        assert room.commands.called('send_msg')[0].kwargs['timestamp'] == int(START) + 502
        room.mc.add(contact('c1' * 32, 'Kosu', type=1))
        room.dm.send_dm('c1' * 32, 'plain')
        assert room.commands.called('send_msg')[1].kwargs['timestamp'] == int(START)


class TestSessionState:
    def test_heard_and_stale(self, room):
        grant(room)
        room.dm.rooms.login(ROOM, 'x')
        room.dm.rooms.mark_stale()
        assert room.dm.rooms.session_state(ROOM)['stale'] is True
        room.clock.advance(30)
        room.dm.rooms.heard(ROOM)
        state = room.dm.rooms.session_state(ROOM)
        assert (state['stale'], state['last_heard']) == (False, room.clock.now)

    def test_console_login_counts(self, room):
        # A 2.x console login records the session in RepeaterService only
        room.dm.repeaters.sessions[ROOM] = {'permissions': 0, 'acl_permissions': 1}
        assert room.dm.rooms.session_state(ROOM)['role'] == 'read_only'
        assert room.dm.rooms.can_post(ROOM) is True

    def test_backlog(self, room):
        rooms = room.dm.rooms
        assert rooms.is_backlog(ROOM, 100) is False                 # no login at all
        assert rooms.is_backlog(ROOM, 100, saved_server_ts=1000) is True
        room.dm.repeaters.sessions[ROOM] = {'server_timestamp': 1000}
        assert rooms.is_backlog(ROOM, 939) is True
        assert rooms.is_backlog(ROOM, 940) is False
        room.dm.repeaters.sessions[ROOM] = {'server_timestamp': None}
        assert rooms.is_backlog(ROOM, 1) is False


class TestRelogin:
    def test_pass_logs_in_auto_rooms_with_a_password(self, room, db):
        other = 'fe' * 32
        room.mc.add(contact(other, 'Room2', type=3))
        db.save_room_settings(ROOM, auto_login=True)
        db.set_room_password(ROOM, 'stored')
        db.save_room_settings(other, auto_login=True)          # no password: skipped
        db.set_room_password(RPT, 'x')                         # auto_login off: skipped
        grant(room)
        room.dm.rooms.spacing = 0
        assert room.dm.rooms.relogin_pass() == 1
        assert sent_passwords(room) == ['stored']
        assert room.dm.repeaters.session(ROOM) is not None

    def test_a_failure_keeps_auto_login(self, room, db):
        db.save_room_settings(ROOM, auto_login=True)
        db.set_room_password(ROOM, 'stored')
        room.dm.rooms.spacing = 0
        assert room.dm.rooms.relogin_pass() == 0            # no answer
        assert db.get_room(ROOM)['auto_login'] is True

    def test_one_pass_per_gap_and_recent_sessions_skipped(self, room, db):
        db.save_room_settings(ROOM, auto_login=True)
        db.set_room_password(ROOM, 'stored')
        grant(room)
        room.dm.rooms.spacing = 0
        assert room.dm.rooms.relogin_pass() == 1
        room.clock.advance(60)
        assert room.dm.rooms.relogin_pass() == 0              # flapping: too soon
        room.clock.advance(600)
        room.dm.repeaters.sessions[ROOM]['logged_in_at'] = room.clock.now - 30
        assert room.dm.rooms.relogin_pass() == 0              # a recent session
        assert len(room.commands.called('send_login')) == 1

    def test_logout_during_a_pass_wins(self, room, db):
        db.save_room_settings(ROOM, auto_login=True)
        db.set_room_password(ROOM, 'stored')
        db.save_room_settings(ROOM, auto_login=False)       # what a logout writes first
        room.dm.rooms.spacing = 0
        assert room.dm.rooms.relogin_pass() == 0
        assert room.commands.called('send_login') == []

    def test_a_newer_pass_stops_an_older_one(self, room, db):
        db.save_room_settings(ROOM, auto_login=True)
        db.set_room_password(ROOM, 'stored')
        room.dm.rooms._gen = 5
        assert room.dm.rooms.relogin_pass(gen=4) == 0
        assert room.commands.called('send_login') == []

    def test_disconnected_does_nothing(self, room, db):
        db.save_room_settings(ROOM, auto_login=True)
        db.set_room_password(ROOM, 'stored')
        room.dm._connected = False
        assert room.dm.rooms.relogin_pass() == 0

    def test_on_disconnect_sessions_are_stale(self, room):
        grant(room)
        room.dm.rooms.login(ROOM, 'x')
        room.dm.rooms.mark_stale()
        assert room.dm.rooms.session_state(ROOM)['stale'] is True

    def test_periodic_off(self, room):
        assert room.dm.rooms.start_periodic(0) is False


class TestCapability:
    def test_room_login_operation_keeps_the_password_out(self, room, db, caplog):
        caplog.set_level(logging.DEBUG)
        bus = []
        room.bus.subscribe(lambda t, p: bus.append((t, p)), topics=[
            'operation.started', 'operation.progress', 'operation.finished'])
        journal = []
        room.dm.operations.on_finished = journal.append
        grant(room, acl=3)
        op = room.dm.capabilities.start('room.login', {'public_key': ROOM.upper(),
                                                       'password': CANARY, 'save': True})
        room.dm.operations.wait(op.id, 10)
        result = room.dm.operations.result(op.id)
        assert result['state'] == 'succeeded' and result['target'] == ROOM
        assert result['result']['role'] == 'admin'
        assert db.get_room_password(ROOM) == CANARY
        for blob in (op.public(), result, bus, journal, caplog.text):
            assert CANARY not in str(blob)

    def test_failed_login_hides_the_error_text(self, room):
        op = room.dm.capabilities.start('room.login', {'public_key': ROOM, 'password': CANARY})
        room.dm.operations.wait(op.id, 10)
        out = room.dm.operations.result(op.id)
        assert (out['state'], out['error_type']) == ('failed', 'RadioTimeout')
        assert CANARY not in str(out)

    @pytest.mark.parametrize('params', [
        {}, {'public_key': 'xyz'}, {'public_key': ROOM, 'password': 5},
        {'public_key': ROOM, 'save': 'yes'}, {'public_key': ROOM, 'save': True},
        {'public_key': ROOM, 'password': 'x' * 65},
    ])
    def test_validation(self, room, params):
        with pytest.raises(ValueError) as exc:
            room.dm.capabilities.start('room.login', params)
        assert CANARY not in str(exc.value)

    def test_password_is_not_echoed(self, room):
        with pytest.raises(ValueError) as exc:
            room.dm.capabilities.start('room.login', {'public_key': ROOM,
                                                      'password': CANARY * 10})
        assert CANARY not in str(exc.value)
