"""GET /api/v1/ws: the live event stream (R16, ADR-006 section 5).

A plain WebSocket (flask-sock on simple-websocket), JSON text frames. One
handler thread per connection: it is the only thread that sends or closes;
the hub (app/web/ws_hub.py) only fills the client's bounded queue.

Protocol (also in the OpenAPI document):

1. Connect. Past a connection limit (sockets without a valid ``X-MC-Token``
   or session cookie in the handshake: 8 in all and 4 per address until
   their auth frame, and 8 per address in all; the long-lived limit, of which
   viewers get half): close 1013. A browser page of another origin: 1008.
2. Auth on: a handshake with a valid ``X-MC-Token`` (an app) is enough: ready
   comes at once and an auth frame, whenever it arrives, is ignored. Otherwise
   the first frame within 3 s is ``{"type": "auth", "token": ...}`` or
   ``{"type": "auth", "csrf": ...}`` (a browser, with its session cookie). An
   auth frame whose credential is refused: close 4001. No frame in time or
   anything else first: close 1008 (T39: nothing was refused, connect again).
   Auth off: nothing to send (an auth frame is ignored).
   -> ``{"type": "ready", "role", "auth", "ping_interval", "radio"}``
3. Within 10 s (else 1008), ``{"type": "resume", "cursor": <from /sync or the last event>}``: the
   events after it (``{"type": "event", "event": SyncEvent}``), then
   ``{"type": "caught_up", "cursor"}``. A missing or unusable cursor answers
   ``{"type": "resync_required", "cursor", "reason", "radio"}`` (keep it, re-read the
   resources) and then caught_up. No event is lost or repeated between the
   replay and the live stream.
   With ``"mode": "notify"`` (API revision 3) the socket carries alerts
   only: the notify frames of GET /notifications after the cursor (each with
   its own ``cursor``), then ``caught_up`` with ``mode`` and
   ``ping_interval``; live, a notify frame per alert as its event is logged,
   and no events, operations or device status. ``"ping_interval": <s>``
   (notify mode, paired devices only, clamped to 25..300) slows the protocol
   ping. A newer notify socket of the same paired device closes the older
   one (4010). Far behind: ``{"type": "progress", "cursor"}``, then 4008.
   Unknown modes and bad ping intervals are ignored, as an older server would.
   Revision 5, notify mode: ``caught_up`` carries ``notify_settings``
   (``{"enabled", "sound"}``, the device's switches the alerts follow) and a
   ``{"type": "notify_settings", "notify_settings"}`` frame follows each
   change. ``"read_markers": true`` in the resume frame adds
   ``{"type": "read", "conversation", "ts", "cursor"}`` frames for the read
   markers that move (missed ones on resume, then live), in log order with
   the alerts; ``caught_up`` then says ``"read_markers": true``.
4. Live: ``event`` frames; for owners ``{"type": "operation", "event":
   "operation.started|progress|finished", "operation"}`` and, for the client
   that started it, ``{"type": "operation.result", "operation"}`` (never
   sensitive kinds); ``{"type": "device_status", "status": {"connected"}}``;
   for owners (revision 10) ``{"type": "observer_status", "status"}`` when
   the MQTT observer's state changes (app/web/ws_hub.py observer_frame).
   ``{"type": "ping"}`` is answered ``{"type": "pong"}``; the server also
   pings at the protocol level every 25 s and closes 1008 when the pong is
   missing.

Close codes: 1001 shutdown, 1008 origin, no auth or resume frame in time or
missing pong, 1009 frame too big, 1013 busy, 4001 credential refused or revoked
(final: apps drop their pairing on it, so never for a slow link), 4008 lagging (resume
from your cursor), 4009 the event log changed (radio swap or restore:
resync), 4010 replaced by a newer notify socket of the same device.
"""

import json
import logging
import time

import flask_sock
from flask import current_app, request
from flask_sock import Sock
from simple_websocket import ConnectionClosed

