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

ROUTES = {
    'device_name': ('device_name', CHAT),
    'device_status': ('device_status', CHAT),
    'new_message': ('new_message', CHAT),
    'ack': ('ack', CHAT),
    'dm_delivered_info': ('dm_delivered_info', CHAT),
    'pending_contact': ('pending_contact', CHAT),
    'path_changed': ('path_changed', CHAT),
    'echo': ('echo', CHAT),
    'dm_retry_status': ('dm_retry_status', CHAT),
    'dm_retry_failed': ('dm_retry_failed', CHAT),
    'observer_status': ('observer_status', CHAT),
    'log_entry': ('log_entry', LOGS),
}


class SocketIOBridge:
    def __init__(self, socketio):
        self.socketio = socketio

    def __call__(self, topic, payload):
        event, namespace = ROUTES[topic]
        if isinstance(payload, dict) and OWNER_ONLY in payload:
            owner_only = payload[OWNER_ONLY]
            payload = {k: v for k, v in payload.items() if k != OWNER_ONLY}
            if owner_only:
                self.socketio.emit(event, payload, namespace=namespace, to=OWNER_ROOM)
                return
        self.socketio.emit(event, payload, namespace=namespace)


def attach(bus, socketio):
    return bus.subscribe(SocketIOBridge(socketio), topics=ROUTES.keys())
