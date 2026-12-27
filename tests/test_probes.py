"""R15 probes on the fake radio: trace, zero-hop ping, node discovery as
cancellable operations (app/services/probes.py, app/radio/mesh.py)."""

import asyncio
import threading

import pytest

pytest.importorskip('meshcore', reason='the fake radio is built on meshcore events')

from meshcore.events import Event, EventType  # noqa: E402

from app.radio.commands import RadioRejected, RadioTimeout  # noqa: E402
from app.services.operations import OperationCancelled  # noqa: E402
from app.services.probes import node_type_mask, parse_trace_path  # noqa: E402
from tests.fakes import contact, error  # noqa: E402

KEY = 'a1b2c3' + '00' * 29


def sent(tag=0x01020304, timeout_ms=2000):
    return Event(EventType.MSG_SENT, {'expected_ack': tag.to_bytes(4, 'little'),
                                      'suggested_timeout': timeout_ms})


def trace_data(tag=0x01020304, hops=None):
    return Event(EventType.TRACE_DATA, {'tag': tag, 'path_len': 1, 'flags': 0,
                                        'path': hops or [{'hash': '5e', 'snr': 7.5}, {'snr': 6.25}]},
                 {'tag': tag})


# ---------------------------------------------------------------- validation

@pytest.mark.parametrize('path', ['', '5e,zz', '5e,d1e7', 'abc', ','.join(['aa'] * 65)])
def test_bad_trace_paths(path):
    with pytest.raises(ValueError):
        parse_trace_path(path)


def test_trace_path_normalised():
    assert parse_trace_path(' 5E, d1 ') == '5e,d1'


def test_type_mask_is_a_bitmask():
    assert node_type_mask(None) == 0xFF
    assert node_type_mask('rep') == 0x04           # firmware: filter & (1 << ADV_TYPE_REPEATER)
    assert node_type_mask('sensor') == 0x10
    with pytest.raises(ValueError):
        node_type_mask('toaster')


# ---------------------------------------------------------------- trace

def test_trace_returns_the_trace_data(device):
    device.commands.reply('send_trace', sent())
    device.dispatcher.answer(1, lambda w: trace_data())
    result = device.dm.send_trace('5e')
    assert result == {'success': True, 'data': trace_data().payload}
    op = device.dm.operations.list()[0]
    assert op['kind'] == 'path.trace' and op['state'] == 'succeeded'
    wait = device.dispatcher.waits[0]
    assert wait.attribute_filters == {"tag": 0x01020304}


def test_trace_error_reply_is_a_rejection(device):
    device.commands.reply('send_trace', error(reason='ERR_CODE_TABLE_FULL', error_code=3))
    with pytest.raises(RadioRejected):
        device.dm.probes.trace('5e')
    assert device.dm.send_trace('5e')['success'] is False


def test_trace_without_reply_times_out(device):
    device.commands.reply('send_trace', sent())
    with pytest.raises(RadioTimeout):
        device.dm.probes.trace('5e')


def test_console_trace_text_unchanged(device, make_app):
    from app import main
    make_app(manager=device.dm)
    device.commands.reply('send_trace', sent())
    device.dispatcher.answer(1, lambda w: trace_data())
    assert main._execute_console_command(['trace', '5e']) == '7.50 > [5e]6.25'


def test_trace_is_cancellable(device):
    release = asyncio.Event()

    async def hold(wait):
        await release.wait()
        return []
    device.commands.reply('send_trace', sent())
    device.dispatcher.answer(1, hold)
    reg = device.dm.operations
    op = reg.submit('path.trace', '5e', lambda op: device.dm.probes.trace('5e', op),
                    cancellable=True)
    for _ in range(100):
        if device.dispatcher.waits:
            break
        threading.Event().wait(0.02)
    reg.cancel(op.id)
    reg.wait(op.id, 5)
    assert reg.get(op.id)['state'] == 'cancelled'


# ---------------------------------------------------------------- ping

def test_ping_is_a_one_hop_trace_to_the_prefix(device):
    device.mc.add(contact(KEY, 'Rpt', type=2))
    device.commands.reply('send_trace', sent())
    device.dispatcher.answer(1, lambda w: trace_data(hops=[{'hash': 'a1', 'snr': 9.0},
                                                          {'snr': 4.5}]))
    result = device.dm.ping('Rpt')
    assert result['success'] is True
    data = result['data']
    assert data['snr_there'] == 9.0 and data['snr_back'] == 4.5 and data['hash'] == 'a1'
    call = device.commands.called('send_trace')[0]
    assert call.kwargs.get('path') == 'a1'


def test_ping_unknown_contact(device):
    assert device.dm.ping('nobody')['success'] is False


def test_ping_timeout_explains(device):
    device.mc.add(contact(KEY, 'Rpt', type=2))
    device.commands.reply('send_trace', sent())
    with pytest.raises(RadioTimeout) as e:
        device.dm.probes.ping('Rpt')
    assert 'direct neighbour' in str(e.value)


