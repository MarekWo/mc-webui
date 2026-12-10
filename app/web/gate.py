"""Admission control in front of everything (Flask and Socket.IO).

Outermost WSGI layer but for ProxyFix, so it sees the client address the proxy
reports. Each request either carries a valid credential (session cookie or
``X-MC-Token``) or is anonymous:

- **Requests without the owner's credential share small parts of the thread
  pool** (app/web/connections.py): one for logging in and pairing, one for the
  rest without a credential, one for viewers. A client address (or a viewer's
  device) gets at most three quarters of one: all clients of one proxy may
  share an address, so a small fixed cap per address would lock them out
  together. A burst waits a moment; then 503. Their bodies are bounded and must
  have a length, and a connection still open after ``SHARED_SECONDS`` is cut.
  ``/health`` is always answered.
- **Socket.IO needs a credential at the HTTP request already** (demo mode and
  ``MC_AUTH=off`` excepted): without one no session is opened, no packet is
  parsed and no thread is held. The namespace connect still checks CSRF, role
  and revocation (app/auth/guard.py).
- **Socket.IO long polls and WebSockets are counted for as long as they hold a
  thread**, whether or not they join a namespace.

Authorisation is not decided here: the guard does that for every request.
"""

import logging
import socket
import threading
import time
from typing import Dict, Optional
from urllib.parse import parse_qs

from werkzeug.wrappers import Request

from app.auth.service import principal_key
from app.web import connections

logger = logging.getLogger(__name__)

SOCKETIO_PREFIX = '/socket.io'
WS_PATH = '/api/v1/ws'          # has its own pool until its auth frame
ALWAYS_ANSWERED = frozenset({'/health', '/health/strict'})

# Small answers, read whole before a thread is taken: nobody can hold these.
LOGIN_PATHS = frozenset({'/login', '/setup', '/logout', '/api/v1/server',
                         '/api/v1/auth/pair', '/api/v1/auth/token',
                         '/api/v1/auth/demo-device', '/auth/app-signin'})

SHARED_SECONDS = 60.0           # a request without a credential
VIEWER_SECONDS = 120.0          # a viewer's: sending may wait for the radio
WAIT_SECONDS = 2.0              # for a place in a full pool
REAP_EVERY = 1.0
MAX_ANONYMOUS_SESSIONS = 100    # open Engine.IO sessions before a visitor's is refused


