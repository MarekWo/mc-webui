"""Admission control in front of everything (Flask and Socket.IO).

Outermost WSGI layer but for ProxyFix, so it sees the client address the proxy
reports. Each request either carries a valid credential (session cookie or
``X-MC-Token``) or is anonymous:

- **Anonymous requests share a small part of the thread pool**
  (``connections.anonymous_limit()``), three quarters of it at most per client
  address: all clients of one proxy may share an address, so a small fixed cap
  per address would lock them out together. Past it: 503. Their bodies are
  bounded and must have a length, and a connection still open after
  ``ANONYMOUS_SECONDS`` is cut. ``/health`` is always answered.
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

from app.web import connections

logger = logging.getLogger(__name__)

SOCKETIO_PREFIX = '/socket.io'
WS_PATH = '/api/v1/ws'          # has its own pool until its auth frame
ALWAYS_ANSWERED = frozenset({'/health', '/health/strict'})

ANONYMOUS_SECONDS = 60.0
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
    """One request being served: what it holds and how to end it."""

    def __init__(self, environ, deadline: Optional[float] = None, still_valid=None):
        self.sock = raw_socket(environ)
        self.deadline = deadline
        self.still_valid = still_valid      # a Socket.IO connection's credential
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
        return next(self._iter)

    def close(self):
        try:
            if hasattr(self._body, 'close'):
                self._body.close()
        finally:
            self._done()


class Gate:
    def __init__(self, wsgi_app, guard, engineio_server=None):
        self.wsgi_app = wsgi_app
        self.guard = guard
        self.eio = engineio_server
        self.anonymous = connections.CountLimiter(connections.anonymous_limit())
        self._live: Dict[int, _Live] = {}
        self._lock = threading.Lock()
        self._reaping = False

    # ------------------------------------------------------------ requests

    def __call__(self, environ, start_response):
        path = environ.get('PATH_INFO') or '/'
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
        if not _anonymous(principal) or path in ALWAYS_ANSWERED:
            return self.wsgi_app(environ, start_response)
        return self._short_anonymous(req, environ, start_response)

    def _short_anonymous(self, req, environ, start_response):
        refusal = _bad_body(environ)
        if refusal:
            return _refuse(start_response, *refusal)
        live = _Live(environ, deadline=time.monotonic() + ANONYMOUS_SECONDS)
        pool = self.anonymous
        if not (live.take(pool, ('address', req.remote_addr or '?'), _share(pool.limit))
                and live.take(pool, 'all')):
            return self._busy(start_response, live)
        return self._serve(environ, start_response, live)

    # ------------------------------------------------------------ Socket.IO

    def _socketio(self, req, environ, start_response, principal, resolve):
        if principal is None:
            return _refuse(start_response, 401, 'auth_required')
        if not self.guard.origin_allowed(req):
            logger.warning("Refused a Socket.IO request from Origin %s (Host %s): set MC_PUBLIC_URL "
                           "to the address browsers use if this is your own page",
                           (req.headers.get('Origin') or '')[:100], req.host)
            return _refuse(start_response, 403, 'bad_origin')
        anonymous = _anonymous(principal)
        query = parse_qs(environ.get('QUERY_STRING', ''))
        if (anonymous and 'sid' not in query and self.eio is not None
                and len(self.eio.sockets) >= MAX_ANONYMOUS_SESSIONS):
            return _refuse(start_response, 503, 'busy')       # a session costs a thread or two
        upgrade = (environ.get('HTTP_UPGRADE') or '').lower() == 'websocket'
        if not upgrade and not (req.method == 'GET' and 'sid' in query):
            # Opening a session or posting packets: short, like any request.
            if anonymous:
                return self._short_anonymous(req, environ, start_response)
            return self.wsgi_app(environ, start_response)
        live = _Live(environ, still_valid=resolve)
        if not self._take_long_lived(live, principal, req.remote_addr):
            return self._busy(start_response, live)
        return self._serve(environ, start_response, live)

    @staticmethod
    def _take_long_lived(live, principal, address) -> bool:
        if not principal.is_owner:
            cap, pool = connections.non_owner_limit(), connections.non_owners
            if not (live.take(pool, ('address', address or '?'), _share(cap))
                    and live.take(pool, 'all', cap)):
                return False
        return live.take(connections.limiter, ('gate', id(live)))

    # ------------------------------------------------------------ bookkeeping

    def _busy(self, start_response, live):
        self._release(live)
        return _refuse(start_response, 503, 'busy')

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
        threading.Thread(target=self._reap, name='gate-reaper', daemon=True).start()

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
        """Cut anonymous requests past their deadline."""
        now = time.monotonic()
        with self._lock:
            late = [lv for lv in self._live.values()
                    if lv.deadline is not None and now >= lv.deadline]
        for lv in late:
            cut(lv.sock)
        return len(late)

    def drop_revoked(self) -> int:
        """Cut Socket.IO connections whose credential is gone. Their namespaces
        are disconnected already; this gives the thread back too."""
        with self._lock:
            entries = [lv for lv in self._live.values() if lv.still_valid is not None]
        dead = [lv for lv in entries if lv.still_valid() is None]
        for lv in dead:
            cut(lv.sock)
        return len(dead)


def _anonymous(principal) -> bool:
    return principal is None or principal.kind == 'anonymous'


def _bad_body(environ):
    """An anonymous request declares a small body, or gets no thread for it."""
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


def _refuse(start_response, status: int, code: str):
    """A refusal before the app runs, in the 2.x error shape. Never
    WWW-Authenticate: the Android wrapper would open a Basic-auth dialog."""
    body = ('{"success": false, "error": "%s"}' % code).encode()
    headers = [('Content-Type', 'application/json'), ('Content-Length', str(len(body))),
               ('Cache-Control', 'no-store')]
    if status == 503:
        headers.append(('Retry-After', '2'))
    start_response(_STATUS[status], headers)
    return [body]
