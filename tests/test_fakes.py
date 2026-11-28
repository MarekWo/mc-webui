"""
Self-tests for the shared doubles in tests/fakes.py (audit T6).

They pin the properties the characterization tests rely on: virtual time,
scripted replies including ERROR, and that an answered wait goes through the
real meshcore dispatcher so subscribed handlers run as in production.

Run: python -m pytest tests/test_fakes.py -v
"""

import pytest

pytest.importorskip('meshcore', reason='the fakes are built on meshcore events')

from meshcore.events import EventType  # noqa: E402

from tests.fakes import LOST, FakeClock, ack, msg_sent  # noqa: E402


def test_commands_record_calls_and_return_scripted_replies(device):
    device.commands.reply('send_msg', LOST)
    first = device.loop.run(device.commands.send_msg('c', 'hi', timestamp=1, attempt=0))
    second = device.loop.run(device.commands.send_msg('c', 'hi', timestamp=1, attempt=1))
    other = device.loop.run(device.commands.reset_path('c'))

    assert first.type == EventType.ERROR
    assert second.type == EventType.MSG_SENT
    assert second.payload['expected_ack'] == bytes.fromhex(device.commands.ack_code(1))
    assert other.type == EventType.OK
    assert [c.kwargs['attempt'] for c in device.commands.called('send_msg')] == [0, 1]


def test_raised_reply(device):
    device.commands.reply('get_bat', ConnectionError('gone'))
    with pytest.raises(ConnectionError):
        device.loop.run(device.commands.get_bat())


def test_unanswered_wait_returns_none_on_virtual_time(device):
    start = device.clock.now
    result = device.loop.run(device.dispatcher.wait_for_event(
        EventType.ACK, attribute_filters={'code': 'a0000001'}, timeout=36))
    assert result is None
    assert device.clock.now == start + 36
    assert device.dispatcher.waits[0].timeout == 36


def test_answered_wait_goes_through_subscribed_handlers(device, db):
    device.dispatcher.ack_wait(1)
    result = device.loop.run(device.dispatcher.wait_for_event(
        EventType.ACK, attribute_filters={'code': 'a0000001'}, timeout=36))
    device.settle()
    assert result.payload['code'] == 'a0000001'
    # DeviceManager._on_ack saw the same push and stored it
    assert db.get_ack_for_dm('a0000001') is not None


def test_non_matching_answer_times_out(device, monkeypatch):
    monkeypatch.setattr(type(device.dispatcher), 'SETTLE_TIMEOUT', 0.05)
    device.dispatcher.answer(1, lambda w: ack('ffffffff'))
    result = device.loop.run(device.dispatcher.wait_for_event(
        EventType.ACK, attribute_filters={'code': 'a0000001'}, timeout=10))
    assert result is None


def test_clock_patches_only_the_device_manager_module(device):
    import asyncio
    import time

    import app.device_manager as dm_module
    assert dm_module.time.time() == FakeClock.START
    assert time.time() != FakeClock.START
    assert asyncio.sleep is not dm_module.asyncio.sleep
    device.loop.run(dm_module.asyncio.sleep(60))
    assert device.clock.sleeps == [60]
    assert dm_module.time.time() == FakeClock.START + 60


def test_socketio_records_emits(device):
    device.socketio.emit('ack', {'dm_id': 1}, namespace='/chat')
    assert device.socketio.events('ack') == [{'dm_id': 1}]
    assert device.socketio.emits[0].namespace == '/chat'


def test_msg_sent_shape_matches_the_library():
    event = msg_sent('a0000001', suggested_timeout=5000)
    assert event.payload == {'type': 0, 'expected_ack': b'\xa0\x00\x00\x01',
                             'suggested_timeout': 5000}
    assert event.attributes['expected_ack'] == 'a0000001'
