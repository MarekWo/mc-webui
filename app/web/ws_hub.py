"""Fan-out of live events to /api/v1/ws clients (R16, ADR-006 section 5).

Publishers (the DB writer thread for ``sync.event``, the radio loop or an
operation thread for the rest) call ``on_bus``: the frame is serialised once
and offered to every client's bounded queue. ``offer`` never does I/O and
never waits; a client whose queue is full is marked for closing with 4008
("lagging": catch up with /api/v1/sync from your cursor, Marek 2026-11-29).

Only the client's own handler thread sends and closes its socket. Revocation,
overflow, a radio-DB change and shutdown only set ``closing``.

No Flask here. Event rendering and the viewer filter are injected
(app/services/sync.py), so this module stays testable without sockets.
"""
import json
import threading
from collections import deque
from typing import Any, Callable, Dict, Optional, Tuple

CLOSE_LAGGING = 4008
CLOSE_LOG_CHANGED = 4009
CLOSE_REVOKED = 4001
CLOSE_SHUTDOWN = 1001

OPERATION_TOPICS = ('operation.started', 'operation.progress', 'operation.finished')
NOTIFY_TOPIC = 'notify'
TOPICS = ('sync.event', 'device_status', NOTIFY_TOPIC) + OPERATION_TOPICS

# Payload key (bool) of a notify for owners only; mirrors app.events.bus.
_OWNER_ONLY = 'owner_only'


class WsClient:
    """One connected client: principal, a bounded queue, a close request."""

    def __init__(self, principal, key: str, role: str, maxlen: int = 1000,
                 session_id: Optional[str] = None):
        self.principal = principal
        self.key = key                 # app.auth.service.principal_key(principal)
        self.role = role
        self.session_id = session_id
        self.maxlen = maxlen
        self._items: deque = deque()
        self._cond = threading.Condition()
        self.closing: Optional[Tuple[int, str]] = None
        # R17: a paired device's own switches (server DB devices row); a
        # browser session or anonymous client has none and gets every
        # notify it may see (its master switch is local).
        self.notify_enabled = True
        self.notify_sound = True

    def offer(self, item) -> bool:
        """Queue ``item`` (log_id, seq, frame); False when closing or full."""
        with self._cond:
            if self.closing is not None:
                return False
            if len(self._items) >= self.maxlen:
                self.closing = (CLOSE_LAGGING, 'lagging')
                self._items.clear()
                self._cond.notify_all()
                return False
            self._items.append(item)
            self._cond.notify_all()
            return True

    def get(self, timeout: float = 1.0):
        """(items, closing): waits up to ``timeout`` for something to do."""
        with self._cond:
            if not self._items and self.closing is None:
                self._cond.wait(timeout)
            items = list(self._items)
            self._items.clear()
            return items, self.closing

    def request_close(self, code: int, reason: str) -> None:
        with self._cond:
            if self.closing is None:
                self.closing = (code, reason)
            self._cond.notify_all()


def _default_render(event: dict) -> Tuple[Optional[str], Optional[int], dict]:
    return event.get('log'), event.get('seq'), {k: v for k, v in event.items() if k != 'seq'}


