"""app/web/ws_hub.py without sockets: one serialisation per event, bounded
queues that never block the publisher, owner-only operation frames, results
only to the starting device (R16)."""

import json

import pytest
import threading
import time
from types import SimpleNamespace

from app.events.bus import EventBus
from app.services.operations import OperationRegistry
from app.web import ws_hub
from app.web.ws_hub import CLOSE_LAGGING, WsClient, WsHub


def client(role='owner', key='device:1', maxlen=1000):
    return WsClient(SimpleNamespace(role=role), key, role, maxlen=maxlen)


def ev(seq, type_='message.added'):
    return {'seq': seq, 'log': 'L1', 'ts': 1, 'type': type_, 'kind': 'channel_message',
            'id': seq, 'conversation': 'c:k1', 'data': None}


def test_event_serialised_once_for_every_client(monkeypatch):
    calls = []
    real = json.dumps
    monkeypatch.setattr(ws_hub.json, 'dumps', lambda *a, **k: calls.append(1) or real(*a, **k))
    hub = WsHub()
    clients = [client(key=f'device:{i}') for i in range(5)]
    for c in clients:
        hub.register(c)
    hub.on_bus('sync.event', ev(1))
    assert len(calls) == 1
    frames = [c.get(0)[0][0][2] for c in clients]
    assert len({id(f) for f in frames}) == 1


def test_full_queue_marks_lagging_and_never_blocks():
    hub = WsHub()
    slow = client(maxlen=5)
    fast = client(key='device:2')
    hub.register(slow)
    hub.register(fast)
    t0 = time.monotonic()
    for seq in range(1, 21):
        hub.on_bus('sync.event', ev(seq))
    assert time.monotonic() - t0 < 0.5
    items, closing = slow.get(0)
    assert closing == (CLOSE_LAGGING, 'lagging') and items == []
    assert len(fast.get(0)[0]) == 20


def test_viewer_gets_cursor_only_items_for_hidden_types():
    hub = WsHub(visible_to=lambda role, t: role == 'owner' or not t.startswith('operation.'))
    viewer = client(role='viewer', key='device:9')
    hub.register(viewer)
    hub.on_bus('sync.event', ev(1, 'operation.finished'))
    hub.on_bus('sync.event', ev(2, 'message.added'))
    items, _ = viewer.get(0)
    assert [(i[1], i[2] is None) for i in items] == [(1, True), (2, False)]


def test_operation_frames_owner_only_and_result_to_the_starter():
    bus = EventBus()
    reg = OperationRegistry(publish=bus.publish)
    hub = WsHub(operations=reg)
    hub.attach(bus, bus)                         # the same bus twice subscribes once
    starter, other_owner = client(key='device:1'), client(key='device:2')
    viewer = client(role='viewer', key='device:3')
    for c in (starter, other_owner, viewer):
        hub.register(c)
    op = reg.submit('path.trace', '5e', lambda op: {'path': []}, started_by='device:1')
    reg.wait(op.id, 5)
    time.sleep(0.05)

    def types(c):
        return [json.loads(i[2])['type'] for i in c.get(0)[0]]
    assert types(starter).count('operation.result') == 1
    assert 'operation.result' not in types(other_owner)
    assert types(viewer) == []


def test_sensitive_result_is_never_pushed():
    bus = EventBus()
    reg = OperationRegistry(publish=bus.publish)
    hub = WsHub(operations=reg)
    hub.attach(bus)
    starter = client(key='device:1')
    hub.register(starter)
    op = reg.submit('device.cli', None, lambda op: {'reply': 'x'}, sensitive=True,
                    started_by='device:1')
    reg.wait(op.id, 5)
    time.sleep(0.05)
    assert all(json.loads(i[2])['type'] == 'operation' for i in starter.get(0)[0])


def test_close_matching_and_shutdown():
    hub = WsHub()
    a, b = client(key='device:1'), client(key='device:2')
    hub.register(a)
    hub.register(b)
    assert hub.close_matching(lambda c: c.key == 'device:1', 4001, 'revoked') == 1
    assert a.get(0)[1] == (4001, 'revoked') and b.get(0)[1] is None
    hub.shutdown()
    assert b.get(0)[1][0] == 1001
    assert a.get(0)[1] == (4001, 'revoked')          # first reason wins


def test_get_wakes_on_offer():
    c = client()
    got = []
    t = threading.Thread(target=lambda: got.append(c.get(2)))
    t.start()
    time.sleep(0.05)
    c.offer(('L1', 1, 'f'))
    t.join(2)
    assert got and got[0][0] == [('L1', 1, 'f')]


