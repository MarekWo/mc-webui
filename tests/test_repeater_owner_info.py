"""T18: repeater.owner_info (request 0x07) without the library's own call."""

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip('meshcore', reason='the raw request uses meshcore.events')

from meshcore.events import Event, EventType  # noqa: E402

from app.radio.repeater import owner_info_fields, req_owner_info  # noqa: E402

RPT = {'public_key': 'ab' * 32, 'adv_name': 'Hilltop'}


class OldCommands:
    """meshcore 2.3.19: no req_owner_info_sync."""

    def __init__(self, reply=None):
        self._mesh_request_lock = asyncio.Lock()
        self.sent = []
        self.reply = reply or Event(EventType.MSG_SENT, {
            'expected_ack': bytes.fromhex('01020304'), 'suggested_timeout': 8000})

    async def send_binary_req(self, dst, request_type, timeout=None, min_timeout=0, **kw):
        assert self._mesh_request_lock.locked()
        self.sent.append((dst, request_type.value, timeout, min_timeout))
        return self.reply


def radio(commands, data):
    waits = []

    async def wait_for_event(event_type, attribute_filters=None, timeout=None):
        waits.append((event_type, attribute_filters, timeout))
        if data is None:
            return None
        return Event(EventType.BINARY_RESPONSE, {'tag': '01020304', 'data': data.hex()})
    return SimpleNamespace(commands=commands, wait_for_event=wait_for_event), waits


def test_the_raw_request_is_0x07_and_its_answer_is_parsed():
    commands = OldCommands()
    mc, waits = radio(commands, b'v1.19.0 (Build: 01-Dec-2026)\nHilltop\nSP9ABC\nKrakow\x00\x00\x00')
    got = asyncio.run(req_owner_info(mc, RPT, 0, min_timeout=15))
    assert got == {'firmware_version': 'v1.19.0 (Build: 01-Dec-2026)', 'name': 'Hilltop',
                   'owner': 'SP9ABC\nKrakow'}
    assert commands.sent == [(RPT, 0x07, 0, 15)]
    assert waits == [(EventType.BINARY_RESPONSE, {'tag': '01020304'}, 15)]


def test_no_answer_or_a_send_error_is_none():
    mc, _ = radio(OldCommands(), None)
    assert asyncio.run(req_owner_info(mc, RPT, 0, min_timeout=15)) is None
    mc, waits = radio(OldCommands(Event(EventType.ERROR, {'reason': 'x'})), b'')
    assert asyncio.run(req_owner_info(mc, RPT, 0, min_timeout=15)) is None and waits == []


def test_the_library_call_is_used_when_there_is_one():
    calls = []

    async def req_owner_info_sync(contact, timeout=0, min_timeout=0):
        calls.append((contact, timeout, min_timeout))
        return {'firmware_version': 'v', 'name': 'n', 'owner': 'o'}
    mc = SimpleNamespace(commands=SimpleNamespace(req_owner_info_sync=req_owner_info_sync))
    assert asyncio.run(req_owner_info(mc, RPT, 7, min_timeout=15))['owner'] == 'o'
    assert calls == [(RPT, 7, 15)]


@pytest.mark.parametrize('data, want', [
    (b'v1.19.0\nHilltop\n', ('v1.19.0', 'Hilltop', '')),
    (b'v1.19.0\nHilltop', ('v1.19.0', 'Hilltop', '')),
    (b'', ('', '', '')),
    ('v1\nWęgrzce\nżółw'.encode(), ('v1', 'Węgrzce', 'żółw')),
])
def test_fields(data, want):
    got = owner_info_fields(data)
    assert (got['firmware_version'], got['name'], got['owner']) == want


def test_through_the_installed_library():
    """The raw path against meshcore's own CommandHandler and reader: the
    frame on the wire, and the BINARY_RESPONSE the radio sends back."""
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
        sent = []

        async def answer():
            await asyncio.sleep(0.05)
            # MSG_SENT: type, expected_ack (the tag), suggested_timeout (ms)
            await reader.handle_rx(bytearray(b'\x06\x00' + bytes.fromhex('0a0b0c0d')
                                             + (4000).to_bytes(4, 'little')))
            await asyncio.sleep(0.05)
            # BINARY_RESPONSE: reserved, tag, then what the repeater wrote
            await reader.handle_rx(bytearray(b'\x8c\x00' + bytes.fromhex('0a0b0c0d')
                                             + b'v1.19.0\nHilltop\nSP9ABC\x00\x00'))

        async def sender(data):
            sent.append(bytes(data))
            asyncio.get_running_loop().create_task(answer())
        commands._sender_func = sender
        mc = SimpleNamespace(commands=commands, wait_for_event=dispatcher.wait_for_event)
        try:
            return await asyncio.wait_for(req_owner_info(mc, RPT, 0, min_timeout=2), 10), sent
        finally:
            await dispatcher.stop()

    got, sent = asyncio.run(scenario())
    assert got == {'firmware_version': 'v1.19.0', 'name': 'Hilltop', 'owner': 'SP9ABC'}
    assert sent == [b'\x32' + bytes.fromhex(RPT['public_key']) + b'\x07']
