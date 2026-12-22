"""R15: the capability catalogue, contact flags as fields, the auto-add
policy, operation.finished in the sync log, and what never reaches the bus."""

import json
import threading
import time

import pytest

pytest.importorskip('meshcore', reason='the fake radio is built on meshcore events')

from meshcore.events import Event, EventType  # noqa: E402

from app.domain.contacts import (autoadd_from_config, autoadd_to_config,  # noqa: E402
                                 fields_to_flags, flags_to_fields)
from app.services.capabilities import CAPABILITIES  # noqa: E402
from tests.fakes import contact  # noqa: E402

KEY = 'c3d4e5' + '22' * 29


@pytest.fixture
def kosu(device):
    device.mc.add(contact(KEY, 'Kosu', type=2))
    device.db.upsert_contact(KEY, 'Kosu', type=2, flags=0, source='device')
    return device


def wait_done(dm, op, timeout=5):
    dm.operations.wait(op.id, timeout)
    return dm.operations.result(op.id)


# ---------------------------------------------------------------- domain helpers

def test_flag_fields_round_trip():
    assert flags_to_fields(0x11) == {'favourite': True, 'telemetry_base': False,
                                     'telemetry_location': False, 'telemetry_environment': False,
                                     'remote_cli': True}
    assert fields_to_flags(0x81, favourite=False, telemetry_base=True) == 0x82   # unknown bit kept
    with pytest.raises(ValueError):
        fields_to_flags(0, favourite='yes')
    with pytest.raises(ValueError):
        fields_to_flags(0, admin=True)


def test_autoadd_config_round_trip():
    assert autoadd_from_config(0x05, 0) == {
        'types': {'chat': False, 'repeater': True, 'room': False, 'sensor': False},
        'overwrite_oldest': True, 'hop_limit': None}
    assert autoadd_from_config(0, 1)['hop_limit'] == 0                     # direct only
    assert autoadd_to_config(0x05, 0, types={'room': True}, hop_limit=3) == (0x0D, 4)
    assert autoadd_to_config(0x0D, 4, hop_limit=None) == (0x0D, 0)
    for bad in (-1, 64, 'x', True):
        with pytest.raises(ValueError):
            autoadd_to_config(0, 0, hop_limit=bad)


# ---------------------------------------------------------------- flags on the radio and in the DB

def test_set_flags_changes_only_the_named_bits_and_reaches_the_sync_feed(kosu):
    kosu.mc.contacts[KEY]['flags'] = 0x02
    cursor = kosu.db.event_cursor()
    op = kosu.dm.capabilities.start('contact.flags', {'contact': 'Kosu', 'favourite': True})
    res = wait_done(kosu.dm, op)
    assert res['state'] == 'succeeded'
    assert res['result']['flags'] == 0x03 and res['result']['fields']['telemetry_base'] is True
    call = kosu.commands.called('change_contact_flags')[0]
    assert call.args[1] == 0x03
    assert kosu.db.get_contact(KEY)['flags'] == 0x03
    events = kosu.db.read_events(cursor).events
    assert any(e['type'] == 'contact.changed' and e['id'] == KEY for e in events)


def test_flags_need_at_least_one_field(kosu):
    with pytest.raises(ValueError):
        kosu.dm.capabilities.start('contact.flags', {'contact': 'Kosu'})
    assert kosu.dm.operations.list() == []                 # nothing created


# ---------------------------------------------------------------- auto-add

def test_auto_add_policy_read_and_write(kosu):
    kosu.mc.self_info['manual_add_contacts'] = True
    kosu.commands.default('get_autoadd_config',
                          Event(EventType.AUTOADD_CONFIG, {'config': 0x04, 'max_hops': 0}))
    policy = kosu.dm.contacts.auto_add_policy()
    assert policy['manual'] is True and policy['supported'] is True
    assert policy['types']['repeater'] is True and policy['hop_limit'] is None
    kosu.dm.contacts.set_auto_add_policy(types={'sensor': True}, hop_limit=2)
    frame = kosu.commands.called('send')[-1].args[0]
    assert frame == bytes([0x3A, 0x14, 3])


