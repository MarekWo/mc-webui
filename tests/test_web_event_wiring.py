"""The Socket.IO bridge and the contacts-cache hook on the event bus (R2)."""
import pytest

from app.events.bus import EventBus
from app.web import socketio_bridge
from app.web.wiring import CONTACTS_CHANGED, wire_event_subscribers
from tests.fakes import FakeSocketIO


@pytest.fixture
def wired():
    sio = FakeSocketIO()
    return wire_event_subscribers(EventBus(), sio), sio


@pytest.mark.parametrize('topic', sorted(socketio_bridge.ROUTES))
def test_every_routed_topic_reaches_socketio_unchanged(wired, topic):
    bus, sio = wired
    payload = {'k': 1}
    bus.publish(topic, payload)
    event, namespace = socketio_bridge.ROUTES[topic]
    room = ({'to': socketio_bridge.OWNER_ROOM} if topic in socketio_bridge.OWNER_TOPICS
            else {})
    assert [(e.event, e.data, e.namespace, e.kwargs) for e in sio.emits] == [
        (event, payload, namespace, room)]


def test_namespaces():
    assert socketio_bridge.ROUTES['log_entry'] == ('log_entry', '/logs')
    assert {ns for _, ns in socketio_bridge.ROUTES.values()} == {'/chat', '/logs'}


def test_internal_topics_never_reach_the_browser(wired, monkeypatch):
    import app.routes.api as api
    monkeypatch.setattr(api, 'invalidate_contacts_cache', lambda: None)
    bus, sio = wired
    bus.publish(CONTACTS_CHANGED)
    bus.publish('something.else', {'secret': 1})
    assert sio.emits == []


def test_contacts_changed_invalidates_the_cache_bound_late(wired, monkeypatch):
    import app.routes.api as api
    bus, _ = wired
    calls = []
    monkeypatch.setattr(api, 'invalidate_contacts_cache', lambda: calls.append(1))
    bus.publish(CONTACTS_CHANGED)
    assert calls == [1]