class WsHub:
    def __init__(self, render: Callable[[dict], Tuple[Optional[str], Optional[int], dict]] = None,
                 visible_to: Callable[[str, str], bool] = None, operations=None,
                 queue_size: int = 1000,
                 notify_prefs: Callable[[Any], Optional[dict]] = None):
        self._render = render or _default_render
        self._visible = visible_to or (lambda role, type_: True)
        self._operations = operations
        # R17: client -> {'enabled', 'sound'} of its device row, or None
        self._notify_prefs = notify_prefs
        self.queue_size = queue_size
        self._clients: Dict[int, WsClient] = {}
        self._lock = threading.Lock()
        self._subs = []

    # -- wiring ------------------------------------------------------------

    def attach(self, *buses) -> None:
        """Subscribe to each distinct bus (create_app's and, in tests, the
        fake radio's own)."""
        seen = set()
        for bus in buses:
            if bus is None or id(bus) in seen:
                continue
            seen.add(id(bus))
            self._subs.append(bus.subscribe(self.on_bus, TOPICS))

    def detach(self) -> None:
        for sub in self._subs:
            sub.unsubscribe()
        self._subs = []

    def register(self, client: WsClient) -> None:
        with self._lock:
            self._clients[id(client)] = client
        # Read the device's switches after registering: a change committed
        # meanwhile is either read here or applied by set_notify_prefs.
        if self._notify_prefs is not None:
            try:
                prefs = self._notify_prefs(client)
            except Exception:
                prefs = None
            if prefs:
                client.notify_enabled, client.notify_sound = prefs['enabled'], prefs['sound']

    def unregister(self, client: WsClient) -> None:
        with self._lock:
            self._clients.pop(id(client), None)

    def clients(self):
        with self._lock:
            return list(self._clients.values())

    # -- fan-out -----------------------------------------------------------

    def on_bus(self, topic: str, payload: Any) -> None:
        if topic == 'sync.event':
            self._fan_event(payload)
        elif topic in OPERATION_TOPICS:
            self._fan_operation(topic, payload)
        elif topic == NOTIFY_TOPIC:
            self._fan_notify(payload)
        elif topic == 'device_status':
            frame = json.dumps({'type': 'device_status', 'status': payload}, default=str)
            for c in self.clients():
                c.offer((None, None, frame))

    def _fan_event(self, event: dict) -> None:
        log_id, seq, public = self._render(event)
        frame = json.dumps({'type': 'event', 'event': public}, default=str)   # once
        type_ = event.get('type', '')
        for c in self.clients():
            if self._visible(c.role, type_):
                c.offer((log_id, seq, frame))
            else:
                # Still tell the client how far it got, so its cursor advances.
                c.offer((log_id, seq, None))

    def _fan_notify(self, payload: dict) -> None:
        """A live-only ``notify`` frame (R17): no log position, no cursor.

        Reaches a client only when it may see the message: an owner-only
        notify (a DM from a non-chat contact, a CLI text, a post in a room
        not shared with viewers) goes to owners, and so does any DM with a
        txt_type (belt and braces: the read model hides those from viewers),
        except a room post (txt_type 2, reason 'room') whose flag is off: the
        room is shared (R18). CLI texts (txt_type 1, 3) never reach viewers.
        A device with notifications off gets none.
        """
        if not isinstance(payload, dict):
            return
        reason = payload.get('reason')
        txt_type = payload.get('txt_type') or 0
        shared_room_post = reason == 'room' and txt_type == 2
        owner_only = bool(payload.get(_OWNER_ONLY)) or (
            reason in ('dm', 'room') and bool(txt_type) and not shared_room_post)
        body = {k: v for k, v in payload.items() if k != _OWNER_ONLY}
        frames = {}
        for c in self.clients():
            if owner_only and c.role != 'owner':
                continue
            if not c.notify_enabled:
                continue
            sound = bool(c.notify_sound)
            if sound not in frames:
                frames[sound] = json.dumps({'type': 'notify', 'notify': dict(body, sound=sound)},
                                           default=str)
            c.offer((None, None, frames[sound]))

    def set_notify_prefs(self, key: str, enabled: Optional[bool] = None,
                         sound: Optional[bool] = None) -> int:
        """Apply a device's changed switches to its live sockets."""
        n = 0
        for c in self.clients():
            if c.key != key:
                continue
            if enabled is not None:
                c.notify_enabled = bool(enabled)
            if sound is not None:
                c.notify_sound = bool(sound)
            n += 1
        return n

    def _fan_operation(self, topic: str, payload: dict) -> None:
        frame = json.dumps({'type': 'operation', 'event': topic, 'operation': payload}, default=str)
        owners = [c for c in self.clients() if c.role == 'owner']
        for c in owners:
            c.offer((None, None, frame))
        if topic != 'operation.finished' or self._operations is None:
            return
        op = self._operations.operation(payload.get('id'))
        if op is None or op.sensitive or not op.started_by or payload.get('state') != 'succeeded':
            return
        targets = [c for c in owners if c.key == op.started_by]
        if not targets:
            return
        result = self._operations.result(op.id)
        frame = json.dumps({'type': 'operation.result', 'operation': result}, default=str)
        for c in targets:
            c.offer((None, None, frame))

    # -- closing -----------------------------------------------------------

    def close_matching(self, predicate: Callable[[WsClient], bool], code: int, reason: str) -> int:
        n = 0
        for c in self.clients():
            if predicate(c):
                c.request_close(code, reason)
                n += 1
        return n

    def shutdown(self) -> None:
        self.close_matching(lambda c: True, CLOSE_SHUTDOWN, 'server shutting down')
