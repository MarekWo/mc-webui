"""
Unit tests for commands the device answers with an ERROR event.

meshcore does not raise when a command fails: it returns an Event of type
ERROR, either a device ERR frame or {'reason': 'no_event_received'} when the
reply never arrived. These tests cover the places that used to read such a
reply as success.

Run: python -m pytest tests/test_device_errors.py -v
"""

from types import SimpleNamespace

import pytest

from tests.fakes import bus_for

pytest.importorskip('meshcore', reason='app.device_manager needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.device_manager import DeviceManager  # noqa: E402

SECRET = '5c' * 16
SCOPE_KEY = 'a7' * 16

OK = Event(EventType.OK, {})
LOST = Event(EventType.ERROR, {'reason': 'no_event_received'})
REFUSED = Event(EventType.ERROR, {'error_code': 1, 'code_string': 'ERR_CODE_UNSUPPORTED_CMD'})


def _command(name):
    def method(self, *args, **kwargs):
        return (name, args)
    return method


class FakeFirmware:
    """Answers each command with the reply scripted for it."""

    def __init__(self):
        self.replies = {}       # command name -> event, or a list with one event per call
        self.calls = []

    set_flood_scope = _command('set_flood_scope')
    send_chan_msg = _command('send_chan_msg')
    get_bat = _command('get_bat')
    set_channel = _command('set_channel')

    def run(self, command):
        name = command[0]
        self.calls.append(name)
        reply = self.replies.get(name, OK)
        if isinstance(reply, list):
            reply = reply.pop(0)
        return reply


class FakeDB:
    def __init__(self):
        self.messages = []
        self.scope = None
        self.deleted_channels = []

    def get_channel_scope(self, channel_idx):
        return self.scope

    def insert_channel_message(self, **kwargs):
        self.messages.append(kwargs)
        return len(self.messages)

    def update_message_raw_packet(self, msg_id, raw_packet):
        pass

    def delete_channel(self, idx):
        self.deleted_channels.append(idx)
        return True


class FakeSocketIO:
    def __init__(self):
        self.emitted = []

    def emit(self, event, data, namespace=None):
        self.emitted.append((event, data))


@pytest.fixture
def firmware():
    return FakeFirmware()


@pytest.fixture
def dm(firmware):
    sio = FakeSocketIO()
    manager = DeviceManager(config=SimpleNamespace(MC_DEVICE_NAME='auto'),
                            db=FakeDB(), events=bus_for(sio))
    manager.sio = sio                 # what the bus forwarded to Socket.IO
    manager.mc = SimpleNamespace(commands=firmware)
    manager._connected = True
    manager._device_name = 'MarWoj'
    manager._channel_secrets = {4: SECRET}
    manager.execute = lambda command, timeout=None: firmware.run(command)
    manager._refresh_channel_secret = lambda channel_idx: SECRET
    manager.force_reconnect = lambda: False
    return manager


# ================================================================
# Region scope
# ================================================================

class TestSetFloodScopeKey:
    def test_ok_reply_is_success(self, dm):
        assert dm.set_flood_scope_key(SCOPE_KEY) == {'success': True}

    def test_refused_scope_is_a_failure(self, dm, firmware):
        firmware.replies['set_flood_scope'] = REFUSED

        result = dm.set_flood_scope_key(SCOPE_KEY)

        assert result['success'] is False
        assert 'ERR_CODE_UNSUPPORTED_CMD' in result['error']
        assert not result.get('timed_out')

    def test_lost_reply_is_reported_as_a_timeout(self, dm, firmware):
        """The caller recovers from a degraded link by reconnecting, and it
        recognises that case by timed_out."""
        firmware.replies['set_flood_scope'] = LOST

        result = dm.set_flood_scope_key(SCOPE_KEY)

        assert result['success'] is False
        assert result['timed_out'] is True

    def test_lost_reply_when_clearing_is_a_timeout_too(self, dm, firmware):
        firmware.replies['set_flood_scope'] = LOST

        assert dm.set_flood_scope_key(None)['timed_out'] is True

    def test_refused_clear_is_success(self, dm, firmware):
        """Firmware without scope support refuses the command; there is no
        scope to clear then, and unscoped channels must keep sending."""
        firmware.replies['set_flood_scope'] = REFUSED

        assert dm.set_flood_scope_key(None) == {'success': True}


# ================================================================
# Channel send
# ================================================================

class TestSendChannelMessage:
    def test_accepted_message_is_stored(self, dm):
        result = dm.send_channel_message(4, 'hello')

        assert result['success'] is True
        assert [m['content'] for m in dm.db.messages] == ['hello']

    @pytest.mark.parametrize('reply', [REFUSED, LOST, None])
    def test_failed_send_is_not_stored_as_sent(self, dm, firmware, reply):
        firmware.replies['send_chan_msg'] = [reply]

        result = dm.send_channel_message(4, 'never left')

        assert result['success'] is False
        assert 'Device did not accept the message' in result['error']
        assert dm.db.messages == []
        assert dm.sio.emitted == []
        assert dm._pending_echoes == []

    def test_message_is_not_sent_when_the_scope_was_refused(self, dm, firmware):
        """Sending anyway would put the message on air under whatever scope
        the previous send left in the firmware."""
        dm.db.scope = {'name': '#marwoj', 'key_hex': SCOPE_KEY}
        firmware.replies['set_flood_scope'] = REFUSED

        result = dm.send_channel_message(4, 'wrong region')

        assert result['success'] is False
        assert '#marwoj' in result['error']
        assert 'send_chan_msg' not in firmware.calls
        assert dm.db.messages == []

    def test_lost_scope_reply_triggers_one_reconnect_and_retry(self, dm, firmware):
        reconnects = []
        dm.force_reconnect = lambda: reconnects.append(1) or True
        firmware.replies['set_flood_scope'] = [LOST, OK]

        result = dm.send_channel_message(4, 'after reconnect')

        assert result['success'] is True
        assert reconnects == [1]
        assert firmware.calls == ['set_flood_scope', 'set_flood_scope', 'send_chan_msg']


# ================================================================
# Battery
# ================================================================

class TestGetBattery:
    def test_battery_reply_is_returned(self, dm, firmware):
        """Regression: the reply was tested for a 'data' attribute that Event
        does not have, so this always returned None."""
        firmware.replies['get_bat'] = Event(EventType.BATTERY, {'level': 4012})
        dm._consecutive_stats_failures = 2

        assert dm.get_battery() == {'level': 4012}
        assert dm._consecutive_stats_failures == 0

    @pytest.mark.parametrize('reply', [REFUSED, LOST, None])
    def test_error_reply_is_not_battery_data(self, dm, firmware, reply):
        firmware.replies['get_bat'] = [reply]

        assert dm.get_battery() is None