def test_auto_add_on_old_firmware(kosu):
    kosu.commands.default('get_autoadd_config', Event(EventType.ERROR, {
        'error_code': 1, 'code_string': 'ERR_CODE_UNSUPPORTED_CMD'}))
    assert kosu.dm.contacts.auto_add_policy()['supported'] is False


# ---------------------------------------------------------------- CLI is sensitive

def test_device_cli_result_is_redacted_and_never_on_the_bus(kosu, monkeypatch):
    published = []
    real = kosu.dm.operations._publish
    monkeypatch.setattr(kosu.dm.operations, '_publish',
                        lambda t, p: (published.append(p), real(t, p)))
    monkeypatch.setattr(kosu.dm, 'run_device_cli',
                        lambda cmd: {'success': True, 'reply': 'password now: hunter2hunter2'})
    op = kosu.dm.capabilities.start('device.cli', {'command': 'password hunter2hunter2'})
    res = wait_done(kosu.dm, op)
    assert 'hunter2' not in json.dumps(res['result'])
    assert 'hunter2' not in json.dumps(published)
    assert kosu.dm.operations.operation(op.id).sensitive is True


# ---------------------------------------------------------------- the catalogue

def test_unknown_kind_and_bad_params(kosu):
    with pytest.raises(LookupError):
        kosu.dm.capabilities.start('device.selfdestruct')
    with pytest.raises(ValueError):
        kosu.dm.capabilities.start('path.trace', {'path': 'zz'})
    with pytest.raises(ValueError):
        kosu.dm.capabilities.start('dm.cancel_retry', {'dm_id': True})


def test_start_never_waits_on_the_radio(kosu):
    gate = threading.Event()
    kosu.dm.telemetry.request = lambda name, op=None, slot_wait=0: [] if gate.wait(5) else None
    t0 = time.monotonic()
    op = kosu.dm.capabilities.start('contact.telemetry', {'contact': 'Kosu'})
    assert time.monotonic() - t0 < 0.5
    assert kosu.dm.operations.get(op.id)['state'] == 'running'
    gate.set()
    assert wait_done(kosu.dm, op)['result'] == {'lpp': []}


def test_finished_submitted_operation_is_in_the_sync_log(kosu):
    cursor = kosu.db.event_cursor()
    op = kosu.dm.capabilities.start('path.advert', {'contact': 'Kosu'})
    wait_done(kosu.dm, op)
    kosu.db.submit(lambda: None).result(5)                 # the journal job ran
    events = [e for e in kosu.db.read_events(cursor).events if e['type'] == 'operation.finished']
    assert len(events) == 1 and events[0]['id'] == op.id
    assert set(events[0]['data']) == {'kind', 'state', 'error_type', 'target'}


def test_two_x_run_writes_no_journal_row(kosu):
    cursor = kosu.db.event_cursor()
    kosu.dm.advert_path('Kosu')
    kosu.db.submit(lambda: None).result(5)
    assert not [e for e in kosu.db.read_events(cursor).events if e['type'] == 'operation.finished']


def test_cancel_retry_of_nothing(kosu):
    op = kosu.dm.capabilities.start('dm.cancel_retry', {'dm_id': 999})
    res = wait_done(kosu.dm, op)
    assert res['state'] == 'failed' and res['error_type'] == 'LookupError'


def test_every_capability_is_owner_only_and_described():
    assert all(c.owner_only for c in CAPABILITIES.values())
    assert {'path.trace', 'node.ping', 'mesh.discover', 'path.discover', 'path.advert',
            'contact.telemetry', 'contact.neighbours', 'device.telemetry', 'contact.flags',
            'device.autoadd', 'device.autoadd.set', 'device.cli', 'repeater.mma',
            'repeater.acl', 'repeater.owner', 'dm.cancel_retry', 'room.login',
            'contacts.approve', 'contacts.cleanup', 'device.stats', 'device.configure', 'device.advert',
            'device.reboot', 'device.time', 'device.sync_clock',
            'repeater.login', 'repeater.logout', 'repeater.status', 'repeater.telemetry',
            'repeater.neighbours', 'repeater.neighbour_remove', 'repeater.clock',
            'repeater.owner_info', 'repeater.regions.anonymous',
            'repeater.settings.read', 'repeater.settings.write', 'repeater.regions.read',
            'repeater.regions.edit', 'repeater.action', 'repeater.cli'} == set(CAPABILITIES)
