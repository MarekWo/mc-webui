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
            'success': True, 'is_admin': True, 'permissions': 3, 'acl_permissions': None,
            'server_timestamp': None, 'fw_ver_level': None, 'name': 'Rpt'}
        assert rpt.dm.get_repeater_session(RPT.upper()) == {
            'is_admin': True, 'permissions': 3, 'acl_permissions': None,
            'server_timestamp': None, 'fw_ver_level': None, 'logged_in_at': rpt.clock.now}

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


def cli_replies(rpt, answers):
    """send_cmd answers each CLI text from ``answers`` (missing: no reply)."""
    sent = []

    def send(call):
        cmd = call.args[1]
        sent.append(cmd)
        if cmd in answers:
            rpt.dm.repeaters.offer_cli_reply(RPT[:12], answers[cmd])
        return ok()
    rpt.commands.default('send_cmd', send)
    return sent


class TestSettingsBatches:
    def test_read_classifies_each_field(self, rpt):
        cli_replies(rpt, {'get name': '> Rpt', 'get guest.password': '??: guest.password'})
        result = rpt.dm.repeater_settings_read('Rpt', ('name', 'guest.password'))
        assert result == {'success': True, 'values': {'name': 'Rpt'},
                          'errors': {}, 'unsupported': {'guest.password': '??: guest.password'}}

    def test_a_busy_lock_fails_every_remaining_field(self, rpt, monkeypatch):
        from app.services.repeaters import RepeaterBusy
        calls = []

        def busy(*a, **k):
            calls.append(a)
            raise RepeaterBusy()
        monkeypatch.setattr(rpt.dm.repeaters, 'cli', busy)
        result = rpt.dm.repeater_settings_read('Rpt', ('name', 'tx', 'lat'))
        assert len(calls) == 1
        assert set(result['errors']) == {'name', 'tx', 'lat'}
        assert set(result['errors'].values()) == {'Another repeater operation is in progress'}

    def test_apply(self, rpt):
        sent = cli_replies(rpt, {'set tx 20': 'OK', 'password s3': 'password now: s3',
                                 'set cad 1': 'OK - reboot to apply', 'set owner.info a b': 'OK'})
        result = rpt.dm.repeater_settings_apply(
            'Rpt', {'tx': '20', 'password': 's3', 'cad': '1', 'name': '  ', 'owner.info': 'a\nb'})
        r = result['results']
        assert r['tx']['status'] == 'ok' and r['password']['status'] == 'ok'
        assert r['cad']['status'] == 'reboot_required'
        assert r['name'] == {'status': 'failed', 'error': 'Empty value not allowed'}
        assert 'set owner.info a b' in sent

    def test_progress_carries_no_values(self, rpt):
        events = []
        cli_replies(rpt, {'get guest.password': '> hunter2'})
        rpt.dm.repeaters.read_settings('Rpt', ('guest.password',),
                                       progress=lambda **i: events.append(i))
        assert events == [{'field': 'guest.password', 'status': 'value'}]


TREE = '*^ F\n pl F\n  kra\n de F\n'


@pytest.fixture
def no_wait(monkeypatch):
    """A missing reply is missing at once, not after 10 s and more."""
    from app.services.repeaters import RepeaterService
    monkeypatch.setattr(RepeaterService, '_wait_reply',
                        staticmethod(lambda event, seconds, call: event.is_set()))


class TestRegions:
    def test_read_tree_and_default(self, rpt):
        cli_replies(rpt, {'region': TREE, 'region default': ' default scope is #pl'})
        result = rpt.dm.repeater_regions_read('Rpt')
        assert result['success'] and result['default_scope'] == 'pl'
        assert [e['name'] for e in result['entries']][:2] == ['*', 'pl']

    def test_err_tree_is_refused(self, rpt):
        cli_replies(rpt, {'region': 'Err - busy'})
        assert rpt.dm.repeater_regions_read('Rpt') == {
            'success': False, 'error': 'Err - busy', 'refused': True}

    def test_null_default(self, rpt):
        cli_replies(rpt, {'region': TREE, 'region default': ' default scope is <null>'})
        assert rpt.dm.repeater_regions_read('Rpt')['default_scope'] is None

    def test_move_into_a_descendant_is_refused_before_any_put(self, rpt):
        sent = cli_replies(rpt, {'region': TREE})
        result = rpt.dm.repeater_region_move('Rpt', 'pl', 'kra')
        assert result == {'success': False, 'invalid': True,
                          'error': 'pl cannot be moved into kra, which is already nested under it'}
        assert sent == ['region']

    def test_moving_a_denied_region_restores_the_deny(self, rpt):
        sent = cli_replies(rpt, {'region': TREE, 'region put kra de': 'OK - (flood allowed)',
                                 'region denyf kra': 'OK'})
        result = rpt.dm.repeater_region_move('Rpt', 'kra', 'de')
        assert result['ok'] and result['flood_restored'] is True
        assert sent == ['region', 'region put kra de', 'region denyf kra']

    def test_failed_restore_is_reported(self, rpt):
        cli_replies(rpt, {'region': TREE, 'region put kra de': 'OK',
                          'region denyf kra': 'Err - nope'})
        result = rpt.dm.repeater_region_move('Rpt', 'kra', 'de')
        assert result['flood_restore_failed'] is True
        assert result['flood_restore_error'] == 'Err - nope'

    def test_a_lost_answer_to_the_move_still_denies_flood(self, rpt, no_wait):
        sent = cli_replies(rpt, {'region': TREE, 'region denyf kra': 'OK'})
        result = rpt.dm.repeater_region_move('Rpt', 'kra', 'de')
        assert not result['success'] and result['timeout'] and 'flood' not in result['error']
        assert sent == ['region', 'region put kra de', 'region denyf kra']

    def test_a_lost_answer_and_no_deny_says_so(self, rpt, no_wait):
        sent = cli_replies(rpt, {'region': TREE})
        result = rpt.dm.repeater_region_move('Rpt', 'kra', 'de')
        assert not result['success'] and 'may allow flood now' in result['error']
        assert sent[2:] == ['region denyf kra'] * 2

    def test_a_region_that_allows_flood_is_not_denied(self, rpt, no_wait):
        sent = cli_replies(rpt, {'region': TREE})
        assert rpt.dm.repeater_region_move('Rpt', 'de', 'pl')['timeout']
        assert sent == ['region', 'region put de pl']

    def test_the_late_answer_of_the_move_is_no_deny(self, rpt, no_wait):
        cli_replies(rpt, {'region': TREE, 'region denyf kra': 'OK - (flood allowed)'})
        assert 'may allow flood now' in rpt.dm.repeater_region_move('Rpt', 'kra', 'de')['error']

    def test_the_cut_last_region_is_not_moved(self, rpt):
        sent = cli_replies(rpt, {'region': TREE[:-3]})      # ` de`: its flag is gone
        assert rpt.dm.repeater_region_move('Rpt', 'de', 'pl')['invalid']
        assert sent == ['region']