from app.api.v1 import api_v1_bp
from app.auth.guard import TOKEN_HEADER, client_ip
from app.auth.service import principal_key
from app.services.notify_backlog import MAX_LIMIT as NOTIFY_PAGE, NotificationBacklog
from app.services.sync import MAX_LIMIT, SyncService, make_cursor, radio_of
from app.web import connections, sockets
from app.web.ws_hub import (CLOSE_LAGGING, CLOSE_LOG_CHANGED, CLOSE_REVOKED, SCAN, SETTINGS,
                             WsClient, notify_settings, notify_settings_frame)

logger = logging.getLogger(__name__)

# flask-sock builds its sockets from this name
flask_sock.Server = sockets.Server
_SendAll = sockets.SendAll      # whole sends, TimeoutError when the peer stops reading

sock = Sock()

AUTH_TIMEOUT = 3.0          # auth frame, when the handshake has no valid token
RESUME_TIMEOUT = 10.0       # resume frame after ready
SEND_TIMEOUT = 10.0         # a client that stops reading is closed (4008)
PING_INTERVAL = 25
MAX_MESSAGE = 4096
MAX_FRAMES_PER_PASS = 10    # client frames handled before the next look at the queue
MAX_REPLAY_PAGES = 20       # past that the client is sent to /sync (4008)
MAX_NOTIFY_PAGES = 10       # notify mode: backlog pages per catch-up (each scans
                            # up to 2000 events, as much as 20 /sync pages in all);
                            # past that a progress frame, then 4008
MODE_ALL = 'all'
MODE_NOTIFY = 'notify'
MODES = (MODE_ALL, MODE_NOTIFY)
# A notify-mode socket may ask for a longer protocol ping (seconds): fewer
# wake-ups of a phone; the server notices a dead peer after up to twice it.
MAX_PING_INTERVAL = 300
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


def _authenticate(ws, guard, known):
    """(principal, session id, credentials) or (None, None, None) after
    closing the socket. ``known``: whose valid credential the handshake
    carried, or None."""
    if not guard.enabled:
        p, sid, _ = guard.authenticate_ws({}, None, None)
        return p, sid, (None, None)
    if known is not None and known.kind == 'token':
        # The handshake's token is the one the frame would repeat: do not make
        # a slow link prove it again in time (T39). Not for a browser's cookie:
        # another port of this host shares it, only the frame's CSRF value
        # proves the page is ours.
        return _check(ws, guard, (request.headers.get(TOKEN_HEADER), None))
    deadline = time.monotonic() + AUTH_TIMEOUT
    raw = None
    while raw is None:
        left = deadline - time.monotonic()
        if left <= 0:
            _close(ws, CLOSE_POLICY, 'auth timeout')     # not 4001: nothing was refused
            return None, None, None
        raw = ws.receive(timeout=left)
    msg = _frame(raw)          # never logged: it carries the credential
    if msg is None or msg.get('type') != 'auth':
        # No credential was presented, so none was refused: not 4001 either
        _close(ws, CLOSE_POLICY, 'auth required')
        return None, None, None
    return _check(ws, guard, (msg.get('token'), msg.get('csrf')))


def _check(ws, guard, creds):
    """_authenticate's answer for these credentials (token, csrf)."""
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
    # frame: they cannot keep it out.
    known = guard.current()
    if known is not None and known.kind == 'anonymous':
        known = None
    if known is None and not (held.take(PER_IP, ip) and held.take(PRE_AUTH, 'all')
                                  and held.take(PRE_AUTH_PER_IP, ip)):
        _close(ws, CLOSE_BUSY, 'too many connections')
        return
    if not guard.origin_allowed():
        logger.warning("Refused /api/v1/ws from Origin %s (Host %s)",
                       (request.headers.get('Origin') or '')[:100], request.host)
        _close(ws, CLOSE_POLICY, 'bad origin')
        return
    principal, session_id, creds = _authenticate(ws, guard, known)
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
                   'auth': 'on' if guard.enabled else 'off', 'ping_interval': PING_INTERVAL,
                   'radio': radio_of(app.db)})
        resume = _wait_for_resume(ws, client)
        if resume is False:
            return
        cursor, mode, ping, reads = resume
        if mode == MODE_NOTIFY:
            client.read_markers = reads
            _serve_notify(ws, app, hub, client, cursor, ping)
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


