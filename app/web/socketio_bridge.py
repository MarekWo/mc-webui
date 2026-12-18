"""Socket.IO as one subscriber of the event bus.

Only the topics listed in ROUTES reach browsers; anything else published on
the bus (internal topics such as ``contacts.changed``) never does. Each route
maps a topic to the Socket.IO event name and namespace the web UI listens on.
The event names are today's, so app.js needs no change.
"""

CHAT = '/chat'
LOGS = '/logs'

from app.events.bus import OWNER_ONLY

# A payload carrying OWNER_ONLY (true) goes to OWNER_ROOM only, which /chat
# sockets of owners join at connect (app.main); the key itself is not sent.
# Used for a DM from a repeater, room server or sensor: viewers (demo
# visitors) never see those threads (R16, dev 0969b2e).
OWNER_ROOM = 'owners'

# Topics that only ever go to OWNER_ROOM: the observer's live state names the
# MQTT brokers, their connection errors and the radio's key, which GET
# /api/observer/status keeps from viewers too (app/auth/roles.py OWNER_READ).
OWNER_TOPICS = frozenset({'observer_status'})

ROUTES = {
    'device_name': ('device_name', CHAT),
    'device_status': ('device_status', CHAT),
    'new_message': ('new_message', CHAT),
    'ack': ('ack', CHAT),
    'dm_delivered_info': ('dm_delivered_info', CHAT),
    'pending_contact': ('pending_contact', CHAT),
    'path_changed': ('path_changed', CHAT),
    'echo': ('echo', CHAT),
    'echo_state': ('echo_state', CHAT),         # T25: own channel message heard or failed
    'dm_retry_status': ('dm_retry_status', CHAT),
    'dm_retry_failed': ('dm_retry_failed', CHAT),
    'observer_status': ('observer_status', CHAT),
    'log_entry': ('log_entry', LOGS),
}


class SocketIOBridge:
    def __init__(self, socketio, notifications=None):
        self.socketio = socketio
        # app.services.notifications.NotificationDispatcher, or None. Set
        # after construction too (create_app builds the bus first).
        self.notifications = notifications

    def __call__(self, topic, payload):
        event, namespace = ROUTES[topic]
        if topic == 'new_message' and isinstance(payload, dict) and self.notifications is not None:
            # R17: the server's decision rides along; the web UI alerts on it
            # instead of evaluating profiles itself. A copy: the bus payload
            # is shared with the other subscribers.
            try:
                payload = dict(payload, notify=self.notifications.annotate(payload))
            except Exception:
                pass            # the message still goes out; the UI fails open
        if topic in OWNER_TOPICS:
            self.socketio.emit(event, payload, namespace=namespace, to=OWNER_ROOM)
            return
        if isinstance(payload, dict) and OWNER_ONLY in payload:
            owner_only = payload[OWNER_ONLY]
            payload = {k: v for k, v in payload.items() if k != OWNER_ONLY}
            if owner_only:
                self.socketio.emit(event, payload, namespace=namespace, to=OWNER_ROOM)
                return
        self.socketio.emit(event, payload, namespace=namespace)


def attach(bus, socketio, notifications=None):
    bridge = SocketIOBridge(socketio, notifications)
    bridge.subscription = bus.subscribe(bridge, topics=ROUTES.keys())
    return bridge
