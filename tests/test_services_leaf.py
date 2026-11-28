"""R7 leaf services (clock, device, regions, telemetry) through the fake radio.

The console router reaches most of these and has no tests of its own, so the
service behaviour is pinned here.
"""
import pytest
from meshcore.events import Event, EventType

from tests.fakes import LOST, REFUSED, ok

pytestmark = pytest.mark.usefixtures('device')


def time_event(epoch):
    return Event(EventType.CURRENT_TIME, {'time': int(epoch)})


class TestClockSync:
    def test_clock_behind_is_set_to_host_time(self, device):
        host = int(device.clock.now)
        device.commands.reply('get_time', time_event(host - 120))
        device.loop.run(device.dm.clock.sync_once())
        assert [c.args for c in device.commands.called('set_time')] == [(host,)]

    def test_small_drift_is_left_alone(self, device):
        device.commands.reply('get_time', time_event(device.clock.now - 30))
        device.loop.run(device.dm.clock.sync_once())
        assert device.commands.called('set_time') == []

    def test_clock_ahead_cannot_be_moved_back(self, device):
        device.commands.reply('get_time', time_event(device.clock.now + 600))
        device.loop.run(device.dm.clock.sync_once())
        assert device.commands.called('set_time') == []

    @pytest.mark.parametrize('reply', [LOST, REFUSED, time_event(0)], ids=['lost', 'refused', 'zero'])
    def test_no_usable_device_time_sets_nothing(self, device, reply):
        device.commands.reply('get_time', reply)
        device.loop.run(device.dm.clock.sync_once())
        assert device.commands.called('set_time') == []

    def test_loop_syncs_then_sleeps_an_hour(self, device):
        device.commands.default('get_time', time_event(device.clock.now))
        sleeps = []

        async def stop_after_first(n, delay):
            sleeps.append(delay)
            raise RuntimeError('stop')   # the loop logs and ends
        device.clock.on_sleep = stop_after_first
        device.loop.run(device.dm.clock.loop())
        assert sleeps == [3600]
        assert len(device.commands.called('get_time')) == 1


class TestClockCommands:
    def test_get_clock(self, device):
        device.commands.reply('get_time', time_event(1234))
        assert device.dm.get_clock() == {'success': True, 'data': {'time': 1234}}

    def test_set_clock(self, device):
        assert device.dm.set_clock(1234) == {'success': True, 'message': 'Clock set to 1234'}
        assert [c.args for c in device.commands.called('set_time')] == [(1234,)]

    def test_not_connected(self, device):
        device.dm._connected = False
        assert device.dm.get_clock() == {'success': False, 'error': 'Device not connected'}
        assert device.dm.set_clock(1) == {'success': False, 'error': 'Device not connected'}

    def test_exception_is_the_error(self, device):
        device.commands.reply('get_time', RuntimeError('boom'))
        assert device.dm.get_clock() == {'success': False, 'error': 'boom'}


class TestRegions:
    def region(self, device, name='#waw'):
        return device.dm.regions.create(name)

    def test_set_default_pushes_cmd_63(self, device):
        region = self.region(device)
        stored, warning = device.dm.regions.set_default(region['id'])
        assert warning is None and stored['is_default'] == 1
        frame = device.commands.called('send')[0].args[0]
        assert frame == bytes([63]) + b'#waw'.ljust(31, b'\x00') + bytes.fromhex(region['key_hex'])

    def test_refused_default_is_saved_locally_with_a_warning(self, device):
        region = self.region(device)
        device.commands.reply('send', REFUSED)
        stored, warning = device.dm.regions.set_default(region['id'])
        assert stored['is_default'] == 1
        # a device ERR frame has no 'reason': read as firmware older than 1.15
        assert warning == ('Device did not accept the default scope — this requires firmware '
                           'v1.15 or newer. Your choice is saved locally.')

    def test_lost_reply_reads_as_old_firmware(self, device):
        region = self.region(device)
        device.commands.reply('send', LOST)
        _, warning = device.dm.regions.set_default(region['id'])
        assert warning == ('Device did not accept the default scope — this requires firmware '
                           'v1.15 or newer. Your choice is saved locally.')

    def test_disconnected_default_is_saved_locally(self, device):
        region = self.region(device)
        device.dm._connected = False
        _, warning = device.dm.regions.set_default(region['id'])
        assert warning == 'Device disconnected — choice saved locally; firmware default not updated.'
        assert device.commands.called('send') == []

    def test_deleting_the_default_clears_the_firmware_default(self, device):
        region = self.region(device)
        device.dm.regions.set_default(region['id'])
        assert device.dm.regions.delete(region['id']) is None
        assert device.commands.called('send')[-1].args[0] == bytes([63])
        assert device.db.list_regions() == []

    def test_clear_default_without_a_default_sends_nothing(self, device):
        assert device.dm.regions.clear_default() is None
        assert device.commands.called('send') == []

    def test_unknown_region(self, device):
        from app.services.regions import RegionNotFound
        with pytest.raises(RegionNotFound):
            device.dm.regions.set_default(999)
        with pytest.raises(RegionNotFound):
            device.dm.regions.set_channel_scope(0, 999)

    def test_duplicate_name(self, device):
        from app.services.regions import RegionExists
        self.region(device)
        with pytest.raises(RegionExists):
            self.region(device)


