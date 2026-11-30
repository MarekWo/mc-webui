"""GET /api/v1/ws: the live event stream (R16, ADR-006 section 5).

A plain WebSocket (flask-sock on simple-websocket), JSON text frames. One
handler thread per connection: it is the only thread that sends or closes;
the hub (app/web/ws_hub.py) only fills the client's bounded queue.

Protocol (also in the OpenAPI document):

1. Connect. Past a connection limit (sockets without a valid ``X-MC-Token``
   or session cookie in the handshake: 8 in all and 4 per address until
   their auth frame; 8 per address in all; the long-lived limit, of which
   viewers get half): close 1013. A browser page of another origin: 1008.
2. Auth on: the first frame within 3 s is ``{"type": "auth", "token": ...}``
   (an app) or ``{"type": "auth", "csrf": ...}`` (a browser, with its session
   cookie). Anything else, a bad credential or no frame in time: close 4001.
   Auth off: nothing to send (an auth frame is ignored).
   -> ``{"type": "ready", "role", "auth", "ping_interval"}``
3. Within 10 s (else 1008), ``{"type": "resume", "cursor": <from /sync or the last event>}``: the
   events after it (``{"type": "event", "event": SyncEvent}``), then
   ``{"type": "caught_up", "cursor"}``. A missing or unusable cursor answers
   ``{"type": "resync_required", "cursor"}`` (keep it, re-read the
   resources) and then caught_up. No event is lost or repeated between the
   replay and the live stream.
4. Live: ``event`` frames; for owners ``{"type": "operation", "event":
   "operation.started|progress|finished", "operation"}`` and, for the client
   that started it, ``{"type": "operation.result", "operation"}`` (never
   sensitive kinds); ``{"type": "device_status", "status": {"connected"}}``.
   ``{"type": "ping"}`` is answered ``{"type": "pong"}``; the server also
   pings at the protocol level every 25 s and closes 1008 when the pong is
   missing.

Close codes: 1001 shutdown, 1008 origin or missing pong, 1009 frame too big,
1013 busy, 4001 auth failed or credential revoked, 4008 lagging (resume
from your cursor), 4009 the event log changed (radio swap or restore:
resync).
"""

import json
import logging
import time

from flask import current_app, request
from flask_sock import Sock
from simple_websocket import ConnectionClosed

from app.api.v1 import api_v1_bp
from app.auth.guard import client_ip
from app.auth.service import principal_key
from app.services.sync import MAX_LIMIT, SyncService, make_cursor
from app.web import connections
from app.web.ws_hub import CLOSE_LAGGING, CLOSE_LOG_CHANGED, CLOSE_REVOKED, WsClient

logger = logging.getLogger(__name__)

sock = Sock()

AUTH_TIMEOUT = 3.0          # first frame after connect
RESUME_TIMEOUT = 10.0       # resume frame after ready
SEND_TIMEOUT = 10.0         # a client that stops reading is closed (4008)
PING_INTERVAL = 25
MAX_MESSAGE = 4096
MAX_REPLAY_PAGES = 20       # past that the client is sent to /sync (4008)
CLOSE_BUSY = 1013
CLOSE_POLICY = 1008
CLOSE_INTERNAL = 1011

SERVER_OPTIONS = {'ping_interval': PING_INTERVAL, 'max_message_size': MAX_MESSAGE}

# Admission (security review H2). Unauthenticated sockets never touch the
# shared long-lived limiter: they have their own small pool and a per-address
# cap, and a short deadline. After auth a socket takes a shared slot; viewers
# and anonymous (demo) clients together get at most half of the shared limit.
PRE_AUTH = connections.CountLimiter(connections.pre_auth_limit())      # key: 'all'; 8
PRE_AUTH_PER_IP = connections.CountLimiter(4)
PER_IP = connections.CountLimiter(8)


class _SendAll:
    """The handler's view of the socket: whole sends with a timeout.

    simple-websocket writes frames with ``sock.send`` and no timeout, so a
    client that stops reading would pin this handler thread for ever (review
    M1). ``sendall`` under ``settimeout`` raises TimeoutError instead, and a
    frame is never half-written."""

    def __init__(self, sock, timeout: float):
        self._sock = sock
        sock.settimeout(timeout)

    def send(self, data):
        self._sock.sendall(data)
        return len(data)

    def __getattr__(self, name):
        return getattr(self._sock, name)


def _send(ws, frame: dict) -> None:
    ws.send(json.dumps(frame, separators=(',', ':'), default=str))


def _close(ws, code: int, reason: str) -> None:
    try:
        ws.close(reason=code, message=reason)
    except Exception:           # already closed, or the peer reset the connection
        pass


