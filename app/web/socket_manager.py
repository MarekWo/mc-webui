"""Socket.IO client manager: an emit reaches admitted clients only.

python-socketio puts a client into the namespace's broadcast room before the
connect handler runs (``pre_connect``) and takes it out again when the handler
refuses it, so a namespace-wide emit in between reaches a client nobody has
authenticated. Every emit (namespace, room or single client) asks
``get_participants`` for its recipients; here that answer holds only clients
the auth guard admitted and has not dropped since. Deny by default: no guard,
no recipients. CONNECT, CONNECT_ERROR and DISCONNECT packets do not go through
it.
"""

from typing import Callable, Optional

import socketio
from engineio.async_drivers._websocket_wsgi import SimpleWebSocketWSGI


class AdmittedOnlyManager(socketio.Manager):
    admitted: Optional[Callable[[str], bool]] = None      # set by AuthGuard.install

    def get_participants(self, namespace, room):
        admitted = self.admitted
        if admitted is None:
            return
        for sid, eio_sid in super().get_participants(namespace, room):
            if admitted(sid):
                yield sid, eio_sid


class BoundedWebSocket(SimpleWebSocketWSGI):
    """Engine.IO checks a message's size only after collecting all of it:
    refuse an oversized one while it arrives."""

    def __init__(self, handler, server, **kwargs):
        kwargs.setdefault('max_message_size', server.max_http_buffer_size)
        super().__init__(handler, server, **kwargs)


def bound_websocket_messages(server) -> None:
    """Make an engineio server use BoundedWebSocket (the driver table is shared
    by every server in the process, so this one gets its own copy)."""
    if server._async.get('websocket') is not None:
        server._async = dict(server._async, websocket=BoundedWebSocket)
