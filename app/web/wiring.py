"""Subscribers that connect the event bus to the web layer."""

from app.web import socketio_bridge

CONTACTS_CHANGED = 'contacts.changed'


def _invalidate_contacts_cache(topic, payload):
    # Looked up on every event, not bound at wiring time: the cache lives in
    # the route module, and tests monkeypatch it after the app is built.
    import app.routes.api as api
    api.invalidate_contacts_cache()


def wire_event_subscribers(bus, socketio, notifications=None):
    """Attach the Socket.IO bridge and the contacts-cache hook to ``bus``.

    ``notifications`` (R17): the dispatcher whose decision the bridge adds to
    ``new_message``; also reachable later as ``bus.socketio_bridge``.
    """
    bus.socketio_bridge = socketio_bridge.attach(bus, socketio, notifications)
    bus.subscribe(_invalidate_contacts_cache, topics=[CONTACTS_CHANGED])
    return bus
