"""T19: repeater.regions.anonymous (anonymous request 0x01) and its answer."""

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip('meshcore', reason='the raw request uses meshcore.events')

from app.domain.repeater_cli import anonymous_regions  # noqa: E402
from app.radio.repeater import req_regions_anonymous  # noqa: E402

RPT = {'public_key': 'ab' * 32, 'adv_name': 'Hilltop'}
CLOCK = (1764000200).to_bytes(4, 'little')


def answer(data: bytes) -> dict:
    return {'tag': '0a0b0c0d', 'data': data.hex()}


@pytest.mark.parametrize('data, want', [
    # handleAnonRegionsReq: clock u32, then exportNamesTo(): '*' first when the
    # wildcard allows flood, names without '#', no trailing comma
    (CLOCK + b'*,pl,kra', (1764000200, ['*', 'pl', 'kra'])),
    (CLOCK + b'pl', (1764000200, ['pl'])),
    (CLOCK, (1764000200, [])),
    (CLOCK + b'\x00\x00\x00', (1764000200, [])),
    (CLOCK + b'*,pl\x00\x00', (1764000200, ['*', 'pl'])),
    (CLOCK + 'pl,małopolska'.encode(), (1764000200, ['pl', 'małopolska'])),
])
def test_the_answer(data, want):
    assert anonymous_regions(answer(data)) == want


@pytest.mark.parametrize('data', [b'', b'\x01\x02\x03'])
def test_no_clock(data):
    with pytest.raises(ValueError):
        anonymous_regions(answer(data))
    with pytest.raises(ValueError):
        anonymous_regions(None)


def test_through_the_installed_library():
    """The request against meshcore's own CommandHandler and reader: the frame
    on the wire (CMD_SEND_ANON_REQ, type 0x01), and the BINARY_RESPONSE the
    radio sends back, whose first four bytes after the tag are the clock that
    the library's req_regions_sync drops."""
    from meshcore.commands import CommandHandler
    from meshcore.events import EventDispatcher
    from meshcore.reader import MessageReader

    async def scenario():
        dispatcher = EventDispatcher()
        await dispatcher.start()
        reader = MessageReader(dispatcher)
        commands = CommandHandler()
        commands.set_dispatcher(dispatcher)
        commands.set_reader(reader)
        # MeshCore gives it the contact lookup; a node that is no contact
        # gets a zero-hop reply path
        commands.set_contact_getter_by_prefix(lambda prefix: None)
        sent = []

        async def reply():
            await asyncio.sleep(0.05)
            # MSG_SENT: type, expected_ack (the tag), suggested_timeout (ms)
            await reader.handle_rx(bytearray(b'\x06\x00' + bytes.fromhex('0a0b0c0d')
                                             + (4000).to_bytes(4, 'little')))
            await asyncio.sleep(0.05)
            # BINARY_RESPONSE: reserved, tag, then what the repeater wrote after it
            await reader.handle_rx(bytearray(b'\x8c\x00' + bytes.fromhex('0a0b0c0d')
                                             + CLOCK + b'*,pl,kra'))

        async def sender(data):
            sent.append(bytes(data))
            asyncio.get_running_loop().create_task(reply())
        commands._sender_func = sender
        mc = SimpleNamespace(commands=commands, wait_for_event=dispatcher.wait_for_event)
        try:
            got = await asyncio.wait_for(req_regions_anonymous(mc, RPT, 0, min_timeout=2), 10)
            return got, sent
        finally:
            await dispatcher.stop()

    got, sent = asyncio.run(scenario())
    assert anonymous_regions(got) == (1764000200, ['*', 'pl', 'kra'])
    assert sent[0][:34] == b'\x39' + bytes.fromhex(RPT['public_key']) + b'\x01'


def test_no_answer_or_a_send_error_is_none():
    from meshcore.events import Event, EventType
    waits = []

    async def req_regions_async(contact, timeout=0, min_timeout=0):
        return reply

    async def wait_for_event(event_type, attribute_filters=None, timeout=None):
        waits.append((event_type, attribute_filters, timeout))
        return None
    commands = SimpleNamespace(_mesh_request_lock=asyncio.Lock(),
                               req_regions_async=req_regions_async)
    mc = SimpleNamespace(commands=commands, wait_for_event=wait_for_event)
    reply = Event(EventType.MSG_SENT, {'expected_ack': bytes.fromhex('01020304'),
                                       'suggested_timeout': 8000})
    assert asyncio.run(req_regions_anonymous(mc, RPT, 0, min_timeout=15)) is None
    assert waits == [(EventType.BINARY_RESPONSE, {'tag': '01020304'}, 15)]
    reply = Event(EventType.ERROR, {'reason': 'path_reset_failed'})
    assert asyncio.run(req_regions_anonymous(mc, RPT, 0, min_timeout=15)) is None
    assert len(waits) == 1