def _resume_options(msg: dict):
    """(mode, ping interval or None, read markers) of a resume frame.
    Additive: what an older server ignored is ignored here too (an unknown
    mode is the full stream, a ping_interval outside notify mode or not an
    integer is dropped, read_markers counts only as ``true`` in notify mode);
    caught_up tells the client what it got."""
    mode = msg.get('mode')
    if not isinstance(mode, str) or mode not in MODES:
        mode = MODE_ALL
    reads = mode == MODE_NOTIFY and msg.get('read_markers') is True
    ping = msg.get('ping_interval')
    if mode != MODE_NOTIFY or isinstance(ping, bool) or not isinstance(ping, int):
        return mode, None, reads
    return mode, min(max(ping, PING_INTERVAL), MAX_PING_INTERVAL), reads


def _wait_for_resume(ws, client: WsClient):
    """(cursor or None, mode, ping interval or None, read markers) of the
    resume frame, or False when closed."""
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
            options = _resume_options(msg)
            cursor = msg.get('cursor')
            return (cursor if isinstance(cursor, str) else None), *options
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
        _send(ws, {'type': 'resync_required', 'cursor': make_cursor(head),
                   'reason': page['resync_reason'], 'radio': radio_of(db)})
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
        for _ in range(MAX_FRAMES_PER_PASS):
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


# -- notify mode ---------------------------------------------------------------------------
#
# A background service wants alerts, not the event stream (stage 4.1: on a
# busy instance the stream is what keeps waking the phone). Such a socket
# gets the alerts of GET /notifications, read from the event log after its
# cursor: the missed ones on resume, then each new one as its
# ``message.added`` event is logged. Every alert carries the cursor right
# after its event, so a client that resumes from the last cursor it got gets
# each alert once. Nothing else is sent unasked: no events, operations or
# device status. Its ``pong`` carries the cursor as well.


def _serve_notify(ws, app, hub, client: WsClient, cursor, ping) -> None:
    client.notify_only = True
    if not client.key.startswith('device:'):
        # Only a paired device's socket is replaced by its next one (4010);
        # any other one keeps the default, so a dead one frees its slot soon
        ping = None
    hub.load_notify_prefs(client)       # the catch-up follows the device's switches
    backlog = NotificationBacklog(lambda: app.db, app.notifications, client.role)
    first = _page(backlog, cursor, client)
    if first['resync_required']:
        hub.register(client)
        head = app.db.event_cursor()        # read after registering: nothing falls between
        _send(ws, {'type': 'resync_required', 'cursor': make_cursor(head),
                   'reason': first['resync_reason'], 'radio': radio_of(app.db)})
        last = head
    else:
        last = _send_alerts(ws, backlog, first, client)
        if last is None:
            return
        hub.register(client)
        last = _scan(ws, backlog, last, client)
        if last is None:
            return
    hub.replace_notify(client)
    if _closed_by_server(ws, client):
        return
    position = _split(last)
    items, closing = client.get(timeout=0)
    # caught_up carries the switches as they are: no notify_settings before it
    position = _deliver_notify(ws, backlog, client, items, closing, position, settings=False)
    if position is None:
        return
    if ping is not None:
        # simple-websocket reads it again after each ping: from the next one on
        ws.ping_interval = ping
    caught_up = {'type': 'caught_up', 'cursor': _cursor(position), 'mode': MODE_NOTIFY,
                 'ping_interval': ping or PING_INTERVAL,
                 # the switches now: a notify_settings frame follows a change
                 'notify_settings': notify_settings(client)}
    if client.read_markers:
        caught_up['read_markers'] = True
    _send(ws, caught_up)
    _live_notify(ws, backlog, client, position)


