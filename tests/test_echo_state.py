"""T25 (/api/v1 revision 13): an own channel message no repeater echoed is
resent once by the server and marked failed when still nothing comes.

On the real DeviceManager over the fake radio (tests/fakes.py); the echo-check
timers are held by the ``echo_timers`` fixture (conftest.py) and fired here.
"""

import pytest

pytest.importorskip('meshcore', reason='the fake radio is built on meshcore events')

from meshcore.events import EventType  # noqa: E402

from app.services import messaging  # noqa: E402
from app.services.settings import CHANNEL_RESEND_KEY  # noqa: E402
from tests.fakes import REFUSED, Call  # noqa: E402
from tests.test_channel_send_characterization import (  # noqa: E402
    CHANNEL, IDX, SECRET, heard, rx_log, serve_channels)


@pytest.fixture
def radio(device):
    serve_channels(device, {IDX: (CHANNEL, SECRET)})
    device.dm._channel_secrets[IDX] = SECRET
    device.dm._fw_ver_code = 13             # raw resend
    return device


def state(db, msg_id):
    row = db.get_channel_message_by_id(msg_id)
    return row['echo_state'], row['auto_resent']


def send(radio, db):
    msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']
    radio.commands.calls.clear()
    radio.socketio.clear()
    return msg_id, db.get_channel_message_by_id(msg_id)['raw_packet']


def resends(radio):
    return [c for c in radio.commands.calls if c.name == 'send']


def updated(db, msg_id, start):
    return [e for e in db.read_events(start).events
            if e['type'] == 'message.updated' and e['id'] == str(msg_id)]


def test_a_send_waits_for_an_echo(radio, db, echo_timers):
    msg_id, _ = send(radio, db)
    assert state(db, msg_id) == ('waiting', 0)
    assert [s for s, _ in echo_timers.pending] == [messaging.ECHO_WAIT]


def test_an_echo_means_heard_and_nothing_more(radio, db, echo_timers):
    msg_id, raw = send(radio, db)
    radio.receive(rx_log(heard(raw, 'ab')))
    assert state(db, msg_id) == ('heard', 0)
    echo_timers.run()
    assert echo_timers.pending == [] and resends(radio) == []
    assert state(db, msg_id) == ('heard', 0)


def test_no_echo_resends_once_after_the_delay_then_fails(radio, db, echo_timers):
    msg_id, raw = send(radio, db)
    start = db.event_cursor()

    assert echo_timers.run() == [messaging.ECHO_WAIT]     # first window: nothing
    assert state(db, msg_id) == ('waiting', 0) and resends(radio) == []
    assert echo_timers.run() == [10]                      # the default delay
    assert resends(radio) == [Call('send', (bytes([0x41, 0x00]) + bytes.fromhex(raw),
                                            [EventType.OK, EventType.ERROR]), {})]
    assert state(db, msg_id) == ('resent', 1)
    assert echo_timers.run() == [messaging.ECHO_WAIT]     # second window: nothing
    assert state(db, msg_id) == ('failed', 1)
    assert echo_timers.pending == [] and len(resends(radio)) == 1   # never a loop
    assert [e.data for e in radio.socketio.emits if e.event == 'echo_state'] == [
        {'msg_id': msg_id, 'state': 'resent'}, {'msg_id': msg_id, 'state': 'failed'}]
    assert updated(db, msg_id, start)


def test_an_echo_after_the_resend_means_heard(radio, db, echo_timers):
    msg_id, raw = send(radio, db)
    echo_timers.run()
    echo_timers.run()
    radio.receive(rx_log(heard(raw, 'cd')))
    assert state(db, msg_id) == ('heard', 1)
    echo_timers.run()
    assert state(db, msg_id) == ('heard', 1)


def test_a_late_echo_turns_failed_into_heard(radio, db, echo_timers):
    msg_id, raw = send(radio, db)
    for _ in range(3):
        echo_timers.run()
    assert state(db, msg_id)[0] == 'failed'
    radio.receive(rx_log(heard(raw, 'ef')))
    assert state(db, msg_id)[0] == 'heard'


def test_switched_off_fails_after_the_first_window(radio, db, echo_timers):
    db.set_setting_json(CHANNEL_RESEND_KEY, {'enabled': False})
    msg_id, _ = send(radio, db)
    echo_timers.run()
    assert state(db, msg_id) == ('failed', 0)
    assert echo_timers.pending == [] and resends(radio) == []


def test_the_delay_is_a_setting(radio, db, echo_timers):
    db.set_setting_json(CHANNEL_RESEND_KEY, {'delay': 42})
    send(radio, db)
    echo_timers.run()
    assert [s for s, _ in echo_timers.pending] == [42]


def test_old_firmware_fails_without_a_resend(radio, db, echo_timers):
    radio.dm._fw_ver_code = 12
    msg_id, _ = send(radio, db)
    echo_timers.run()
    assert state(db, msg_id) == ('failed', 0) and resends(radio) == []


def test_a_refused_resend_fails(radio, db, echo_timers):
    msg_id, _ = send(radio, db)
    radio.commands.reply('send', REFUSED)
    echo_timers.run()
    echo_timers.run()
    assert state(db, msg_id) == ('failed', 0) and echo_timers.pending == []


def test_a_manual_resend_in_the_first_window_replaces_the_automatic_one(radio, db, echo_timers):
    msg_id, _ = send(radio, db)
    assert radio.dm.resend_channel_message(msg_id)['success']
    assert state(db, msg_id) == ('resent', 0)
    echo_timers.run()           # the first window's check is stale, the resend's is not
    assert state(db, msg_id) == ('failed', 0)
    assert len(resends(radio)) == 1 and echo_timers.pending == []


def test_a_manual_resend_of_a_failed_message_checks_again(radio, db, echo_timers):
    msg_id, raw = send(radio, db)
    for _ in range(3):
        echo_timers.run()
    assert radio.dm.resend_channel_message(msg_id)['success']
    assert state(db, msg_id) == ('resent', 1)
    radio.receive(rx_log(heard(raw, '12')))
    assert state(db, msg_id) == ('heard', 1)


def test_a_manual_resend_of_a_heard_message_stays_heard(radio, db, echo_timers):
    msg_id, raw = send(radio, db)
    radio.receive(rx_log(heard(raw, 'ab')))
    echo_timers.run()
    assert radio.dm.resend_channel_message(msg_id)['success']
    assert state(db, msg_id) == ('heard', 0) and echo_timers.pending == []


def test_a_swapped_database_stops_the_checks(radio, db, echo_timers, monkeypatch):
    msg_id, _ = send(radio, db)
    monkeypatch.setattr(radio.dm.messaging, '_database', lambda: object())
    echo_timers.run()
    assert echo_timers.pending == [] and state(db, msg_id) == ('waiting', 0)


def test_checks_left_by_a_restart_end_as_failed(radio, db, echo_timers):
    left = db.insert_channel_message(IDX, 'me', 'old', 1000, is_own=True, echo_state='waiting')
    other = db.insert_channel_message(IDX, 'me', 'old2', 1001, is_own=True, echo_state='resent')
    watched, _ = send(radio, db)            # a reconnect: this one's checks still run
    assert radio.dm.messaging.sweep_echo_states() == 2
    assert db.get_channel_message_by_id(left)['echo_state'] == 'failed'
    assert db.get_channel_message_by_id(other)['echo_state'] == 'failed'
    assert db.get_channel_message_by_id(watched)['echo_state'] == 'waiting'