# -- notify frames (R17) -------------------------------------------------------

def note(**kw):
    base = {'reason': 'channel', 'profile': None, 'conversation': 'c:k1', 'message': 'cm:1',
            'title': 'Public', 'sender': 'Bob', 'preview': 'hi', 'txt_type': 0, 'ts': 1,
            'owner_only': False}
    base.update(kw)
    return base


def frames(c):
    items, _ = c.get(0)
    return [json.loads(i[2]) for i in items]


def test_notify_is_live_only_and_strips_owner_only():
    hub = WsHub()
    c = client()
    hub.register(c)
    hub.on_bus('notify', note())
    items, _ = c.get(0)
    assert items[0][0] is None and items[0][1] is None       # no log position, no cursor
    body = json.loads(items[0][2])
    assert body['type'] == 'notify' and 'owner_only' not in body['notify']
    assert body['notify']['sound'] is True


def test_viewer_gets_no_owner_only_notify():
    """A DM from a repeater / room / sensor, or a CLI text: owners only."""
    hub = WsHub()
    owner, viewer = client(), client(role='viewer', key='device:2')
    hub.register(owner)
    hub.register(viewer)
    hub.on_bus('notify', note(reason='dm', owner_only=True, message='dm:1'))
    assert len(frames(owner)) == 1 and frames(viewer) == []


def test_viewer_gets_no_cli_text_dm_even_without_the_flag():
    """1596e00: txt_type 1-3 from a chat contact is hidden from viewers."""
    hub = WsHub()
    viewer = client(role='viewer', key='device:2')
    hub.register(viewer)
    hub.on_bus('notify', note(reason='dm', txt_type=1, owner_only=False))
    assert frames(viewer) == []
    hub.on_bus('notify', note(reason='dm', txt_type=0))
    assert len(frames(viewer)) == 1


def test_viewer_gets_channel_notify():
    hub = WsHub()
    viewer = client(role='viewer', key='anonymous')
    hub.register(viewer)
    hub.on_bus('notify', note())
    assert frames(viewer)[0]['notify']['preview'] == 'hi'


def test_device_switches_apply_live():
    hub = WsHub()
    a, b = client(key='device:1'), client(key='device:2')
    hub.register(a)
    hub.register(b)
    assert hub.set_notify_prefs('device:1', enabled=False) == 1
    hub.set_notify_prefs('device:2', sound=False)
    hub.on_bus('notify', note())
    assert frames(a) == []
    assert frames(b)[0]['notify']['sound'] is False
    hub.set_notify_prefs('device:1', enabled=True)
    hub.on_bus('notify', note())
    assert frames(a)[0]['notify']['sound'] is True


def test_register_reads_the_device_switches():
    """Review L2: read after registering, so a change meanwhile is not lost."""
    hub = WsHub(notify_prefs=lambda c: {'enabled': False, 'sound': True}
                if c.key == 'device:1' else None)
    off, other = client(key='device:1'), client(key='session:x')
    hub.register(off)
    hub.register(other)
    hub.on_bus('notify', note())
    assert frames(off) == [] and len(frames(other)) == 1


# -- room servers (R18) -----------------------------------------------------------

def test_shared_room_post_reaches_viewers():
    hub = WsHub()
    owner, viewer = client(), client(role='viewer', key='device:2')
    hub.register(owner)
    hub.register(viewer)
    hub.on_bus('notify', note(reason='room', txt_type=2, owner_only=False, message='dm:3'))
    assert len(frames(owner)) == 1 and len(frames(viewer)) == 1


def test_hidden_room_post_never_reaches_viewers():
    hub = WsHub()
    viewer = client(role='viewer', key='device:2')
    hub.register(viewer)
    hub.on_bus('notify', note(reason='room', txt_type=2, owner_only=True))
    assert frames(viewer) == []


@pytest.mark.parametrize('reason', ['room', 'dm'])
@pytest.mark.parametrize('txt_type', [1, 3])
def test_cli_texts_never_reach_viewers(reason, txt_type):
    hub = WsHub()
    viewer = client(role='viewer', key='device:2')
    hub.register(viewer)
    hub.on_bus('notify', note(reason=reason, txt_type=txt_type, owner_only=False))
    assert frames(viewer) == []


def test_signed_dm_that_is_not_a_room_post_stays_owner_only():
    hub = WsHub()
    viewer = client(role='viewer', key='device:2')
    hub.register(viewer)
    hub.on_bus('notify', note(reason='dm', txt_type=2, owner_only=False))
    assert frames(viewer) == []