def _frame(raw):
    """A client frame as a dict, or None."""
    if not isinstance(raw, str):
        return None
    try:
        value = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def _split(cursor: str):
    log_id, seq = cursor.rsplit('.', 1)
    return log_id, int(seq)


class _Held:
    """Admission slots this connection holds; released in one place."""

    def __init__(self):
        self._held = []

    def take(self, limiter, key, *args) -> bool:
        if not limiter.acquire(key, *args):
            return False
        self._held.append((limiter, key))
        return True

    def drop(self, limiter, key) -> None:
        if (limiter, key) in self._held:
            self._held.remove((limiter, key))
            limiter.release(key)

    def release_all(self) -> None:
        while self._held:
            limiter, key = self._held.pop()
            limiter.release(key)


@sock.route('/ws', bp=api_v1_bp)
def websocket(ws):
    # Everything is caught here: an exception reaching Flask would write an
    # HTTP error response onto the upgraded socket.
    held = _Held()
    try:
        try:
            ws.sock = _SendAll(ws.sock, SEND_TIMEOUT)
        except Exception:
            logger.debug("no send timeout on this socket", exc_info=True)
        _serve(ws, held)
    except TimeoutError:
        try:
            ws.sock.settimeout(1)                    # the close frame may not fit either
        except Exception:
            pass
        _close(ws, CLOSE_LAGGING, 'not reading')
    except (ConnectionClosed, OSError):
        pass                    # the client went away
    except Exception:
        logger.exception("/api/v1/ws failed")
        _close(ws, CLOSE_INTERNAL, 'internal error')
    finally:
        held.release_all()


def _authenticate(ws, guard):
    """(principal, session id, credentials) or (None, None, None) after
    closing the socket."""
    if not guard.enabled:
        p, sid, _ = guard.authenticate_ws({}, None, None)
        return p, sid, (None, None)
    deadline = time.monotonic() + AUTH_TIMEOUT
    raw = None
    while raw is None:
        left = deadline - time.monotonic()
        if left <= 0:
            _close(ws, CLOSE_REVOKED, 'auth timeout')
            return None, None, None
        raw = ws.receive(timeout=left)
    msg = _frame(raw)          # never logged: it carries the credential
    if msg is None or msg.get('type') != 'auth':
        _close(ws, CLOSE_REVOKED, 'auth required')
        return None, None, None
    creds = (msg.get('token'), msg.get('csrf'))
    principal, session_id, reason = guard.authenticate_ws(
        request.cookies, creds[0], creds[1], ip=client_ip())
    if principal is None:
        _close(ws, CLOSE_POLICY if reason == 'bad_origin' else CLOSE_REVOKED, reason)
        return None, None, None
    return principal, session_id, creds


def _serve(ws, held: _Held):
    app = current_app._get_current_object()
    guard, hub = app.auth_guard, app.ws_hub
    ip = client_ip() or '?'
    conn = ('ws', id(ws))
    # A client whose handshake already carries a valid credential (a browser's
    # cookie, an app's X-MC-Token) does not queue with strangers for the auth
    # frame it still has to send: they cannot keep it out.
    known = guard.current()
    known = known is not None and known.kind != 'anonymous'
    if not (held.take(PER_IP, ip) and (known or (
            held.take(PRE_AUTH, 'all') and held.take(PRE_AUTH_PER_IP, ip)))):
        _close(ws, CLOSE_BUSY, 'too many connections')
        return
    if not guard.origin_allowed():
        logger.warning("Refused /api/v1/ws from Origin %s (Host %s)",
                       (request.headers.get('Origin') or '')[:100], request.host)
        _close(ws, CLOSE_POLICY, 'bad origin')
        return
    principal, session_id, creds = _authenticate(ws, guard)
    held.drop(PRE_AUTH_PER_IP, ip)
    held.drop(PRE_AUTH, 'all')
    if principal is None:
        return
    if not held.take(connections.limiter, conn):
        _close(ws, CLOSE_BUSY, 'too many connections')
        return
    if not principal.is_owner:
        if not held.take(connections.non_owners, 'all', connections.non_owner_limit()):
            _close(ws, CLOSE_BUSY, 'too many viewer connections')
            return
    client = WsClient(principal, principal_key(principal), principal.role,
                      maxlen=hub.queue_size, session_id=session_id)
    guard_key = f'ws:{id(client)}'
    # Register first, then look the credential up again: a revocation that
    # landed between the two would otherwise be missed (review L1).
    guard.register_ws(guard_key, principal, session_id,
                      lambda: client.request_close(CLOSE_REVOKED, 'revoked'))
    try:
        if guard.enabled:
            again, _, _ = guard.authenticate_ws(request.cookies, creds[0], creds[1])
            if again is None or again.role != principal.role:
                _close(ws, CLOSE_REVOKED, 'revoked')
                return
        _send(ws, {'type': 'ready', 'role': principal.role,
                   'auth': 'on' if guard.enabled else 'off', 'ping_interval': PING_INTERVAL})
        cursor = _wait_for_resume(ws, client)
        if cursor is False:
            return
        position = _replay(ws, app.db, hub, client, cursor)
        if position is None:
            return
        _live(ws, client, position)
    finally:
        hub.unregister(client)
        guard.unregister_ws(guard_key)


