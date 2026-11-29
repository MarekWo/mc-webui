"""R15: advert path and path discovery read firmware errors as such; every
request that waits for another node shares the companion's one slot."""

import pytest

pytest.importorskip('meshcore', reason='the fake radio is built on meshcore events')

from meshcore.events import Event, EventType  # noqa: E402

from app.radio.commands import RadioRejected  # noqa: E402
from app.services.base import RadioBusy  # noqa: E402
from app.services.paths import NoAdvertPath  # noqa: E402
from tests.fakes import contact  # noqa: E402

KEY = 'b2c3d4' + '11' * 29


def device_error(code, text):
    """A device ERR frame as reader.py wraps it (no 'reason': not a lost reply)."""
    return Event(EventType.ERROR, {'error_code': code, 'code_string': text})


@pytest.fixture
def kosu(device):
    device.mc.add(contact(KEY, 'Kosu'))
    return device


# ---------------------------------------------------------------- advert path (PM item)

def test_advert_path_not_found_is_a_clear_no_path(kosu, make_app):
    kosu.commands.reply('get_advert_path', device_error(2, 'ERR_CODE_NOT_FOUND'))
    with pytest.raises(NoAdvertPath):
        kosu.dm.paths.advert('Kosu')
    kosu.commands.reply('get_advert_path', device_error(2, 'ERR_CODE_NOT_FOUND'))
    result = kosu.dm.advert_path('Kosu')
    assert result == {'success': False, 'error_kind': 'not_found',
                      'error': 'No advert path to Kosu: no advert from it heard since the radio started'}
    from app import main
    make_app(manager=kosu.dm)
    kosu.commands.reply('get_advert_path', device_error(2, 'ERR_CODE_NOT_FOUND'))
    out = main._execute_console_command(['advert_path', 'Kosu'])
    assert out.startswith('Error: No advert path to Kosu') and 'error_code' not in out


def test_advert_path_success_unchanged(kosu):
    payload = {'timestamp': 1700000000, 'path_len': 1, 'path': '5e'}
    kosu.commands.reply('get_advert_path', Event(EventType.ADVERT_PATH, payload))
    assert kosu.dm.advert_path('Kosu') == {'success': True, 'data': payload}


def test_advert_path_other_device_error(kosu):
    kosu.commands.reply('get_advert_path', device_error(1, 'ERR_CODE_UNSUPPORTED_CMD'))
    result = kosu.dm.advert_path('Kosu')
    assert result['success'] is False and 'UNSUPPORTED' in result['error']


# ---------------------------------------------------------------- path discovery

def test_discover_error_reply_fails_fast(kosu):
    kosu.commands.reply('send_path_discovery', device_error(3, 'ERR_CODE_TABLE_FULL'))
    with pytest.raises(RadioRejected):
        kosu.dm.paths.discover('Kosu')
    assert kosu.dispatcher.waits == []                  # never waited


def test_discover_waits_for_that_contact_only(kosu):
    kosu.commands.reply('send_path_discovery', Event(EventType.MSG_SENT, {
        'expected_ack': b'\x01\x02\x03\x04', 'suggested_timeout': 2000}))
    reply = Event(EventType.PATH_RESPONSE, {'pubkey_pre': KEY[:12], 'out_path': '5e',
                                            'out_path_len': 1}, {'pubkey_pre': KEY[:12]})
    kosu.dispatcher.answer(1, lambda w: reply)
    result = kosu.dm.discover_path('Kosu')
    assert result == {'success': True, 'data': reply.payload}
    assert kosu.dispatcher.waits[0].attribute_filters == {'pubkey_pre': KEY[:12]}
    assert kosu.dm.operations.list()[0]['kind'] == 'path.discover'


# ---------------------------------------------------------------- the request slot

def test_telemetry_waits_for_the_slot_held_by_a_repeater_request(kosu):
    slot = kosu.dm.request_slot
    assert slot.lock is kosu.dm.repeaters.lock is kosu.dm._repeater_lock
    slot.lock.acquire()
    try:
        with pytest.raises(RadioBusy):
            kosu.dm.telemetry.request('Kosu', slot_wait=0.2)
    finally:
        slot.lock.release()


def test_telemetry_releases_the_slot(kosu):
    kosu.commands.reply('req_telemetry_sync', [{'channel': 1, 'type': 'voltage', 'value': 4.1}])
    assert kosu.dm.request_telemetry('Kosu') == {'lpp': [{'channel': 1, 'type': 'voltage', 'value': 4.1}]}
    assert kosu.dm.request_slot.lock.acquire(timeout=0.1)
    kosu.dm.request_slot.lock.release()
    assert kosu.dm.operations.list()[0]['kind'] == 'contact.telemetry'


def test_telemetry_by_key_prefix(kosu):
    kosu.commands.reply('req_telemetry_sync', [])
    assert kosu.dm.request_telemetry(KEY[:12]) == {'lpp': []}


def test_repeater_busy_is_a_radio_busy():
    from app.services.repeaters import RepeaterBusy
    assert issubclass(RepeaterBusy, RadioBusy)