def _page(backlog, cursor, client: WsClient) -> dict:
    return backlog.page(cursor, NOTIFY_PAGE, enabled=client.notify_enabled,
                        sound=client.notify_sound, read_markers=client.read_markers)


def _cursor(position) -> str:
    return make_cursor(f'{position[0]}.{position[1]}')


def _send_alerts(ws, backlog, page, client: WsClient):
    """Send the alerts of ``page`` and of the pages after it; the cursor
    after the last one, or None when closed (past MAX_NOTIFY_PAGES: a
    progress frame with the cursor the alerts were sent up to, then 4008)."""
    pages, done = 0, None
    while True:
        if _closed_by_server(ws, client):
            return None
        if not ws.connected:
            return None                     # the client left: stop scanning for it
        pages += 1
        if pages > MAX_NOTIFY_PAGES:
            # Tell the client how far the scan got, so that its next resume
            # starts there instead of scanning the same events again. Not
            # the cursor of ``page``: its alerts were not sent
            _send(ws, {'type': 'progress', 'cursor': done})
            _close(ws, CLOSE_LAGGING, 'too far behind: resume from the progress cursor')
            return None
        if page['resync_required']:         # the log changed under us
            _close(ws, CLOSE_LOG_CHANGED, 'log changed')
            return None
        frames = page['frames'] if 'frames' in page else [
            {'type': 'notify', 'notify': item} for item in page['notifications']]
        for frame in frames:
            _send(ws, frame)
        done = page['cursor']
        if not page['more']:
            return done
        page = _page(backlog, page['cursor'], client)


def _scan(ws, backlog, cursor: str, client: WsClient):
    """The alerts after ``cursor`` up to the head of the log."""
    page = _page(backlog, cursor, client)
    return _send_alerts(ws, backlog, page, client)


def _deliver_notify(ws, backlog, client: WsClient, items, closing, position,
                    settings: bool = True):
    """Advance past queued positions; read the log for alerts where an event
    may call for one. None when the socket was closed."""
    if closing is not None:
        _close(ws, *closing)
        return None
    log_id, seq = position
    for item_log, item_seq, marker in items:
        if item_log is None or item_seq is None:
            if marker is SETTINGS and settings:     # the device's switches changed
                _send(ws, notify_settings_frame(client))
            continue                        # nothing else is queued for this client
        if item_log != log_id:
            _close(ws, CLOSE_LOG_CHANGED, 'log changed')
            return None
        if item_seq <= seq:
            continue
        if marker is SCAN:
            last = _scan(ws, backlog, _cursor((log_id, seq)), client)
            if last is None:
                return None
            last_log, last_seq = _split(last)
            if last_log != log_id:
                _close(ws, CLOSE_LOG_CHANGED, 'log changed')
                return None
            seq = max(seq, last_seq)
        else:
            seq = item_seq
    return log_id, seq


def _live_notify(ws, backlog, client: WsClient, position) -> None:
    while True:
        items, closing = client.get(timeout=1)
        position = _deliver_notify(ws, backlog, client, items, closing, position)
        if position is None:
            return
        for _ in range(MAX_FRAMES_PER_PASS):
            raw = ws.receive(timeout=0)
            if raw is None:
                break
            msg = _frame(raw)
            kind = msg.get('type') if msg else None
            if kind == 'ping':
                _send(ws, {'type': 'pong', 'cursor': _cursor(position)})
            elif kind != 'auth':
                _send(ws, {'type': 'error', 'code': 'unexpected_message',
                           'message': 'only ping is expected now'})
        if not ws.connected:
            return