def _closed_by_server(ws, client: WsClient) -> bool:
    """Close now when the credential was revoked (or shutdown) meanwhile."""
    if client.closing is None:
        return False
    _close(ws, *client.closing)
    return True


def _wait_for_resume(ws, client: WsClient):
    """The cursor of the resume frame (None for none), or False when closed."""
    deadline = time.monotonic() + RESUME_TIMEOUT
    while True:
        if _closed_by_server(ws, client):
            return False
        if time.monotonic() >= deadline:
            _close(ws, CLOSE_POLICY, 'resume timeout')
            return False
        raw = ws.receive(timeout=1)
        if raw is None:
            if not ws.connected:
                return False
            continue
        msg = _frame(raw)
        kind = msg.get('type') if msg else None
        if kind == 'resume':
            cursor = msg.get('cursor')
            return cursor if isinstance(cursor, str) else None
        if kind == 'ping':
            _send(ws, {'type': 'pong'})
        elif kind != 'auth':
            _send(ws, {'type': 'error', 'code': 'resume_expected',
                       'message': 'send {"type": "resume", "cursor": ...} first'})


def _replay(ws, db, hub, client: WsClient, cursor):
    """Send what happened after ``cursor`` and register for live events
    without a gap: page unsubscribed, register, read the gap, then drop the
    queued events the replay already sent. Returns (log id, seq) or None."""
    sync = SyncService(lambda: db)
    role = client.role
    page = sync.page(cursor, MAX_LIMIT, role)
    if page['resync_required']:
        hub.register(client)
        head = db.event_cursor()            # read after registering: nothing falls between
        _send(ws, {'type': 'resync_required', 'cursor': make_cursor(head)})
        last = head
    else:
        last = _send_pages(ws, sync, page, role, client)
        if last is None:
            return None
        hub.register(client)
        gap = sync.page(last, MAX_LIMIT, role)
        if gap['resync_required']:          # the log changed under us
            _close(ws, CLOSE_LOG_CHANGED, 'log changed')
            return None
        last = _send_pages(ws, sync, gap, role, client)
        if last is None:
            return None
    position = _split(last)
    items, closing = client.get(timeout=0)
    position = _deliver(ws, items, closing, position)
    if position is None:
        return None
    _send(ws, {'type': 'caught_up', 'cursor': make_cursor(f'{position[0]}.{position[1]}')})
    return position


def _send_pages(ws, sync, page, role, client: WsClient):
    """The cursor after the last page, or None when closed meanwhile (also
    past MAX_REPLAY_PAGES: a client that far behind catches up with /sync)."""
    pages = 0
    while True:
        if _closed_by_server(ws, client):
            return None
        pages += 1
        if pages > MAX_REPLAY_PAGES:
            _close(ws, CLOSE_LAGGING, 'too far behind: catch up with /api/v1/sync')
            return None
        for event in page['events']:
            _send(ws, {'type': 'event', 'event': event})
        if not page['more']:
            return page['cursor']
        page = sync.page(page['cursor'], MAX_LIMIT, role)


def _deliver(ws, items, closing, position):
    """Send queued frames past ``position``; None when the socket was closed."""
    if closing is not None:
        _close(ws, *closing)
        return None
    log_id, seq = position
    for item_log, item_seq, frame in items:
        if item_log is not None:
            if item_log != log_id:
                _close(ws, CLOSE_LOG_CHANGED, 'log changed')
                return None
            if item_seq is not None:
                if item_seq <= seq:
                    continue
                seq = item_seq
        if frame is not None:
            ws.send(frame)
    return log_id, seq


def _live(ws, client: WsClient, position) -> None:
    while True:
        items, closing = client.get(timeout=1)
        position = _deliver(ws, items, closing, position)
        if position is None:
            return
        while True:
            raw = ws.receive(timeout=0)
            if raw is None:
                break
            msg = _frame(raw)
            kind = msg.get('type') if msg else None
            if kind == 'ping':
                _send(ws, {'type': 'pong'})
            elif kind != 'auth':
                _send(ws, {'type': 'error', 'code': 'unexpected_message',
                           'message': 'only ping is expected now'})
        if not ws.connected:
            return