def _share(limit: int) -> int:
    """What one address may take of a pool."""
    return max(1, limit * 3 // 4)


def raw_socket(environ):
    return environ.get('gunicorn.socket') or environ.get('werkzeug.socket')


def cut(sock) -> None:
    """End a connection from any thread: a blocked read or write returns."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except (OSError, AttributeError):
        pass


class _Live:
    """One request being served: what it holds and how to end it.
    ``still_valid()`` resolves its credential again: cut once that is gone."""

    def __init__(self, environ, deadline: Optional[float] = None, still_valid=None):
        self.sock = raw_socket(environ)
        self.deadline = deadline
        self.still_valid = still_valid
        self.held = []

    def take(self, limiter, key, *args) -> bool:
        if not limiter.acquire(key, *args):
            return False
        self.held.append((limiter, key))
        return True


class _Body:
    """The response body of a counted request; close() gives its slots back."""

    def __init__(self, body, done):
        self._body = body
        self._iter = None
        self._done = done

    def __iter__(self):
        return self

    def __next__(self):
        if self._iter is None:
            self._iter = iter(self._body)
        try:
            return next(self._iter)
        except StopIteration:
            self._done()            # all sent; close() may come later
            raise

    def close(self):
        try:
            if hasattr(self._body, 'close'):
                self._body.close()
        finally:
            self._done()


class Gate:
    def __init__(self, wsgi_app, guard, socketio_server=None):
        self.wsgi_app = wsgi_app
        self.guard = guard
        self.sio = socketio_server
        self.anonymous = connections.CountLimiter(connections.anonymous_limit())
        self.logins = connections.CountLimiter(connections.login_limit())
        self.viewers = connections.CountLimiter(connections.viewer_limit())
        self.waiting = connections.CountLimiter(connections.waiting_limit())
        self._live: Dict[int, _Live] = {}
        self._lock = threading.Lock()
        self._reaping = False

    # ------------------------------------------------------------ requests

    def __call__(self, environ, start_response):
        path = '/' + (environ.get('PATH_INFO') or '').lstrip('/')     # as Werkzeug routes it
        req = Request(environ, populate_request=False)

        def resolve():
            return self.guard.resolve_request(req)

        try:
            principal = resolve()
        except Exception:
            logger.exception("credential lookup failed")
            principal = None
        if path == SOCKETIO_PREFIX or path.startswith(SOCKETIO_PREFIX + '/'):
            return self._socketio(req, environ, start_response, principal, resolve)
        if path == WS_PATH:
            # Counted by its handler. Once it is over, the WebSocket library's
            # reader thread may still sit in recv() on the socket: end it.
            return self._serve(environ, start_response, _Live(environ))
        if path in ALWAYS_ANSWERED:
            return self.wsgi_app(environ, start_response)
        return self._short(req, environ, start_response, principal, resolve,
                           self.logins if path in LOGIN_PATHS else self.anonymous)

    def _short(self, req, environ, start_response, principal, resolve, pool):
        """A request that is not meant to last."""
        refusal = _bad_body(environ)
        if principal is not None and principal.is_owner:
            if refusal is None:
                return self.wsgi_app(environ, start_response)
            # The owner may send a larger body; a thread waits for it, so the
            # connection ends when the credential does.
            return self._serve(environ, start_response, _Live(environ, still_valid=resolve))
        if refusal:
            return _refuse(environ, start_response, *refusal)
        if _anonymous(principal):
            who, seconds, valid = connections.address_key(req.remote_addr), SHARED_SECONDS, None
        else:
            pool = self.viewers
            who, seconds, valid = principal_key(principal), VIEWER_SECONDS, resolve
        live = _Live(environ, deadline=time.monotonic() + seconds, still_valid=valid)
        if not (self._take(live, pool, who) or self._wait_for(live, pool, who)):
            return _refuse(environ, start_response, 503, 'busy')
        return self._serve(environ, start_response, live)

    def _take(self, live, pool, who) -> bool:
        if live.take(pool, ('one', who), _share(pool.limit)):
            if live.take(pool, 'all'):
                return True
            self._release(live)
        return False

    def _wait_for(self, live, pool, who) -> bool:
        """A burst (a page's files over an h2 proxy) gets its place in a moment."""
        if not self.waiting.acquire('all'):
            return False
        try:
            until = time.monotonic() + WAIT_SECONDS
            while time.monotonic() < until:
                time.sleep(0.05)
                if self._take(live, pool, who):
                    return True
            return False
        finally:
            self.waiting.release('all')

    # ------------------------------------------------------------ Socket.IO

    def _socketio(self, req, environ, start_response, principal, resolve):
        if principal is None:
            return _refuse(environ, start_response, 401, 'auth_required')
        if not self.guard.origin_allowed(req):
            logger.warning("Refused a Socket.IO request from Origin %s (Host %s): set MC_PUBLIC_URL "
                           "to the address browsers use if this is your own page",
                           (req.headers.get('Origin') or '')[:100], req.host)
            return _refuse(environ, start_response, 403, 'bad_origin')
        query = parse_qs(environ.get('QUERY_STRING', ''))
        if _anonymous(principal) and 'sid' not in query and self._too_many_sessions(req):
            return _refuse(environ, start_response, 503, 'busy')       # a session costs a thread or two
        upgrade = (environ.get('HTTP_UPGRADE') or '').lower() == 'websocket'
        if not upgrade and not (req.method == 'GET' and 'sid' in query):
            # Opening a session or posting packets: short, like any request.
            return self._short(req, environ, start_response, principal, resolve, self.anonymous)
        live = _Live(environ, still_valid=resolve)
        if not self._take_long_lived(live, principal, req.remote_addr):
            self._release(live)
            return _refuse(environ, start_response, 503, 'busy')
        return self._serve(environ, start_response, live)

    def _too_many_sessions(self, req) -> bool:
        """Each open Engine.IO session costs a thread or two."""
        if self.sio is None:
            return False
        if len(self.sio.eio.sockets) >= MAX_ANONYMOUS_SESSIONS:
            return True
        who = connections.address_key(req.remote_addr)
        mine = sum(connections.address_key(env.get('REMOTE_ADDR')) == who
                   for env in list(self.sio.environ.values()))
        return mine >= _share(MAX_ANONYMOUS_SESSIONS)

    @staticmethod
    def _take_long_lived(live, principal, address) -> bool:
        if not principal.is_owner:
            cap, pool = connections.non_owner_limit(), connections.non_owners
            who = ('one', connections.address_key(address))
            if not (live.take(pool, who, _share(cap))
                    and live.take(pool, 'all', cap)):
                return False
        return live.take(connections.limiter, ('gate', id(live)))

    # ------------------------------------------------------------ bookkeeping

    @staticmethod
    def _release(live) -> None:
        while live.held:
            limiter, key = live.held.pop()
            limiter.release(key)

    def _serve(self, environ, start_response, live):
        upgrade = bool(environ.get('HTTP_UPGRADE'))
        if live.sock is not None:           # nothing to cut under a test client
            with self._lock:
                self._live[id(live)] = live
            if live.deadline is not None:
                self._start_reaper()

        def done():
            with self._lock:
                self._live.pop(id(live), None)
            if upgrade:
                cut(live.sock)
            self._release(live)

        try:
            body = self.wsgi_app(environ, start_response)
        except BaseException:               # gunicorn WebSockets end in StopIteration
            done()
            raise
        return _Body(body, done)

    def _start_reaper(self) -> None:
        with self._lock:
            if self._reaping:
                return
            self._reaping = True
        try:
            threading.Thread(target=self._reap, name='gate-reaper', daemon=True).start()
        except RuntimeError:            # no thread left: the next request tries again
            self._reaping = False

    def _reap(self) -> None:
        """Runs while there is a request with a deadline."""
        while True:
            time.sleep(REAP_EVERY)
            self.reap_expired()
            with self._lock:
                if not any(lv.deadline is not None for lv in self._live.values()):
                    self._reaping = False
                    return

    def reap_expired(self) -> int:
        """Cut requests past their deadline."""
        now = time.monotonic()
        with self._lock:
            late = [lv for lv in self._live.values()
                    if lv.deadline is not None and now >= lv.deadline]
        for lv in late:
            cut(lv.sock)
        return len(late)

    def drop_revoked(self) -> int:
        """Cut connections whose credential is gone (Socket.IO namespaces are
        disconnected already; this gives the thread back too)."""
        with self._lock:
            entries = [lv for lv in self._live.values() if lv.still_valid is not None]
        dead = [lv for lv in entries if lv.still_valid() is None]
        for lv in dead:
            cut(lv.sock)
        return len(dead)


def _anonymous(principal) -> bool:
    return principal is None or principal.kind == 'anonymous'


def _bad_body(environ):
    """Not the owner: declare a small body, or get no thread for it."""
    if environ.get('HTTP_TRANSFER_ENCODING'):
        return 411, 'length_required'
    try:
        length = int(environ.get('CONTENT_LENGTH') or 0)
    except ValueError:
        return 400, 'bad_request'
    if length > connections.PREREAD_BODY:
        return 413, 'request_entity_too_large'
    return None


_STATUS = {400: '400 Bad Request', 401: '401 Unauthorized', 403: '403 Forbidden',
           411: '411 Length Required', 413: '413 Request Entity Too Large',
           503: '503 Service Unavailable'}


def _refuse(environ, start_response, status: int, code: str):
    """A refusal before the app runs, in the error shape of the API asked for
    (/api/v1 or 2.x). Never WWW-Authenticate: the Android wrapper would open
    a Basic-auth dialog."""
    path = environ.get('PATH_INFO') or ''
    if path == '/api/v1' or path.startswith('/api/v1/'):
        body = '{"error": {"code": "%s", "message": "%s"}}' % (code, code.replace('_', ' '))
    else:
        body = '{"success": false, "error": "%s"}' % code
    body = body.encode()
    headers = [('Content-Type', 'application/json'), ('Content-Length', str(len(body))),
               ('Cache-Control', 'no-store')]
    if status == 503:
        headers.append(('Retry-After', '2'))
    start_response(_STATUS[status], headers)
    return [body]
