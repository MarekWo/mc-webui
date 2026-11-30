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
from socketio import packet

from app.web.sockets import MAX_MESSAGE_BYTES


class AdmittedOnlyManager(socketio.Manager):
    admitted: Optional[Callable[[str], bool]] = None      # set by AuthGuard.install

    def get_participants(self, namespace, room):
        admitted = self.admitted
        if admitted is None:
            return
        for sid, eio_sid in super().get_participants(namespace, room):
            if admitted(sid):
                yield sid, eio_sid


class TextPacket(packet.Packet):
    """No binary events: nothing in this app sends them, and the library keeps
    every attachment a client announces (and as many as it announces). A client
    that tries is disconnected from the namespace; so is one that sends
    something else that is no packet (the library would log a traceback each)."""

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


# Arguments for SocketIO.init_app(), besides the manager
SOCKETIO_OPTIONS = {'max_http_buffer_size': MAX_MESSAGE_BYTES, 'serializer': TextPacket}
