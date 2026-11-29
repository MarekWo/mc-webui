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
TOPICS = ('sync.event', 'device_status') + OPERATION_TOPICS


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
                 queue_size: int = 1000):
        self._render = render or _default_render
        self._visible = visible_to or (lambda role, type_: True)
        self._operations = operations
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
