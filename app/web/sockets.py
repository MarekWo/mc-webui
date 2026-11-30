"""WebSockets of Socket.IO and /api/v1/ws, bounded (on simple-websocket).

Three things the library does not do by itself:

- **A handler always wakes when the connection is over.** The reader thread
  may end (message too big, protocol error) after waking a handler that then
  still saw ``connected`` and went back to wait, for ever.
- **Sends are whole and have a limit.** It writes with one ``sock.send`` and
  ignores the count: on a socket with a timeout, which app/web/worker.py gives
  every connection, a frame would be cut off in the middle.
- **Unread messages are bounded.** It buffers them without end while the
  handler is busy, for instance in a send to a client that does not read.
"""

import simple_websocket
from engineio.async_drivers._websocket_wsgi import SimpleWebSocketWSGI
from wsproto.frame_protocol import CloseReason

SEND_SECONDS = 60.0
# Socket.IO: browsers send console commands and nothing larger.
# /api/v1/ws has its own limit (app/api/v1/ws.py, 4 KB).
MAX_MESSAGE_BYTES = 64 * 1024
MAX_UNREAD = 64                     # messages
MAX_UNREAD_BYTES = 4 * MAX_MESSAGE_BYTES
SOCKET_KEYS = ('gunicorn.socket', 'werkzeug.socket')


class SendAll:
    """A socket whose ``send`` sends everything, or raises TimeoutError."""

    def __init__(self, sock, timeout: float):
        self._sock = sock
        sock.settimeout(timeout)

    def send(self, data):
        self._sock.sendall(data)
        return len(data)

    def __getattr__(self, name):
        return getattr(self._sock, name)


class Server(simple_websocket.Server):

    def __init__(self, environ, *args, **kwargs):
        wrapped = {k: SendAll(environ[k], SEND_SECONDS) for k in SOCKET_KEYS if environ.get(k) is not None}
        super().__init__(dict(environ, **wrapped), *args, **kwargs)

    def _thread(self):
        try:
            super()._thread()
        except Exception:           # a frame the protocol library gives up on
            self.sock.close()
        finally:
            self.connected = False
            self.event.set()

    def _handle_events(self):
        keep_going = super()._handle_events()
        unread = list(self.input_buffer)
        if len(unread) > MAX_UNREAD or (
                len(unread) > 1 and sum(len(m) for m in unread) > MAX_UNREAD_BYTES):
            if self.connected:
                self.close(CloseReason.POLICY_VIOLATION, 'too many unread messages')
            self.input_buffer.clear()
            keep_going = False
        return keep_going


class EngineIoWebSocket(SimpleWebSocketWSGI):
    """Engine.IO's WebSocket on the class above. It checks a message's size
    only after collecting all of it: refuse an oversized one while it arrives."""

    def __init__(self, handler, server, **kwargs):
        kwargs.setdefault('max_message_size', server.max_http_buffer_size)
        super().__init__(handler, server, **kwargs)

    def __call__(self, environ, start_response):
        self.ws = Server(environ, **self.server_args)
        ret = self.app(self)
        if self.ws.mode == 'gunicorn':
            raise StopIteration()
        if self.ws.mode == 'werkzeug':
            raise ConnectionError()
        return ret


def bound_engineio(server) -> None:
    """Make an engineio server use EngineIoWebSocket (the driver table is shared
    by every server in the process, so this one gets its own copy)."""
    if server._async.get('websocket') is not None:
        server._async = dict(server._async, websocket=EngineIoWebSocket)
