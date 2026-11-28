"""Socket.IO as one subscriber of the event bus.

Only the topics listed in ROUTES reach browsers; anything else published on
the bus (internal topics such as ``contacts.changed``) never does. Each route
maps a topic to the Socket.IO event name and namespace the web UI listens on.
The event names are today's, so app.js needs no change.
"""

CHAT = '/chat'
LOGS = '/logs'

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
        self.socketio.emit(event, payload, namespace=namespace)


def attach(bus, socketio):
    return bus.subscribe(SocketIOBridge(socketio), topics=ROUTES.keys())