# ---------------------------------------------------------------- node discovery

def discover_reply(tag, pubkey='ff' * 8, node_type=2):
    return Event(EventType.DISCOVER_RESPONSE, {'tag': tag, 'pubkey': pubkey,
                                               'node_type': node_type, 'SNR': 5.0,
                                               'SNR_in': 6.0, 'RSSI': -90})


def test_node_discovery_keeps_only_our_tag(device):
    device.commands.reply('send_node_discover_req', Event(EventType.OK, {}))
    tags = {}

    def ours(wait):
        tag = device.commands.called('send_node_discover_req')[0].kwargs['tag']
        return discover_reply(tag.to_bytes(4, 'little').hex(), 'aa' * 8)
    device.dispatcher.answer(1, lambda w: discover_reply('deadbeef'))    # someone else's
    device.dispatcher.answer(2, ours)
    result = device.dm.node_discover('rep')
    assert result['success'] is True
    assert [n['pubkey'] for n in result['data']] == ['aa' * 8]
    assert device.commands.called('send_node_discover_req')[0].args[0] == 0x04


@pytest.mark.parametrize('command, send', [
    ('node_discover rep', 'send_node_discover_req'), ('trace 5e', 'send_trace'),
    ('ping Rpt', 'send_trace')])
def test_a_silent_radio_does_not_read_as_a_silent_mesh(device, make_app, command, send):
    """Seen on air: the radio hung, the console said "no answer within 45s"
    after 15 s."""
    from app import main
    make_app(manager=device.dm)
    device.mc.add(contact(KEY, 'Rpt', type=2))
    device.commands.reply(send, error())
    output = main._execute_console_command(command.split())
    assert 'The radio did not answer the command' in output
    assert 'within' not in output and 'neighbour' not in output


def test_trace_timeout_names_the_time_it_waited(device):
    device.commands.reply('send_trace', sent(timeout_ms=5000))
    with pytest.raises(RadioTimeout, match='No trace reply within 6s'):
        device.dm.probes.trace('5e')


@pytest.fixture
def airtime(device, monkeypatch):
    """``airtime(9.0, ...)``: our nodes answer that many virtual seconds after
    the request; returns the keys that discovery should be able to hear."""
    from types import SimpleNamespace

    from app.radio import mesh
    clock = device.clock
    monkeypatch.setattr(mesh, 'asyncio', SimpleNamespace(
        get_running_loop=lambda: SimpleNamespace(time=clock.time)))
    device.commands.reply('send_node_discover_req', Event(EventType.OK, {}))
    start = clock.time()

    def schedule(*times):
        pending = [(start + t, f'{i:02x}' * 8) for i, t in enumerate(times, 1)]

        def on_wait(wait):
            if not pending or pending[0][0] - clock.time() >= wait.timeout:
                return None                        # nothing in time: the wait runs out
            at, key = pending.pop(0)
            clock.advance(at - clock.time())
            tag = device.commands.called('send_node_discover_req')[0].kwargs['tag']
            return discover_reply(tag.to_bytes(4, 'little').hex(), key)
        device.dispatcher.on_wait = on_wait
        return [key for _, key in pending]
    schedule.elapsed = lambda: clock.time() - start
    return schedule


@pytest.mark.parametrize('times', [(9.0,), (1.0, 9.0), (2.0, 13.0, 24.0)])
def test_node_discovery_waits_for_slow_answers(device, airtime, times):
    """A repeater answers after a random delay, on air up to 9 s was seen."""
    keys = airtime(*times)
    assert [n['pubkey'] for n in device.dm.probes.discover_nodes('rep')] == keys


def test_node_discovery_ends_after_12_quiet_seconds(device, airtime):
    airtime(2.0, 15.0)
    assert len(device.dm.probes.discover_nodes()) == 1
    assert airtime.elapsed() == pytest.approx(14.0)


def test_node_discovery_ends_after_30_seconds_in_all(device, airtime):
    airtime(8.0, 16.0, 24.0, 32.0)
    assert len(device.dm.probes.discover_nodes()) == 3
    assert airtime.elapsed() == pytest.approx(30.0)


def test_types_that_never_answer_are_accepted_but_not_offered(device_app):
    """Published mc-app versions still send com and room."""
    from app.main import _execute_console_command
    from app.services.capabilities import CAPABILITIES
    for kind in ('com', 'room'):
        assert CAPABILITIES['mesh.discover'].validate({'type': kind}) == {'type': kind}
    line = next(x for x in _execute_console_command(['help']).splitlines()
                if 'node_discover' in x)
    assert '(rep, sensor)' in line
    with pytest.raises(ValueError, match=r'\(rep, sensor\)$'):
        node_type_mask('toaster')
