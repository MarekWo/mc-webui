"""R8: RepeaterService through the fake radio, and its 2.x dicts on the facade.

The console reaches these without any other test; the dict shapes and error
strings are what the My Repeaters panel shows.
"""
import threading

import pytest
from meshcore.events import Event, EventType

from tests.fakes import LOST, contact, ok

RPT = 'ab' * 32


@pytest.fixture
def rpt(device):
    device.mc.add(contact(RPT, 'Rpt', type=2))
    device.mc.wait_for_event = device.dispatcher.wait_for_event
    ops = []
    device.bus.subscribe(lambda t, p: ops.append((t, p)), topics=[
        'operation.started', 'operation.finished'])
    device.ops = ops
    return device


def answer_login(device, is_admin=True):
    def answer(wait):
        if wait.event_type == EventType.LOGIN_SUCCESS:
            prefix = wait.attribute_filters.get('pubkey_prefix')
            return Event(EventType.LOGIN_SUCCESS,
                         {'pubkey_prefix': prefix, 'is_admin': is_admin, 'permissions': 3},
                         {'pubkey_prefix': prefix})
    device.dispatcher.on_wait = answer


class TestLogin:
    def test_ok_records_the_session(self, rpt):
        answer_login(rpt)
        assert rpt.dm.repeater_login('Rpt', 'pw') == {
            'success': True, 'is_admin': True, 'permissions': 3, 'name': 'Rpt'}
        assert rpt.dm.get_repeater_session(RPT.upper()) == {
            'is_admin': True, 'permissions': 3, 'logged_in_at': rpt.clock.now}

    def test_no_answer_is_a_timeout(self, rpt):
        assert rpt.dm.repeater_login('Rpt', 'pw') == {
            'success': False, 'timeout': True,
            'error': 'No response — repeater unreachable or wrong password'}
        assert rpt.dm._repeater_sessions == {}

    def test_send_refused(self, rpt):
        rpt.commands.reply('send_login', LOST)
        result = rpt.dm.repeater_login('Rpt', 'pw')
        assert result['success'] is False and 'timeout' not in result
        assert result['error'].startswith('Failed to send login: ')

    def test_one_operation_per_call(self, rpt):
        answer_login(rpt)
        rpt.dm.repeater_login('Rpt', 'pw')
        assert [(t, p['kind'], p['state']) for t, p in rpt.ops] == [
            ('operation.started', 'repeater.login', 'running'),
            ('operation.finished', 'repeater.login', 'succeeded')]
        assert 'pw' not in str(rpt.ops)


class TestCli:
    def reply_with(self, rpt, text):
        def send(call):
            rpt.dm.repeaters.offer_cli_reply(RPT[:12], text)
            return ok({'suggested_timeout': 8000})
        rpt.commands.reply('send_cmd', send)

    def test_reply_is_returned(self, rpt):
        self.reply_with(rpt, '> 1.18')
        assert rpt.dm.repeater_cmd_wait('Rpt', 'ver') == {
            'success': True, 'reply': '> 1.18', 'elapsed_ms': 0}
        assert rpt.dm._cli_waiter is None

    def test_reply_from_another_node_is_not_taken(self, rpt):
        def send(call):
            assert rpt.dm.repeaters.offer_cli_reply('cd' * 6, 'other') is False
            return ok()
        rpt.commands.reply('send_cmd', send)
        result = rpt.dm.repeater_cmd_wait('Rpt', 'ver', timeout=0.05)
        assert result == {'success': False, 'timeout': True,
                          'error': 'No reply from repeater within 0s'}

    def test_fire_and_forget(self, rpt):
        assert rpt.dm.repeater_cmd('Rpt', 'advert') == {
            'success': True, 'message': 'Command sent to Rpt: advert'}

    def test_logout(self, rpt):
        rpt.dm._repeater_sessions[RPT] = {'is_admin': True}
        assert rpt.dm.repeater_logout('Rpt') == {'success': True, 'message': 'Logged out of Rpt'}
        assert rpt.dm._repeater_sessions == {}


class TestBinaryRequests:
    def test_data(self, rpt):
        rpt.commands.reply('req_status_sync', {'bat': 4100})
        assert rpt.dm.repeater_req_status('Rpt') == {'success': True, 'data': {'bat': 4100}}

    def test_no_answer_has_no_timeout_flag(self, rpt):
        # pinned new-repeater-timeout-500: the routes answer 500
        rpt.commands.reply('req_telemetry_sync', lambda call: None)
        assert rpt.dm.repeater_req_telemetry('Rpt') == {
            'success': False, 'error': 'No telemetry response (timeout)'}

    def test_mma_passes_the_window(self, rpt):
        rpt.commands.reply('req_mma_sync', [])
        assert rpt.dm.repeater_req_mma('Rpt', 60, 0) == {'success': True, 'data': []}
        assert rpt.commands.called('req_mma_sync')[0].args[1:3] == (60, 0)


class TestRefusals:
    def test_unknown_contact(self, rpt):
        assert rpt.dm.repeater_req_status('Nobody') == {
            'success': False, 'error': 'Contact not found: Nobody'}

    def test_not_connected(self, rpt):
        rpt.dm._connected = False
        assert rpt.dm.repeater_req_clock('Rpt') == {'success': False, 'error': 'Device not connected'}

    def test_busy_sends_nothing(self, rpt, monkeypatch):
        monkeypatch.setattr(rpt.dm.repeaters, 'LOCK_WAIT', 0.01)
        held = threading.Event()
        release = threading.Event()

        def holder():
            with rpt.dm._repeater_lock:
                held.set()
                release.wait(5)
        t = threading.Thread(target=holder)
        t.start()
        held.wait(5)
        try:
            assert rpt.dm.repeater_cmd_wait('Rpt', 'ver') == {
                'success': False, 'busy': True, 'error': 'Another repeater operation is in progress'}
        finally:
            release.set()
            t.join(5)
        assert rpt.commands.called('send_cmd') == []
        assert rpt.ops[-1][1]['error_type'] == 'RepeaterBusy'
