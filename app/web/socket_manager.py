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
    that tries is disconnected from the namespace."""

    def decode(self, encoded_packet):
        attachments = super().decode(encoded_packet)
        if attachments or self.packet_type in (packet.BINARY_EVENT, packet.BINARY_ACK):
            self.packet_type, self.data, self.id = packet.DISCONNECT, None, None
        return 0