class TestTelemetry:
    LPP = [{'channel': 1, 'type': 'voltage', 'value': 4.1}]

    def add_node(self, device):
        from tests.fakes import contact
        device.mc.add(contact('ab' * 32, name='Sensor'))

    def test_remote_telemetry_data_is_returned(self, device):
        # req_telemetry_sync returns the LPP list itself, not an Event.
        # Until R7 that read as "no response", always.
        self.add_node(device)
        device.commands.reply('req_telemetry_sync', self.LPP)
        assert device.dm.request_telemetry('Sensor') == {'lpp': self.LPP}

    def test_no_answer(self, device):
        self.add_node(device)
        device.commands.reply('req_telemetry_sync', lambda call: None)
        assert device.dm.request_telemetry('Sensor') == {'error': 'No telemetry response (timeout)'}

    def test_unknown_contact(self, device):
        assert device.dm.request_telemetry('Nobody') == {'error': "Contact 'Nobody' not found"}

    def test_not_connected_is_none(self, device):
        device.dm._connected = False
        assert device.dm.request_telemetry('Sensor') is None
        assert device.dm.request_neighbors('Sensor') is None

    def test_neighbours(self, device):
        self.add_node(device)
        table = {'neighbours_count': 1, 'neighbours': [{'pubkey': 'cd' * 4, 'snr': 7.5}]}
        device.commands.reply('req_neighbours_sync', table)
        assert device.dm.request_neighbors('Sensor') == table

    def test_self_telemetry(self, device):
        device.commands.reply('get_self_telemetry',
                              Event(EventType.TELEMETRY_RESPONSE, {'lpp': self.LPP}))
        assert device.dm.get_self_telemetry() == {'success': True, 'data': {'lpp': self.LPP}}


class TestErrorRepliesAreFailures:
    """R7: these used to report success on an ERROR reply (lost or refused)."""

    @pytest.mark.parametrize('reply, text', [(LOST, 'no_event_received'),
                                             (REFUSED, 'ERR_CODE_NOT_FOUND')],
                             ids=['lost', 'refused'])
    @pytest.mark.parametrize('call, command', [
        (lambda dm: dm.get_clock(), 'get_time'),
        (lambda dm: dm.set_clock(1234), 'set_time'),
        (lambda dm: dm.query_device(), 'send_device_query'),
        (lambda dm: dm.get_self_telemetry(), 'get_self_telemetry'),
        (lambda dm: dm.set_flood_scope('#waw'), 'set_flood_scope'),
        (lambda dm: dm.set_param('tx', '10'), 'set_tx_power'),
        (lambda dm: dm.set_param('coords', '52.1,21.0'), 'set_coords'),
        (lambda dm: dm.set_param('radio', '869.5,62.5,8,8'), 'set_radio'),
        (lambda dm: dm.set_param('path_hash_mode', '1'), 'set_path_hash_mode'),
        (lambda dm: dm.set_param('some.var', 'x'), 'set_custom_var'),
        (lambda dm: dm.get_param('custom'), 'get_custom_vars'),
    ], ids=['get_clock', 'set_clock', 'query', 'self_telemetry', 'scope', 'tx', 'coords',
            'radio', 'path_hash_mode', 'custom_var', 'get_custom'])
    def test_error_reply(self, device, call, command, reply, text):
        device.commands.reply(command, reply)
        assert call(device.dm) == {'success': False, 'error': text}

    def test_refused_path_hash_mode_keeps_the_cached_mode(self, device):
        device.commands.reply('set_path_hash_mode', REFUSED)
        device.dm.set_param('path_hash_mode', '2')
        assert device.dm._path_hash_mode == 0

    def test_reboot_still_succeeds_without_a_reply(self, device):
        # the firmware drops the link instead of answering
        device.commands.reply('reboot', LOST)
        assert device.dm.reboot_device() == {'success': True, 'message': 'Device rebooting...'}
