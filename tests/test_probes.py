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
