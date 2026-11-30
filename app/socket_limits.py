"""
Limits on what one Socket.IO client can make the server keep in memory.

The libraries bound a message only after all of it has arrived, and binary
attachments not at all, and neither needs a login:

- python-engineio checks the size of a WebSocket message once it is complete,
  so one that never ends is collected for ever. EngineIoWebSocket refuses it
  while it arrives, and stops reading a client that sends faster than it is
  served.
- python-socketio keeps every binary attachment a client announces, and as
  many as it announces. TextPacket refuses binary packets: nothing here uses
  them.
"""

import simple_websocket
from engineio.async_drivers._websocket_wsgi import SimpleWebSocketWSGI
from socketio import packet
from wsproto.frame_protocol import CloseReason

# Clients send console commands and nothing larger.
MAX_MESSAGE_BYTES = 64 * 1024
MAX_UNREAD_MESSAGES = 64
MAX_UNREAD_BYTES = 4 * MAX_MESSAGE_BYTES


class _Server(simple_websocket.Server):
    """simple-websocket's server, with a bound on unread messages."""

    def _thread(self):
        # The reader may end (message too big, protocol error) after waking a
        # handler that still saw `connected` and went back to wait. Wake it
        # again once the connection is over, or its thread stays for ever.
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
        if len(unread) > MAX_UNREAD_MESSAGES or (
                len(unread) > 1 and sum(len(m) for m in unread) > MAX_UNREAD_BYTES):
            if self.connected:
                self.close(CloseReason.POLICY_VIOLATION, 'too many unread messages')
            self.input_buffer.clear()
            keep_going = False
        return keep_going


class EngineIoWebSocket(SimpleWebSocketWSGI):
    """Engine.IO's WebSocket with a limit on the message being received."""

    def __init__(self, handler, server, **kwargs):
        kwargs.setdefault('max_message_size', server.max_http_buffer_size)
        super().__init__(handler, server, **kwargs)

    def __call__(self, environ, start_response):
        self.ws = _Server(environ, **self.server_args)
        ret = self.app(self)
        if self.ws.mode == 'gunicorn':
            raise StopIteration()
        if self.ws.mode == 'werkzeug':
            raise ConnectionError()
        return ret


class TextPacket(packet.Packet):
    """A Socket.IO packet that is never binary. A client that sends a binary
    one, or something that is no packet at all, is disconnected from the
    namespace."""

    def __init__(self, *args, encoded_packet=None, **kwargs):
        if encoded_packet is not None and not encoded_packet:
            encoded_packet = str(packet.DISCONNECT)         # an empty one
        super().__init__(*args, encoded_packet=encoded_packet, **kwargs)

    def decode(self, encoded_packet):
        try:
            attachments = super().decode(encoded_packet)
            bad = attachments or self.packet_type not in (
                packet.CONNECT, packet.DISCONNECT, packet.EVENT, packet.ACK)
            if self.packet_type in (packet.EVENT, packet.ACK):
                bad = bad or not (isinstance(self.data, list) and (
                    self.packet_type == packet.ACK or (self.data and isinstance(self.data[0], str))))
        except Exception:
            bad, self.namespace = True, None
        if bad:
            self.packet_type, self.data, self.id = packet.DISCONNECT, None, None
        return 0


# Arguments for SocketIO.init_app()
OPTIONS = {'max_http_buffer_size': MAX_MESSAGE_BYTES, 'serializer': TextPacket}


def bound_websocket(engineio_server) -> None:
    """Make an Engine.IO server use EngineIoWebSocket. The driver table is
    shared by every server in the process, so this one gets its own copy."""
    if engineio_server._async.get('websocket') is not None:
        engineio_server._async = dict(engineio_server._async, websocket=EngineIoWebSocket)
