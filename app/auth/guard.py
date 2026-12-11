"""The Flask and Socket.IO adapter of the auth layer (R13).

One ``before_request`` on the app covers every blueprint (pages, /api, i18n,
/api/v1). Socket.IO requests never reach it (the Socket.IO middleware wraps
the WSGI app outside Flask), so its connect handlers call ``socket_connect``.

Credentials, in order:

1. ``X-MC-Token`` header: a device token (native clients). An invalid one is a
   401, never a fall-back to the cookie.
2. The session cookie ``mc_session_<instance id>``: the owner in a browser.
   Unsafe methods must carry ``X-CSRF-Token``.
3. ``MC_AUTH=off``: everyone is the owner (2.x behaviour).
4. ``MC_DEMO``: anonymous visitors are viewers who may send.

A 401 never carries ``WWW-Authenticate``: the Android wrapper would open a
Basic-auth dialog on it.
"""

import ipaddress
import logging
import threading
from dataclasses import dataclass
from typing import Callable, Dict, Optional, Set, Tuple
from urllib.parse import quote, urlsplit

from flask import g, jsonify, redirect, render_template, request
from werkzeug.exceptions import RequestEntityTooLarge

from app.auth import roles
from app.auth.service import (ANONYMOUS_VIEWER, APP_SESSION_SECONDS, AUTH_OFF,
                              KNOWN_BROWSER_SECONDS, AuthService,
                              Principal)

logger = logging.getLogger(__name__)

TOKEN_HEADER = 'X-MC-Token'
CSRF_HEADER = 'X-CSRF-Token'
SESSION_MAX_AGE = 30 * 86400
APP_SESSION_MAX_AGE = APP_SESSION_SECONDS
REVALIDATE_SECONDS = 60
PUBLIC_BODY_MAX = 16 * 1024         # body of a POST that needs no credential


def client_ip() -> Optional[str]:
    return request.remote_addr


def parse_proxies(raw: str) -> list:
    """MC_DEMO_PROXIES as networks; ValueError names a bad entry."""
    nets = []
    for part in (raw or '').split(','):
        part = part.strip()
        if part:
            try:
                nets.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                raise ValueError(f'MC_DEMO_PROXIES: not an address or network: {part[:60]}')                     from None
    return nets


def forwarded_client(peer: Optional[str], headers, proxies: list,
                     header: str) -> Optional[str]:
    """The client address a configured proxy put in ``header``, else ``peer``.

    Only a request from one of ``proxies`` is believed; of a list
    (X-Forwarded-For) only the last entry, the one the proxy itself added or
    passed on. Anything that is not an address falls back to ``peer``."""
    if not header or not proxies or not peer:
        return peer
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if getattr(addr, 'ipv4_mapped', None):
        addr = addr.ipv4_mapped
    if not any(addr.version == n.version and addr in n for n in proxies):
        return peer
    raw = headers.get(header)
    if not raw:
        return peer
    last = raw.split(',')[-1].strip()
    if last.startswith('[') and ']' in last:            # [v6]:port
        last = last[1:last.index(']')]
    elif last.count(':') == 1:                           # v4:port
        last = last.split(':')[0]
    try:
        return str(ipaddress.ip_address(last))
    except ValueError:
        return peer


_PROXIES_CACHE: dict = {}


def demo_join_ip() -> Optional[str]:
    """The address the demo-join limit counts (MC_DEMO_PROXIES and
    MC_DEMO_CLIENT_IP_HEADER, app/config.py). With MC_TRUST_PROXY ProxyFix has
    already put the client in remote_addr."""
    from app.config import config
    if config.MC_TRUST_PROXY:
        return request.remote_addr
    raw = config.MC_DEMO_PROXIES
    if raw not in _PROXIES_CACHE:
        try:
            _PROXIES_CACHE[raw] = parse_proxies(raw)
        except ValueError as e:
            logger.warning("%s: ignored", e)
            _PROXIES_CACHE[raw] = []
    return forwarded_client(request.remote_addr, request.headers, _PROXIES_CACHE[raw],
                            config.MC_DEMO_CLIENT_IP_HEADER)


def safe_next(target) -> str:
    """A same-site relative path to return to after login, else '/'.

    Browsers drop tabs and newlines and read a backslash as a slash, so
    ``/\t/evil`` or ``/\\evil`` would become ``//evil``: any control
    character, space or backslash is refused outright."""
    if not isinstance(target, str) or not target.startswith('/') or len(target) > 2000:
        return '/'
    if any(ord(c) <= 0x20 or c == '\\' or ord(c) == 0x7f for c in target):
        return '/'
    if target.startswith('//'):
        return '/'
    parts = urlsplit(target)
    if parts.scheme or parts.netloc:
        return '/'
    return target


def _norm_netloc(netloc: str) -> str:
    netloc = (netloc or '').strip().lower()
    for default in (':443', ':80'):
        if netloc.endswith(default):
            return netloc[:-len(default)]
    return netloc


def origin_is_ours(origin: str, req=None) -> bool:
    """An Origin header value names this server. Compared by host, not
    scheme: behind a TLS proxy that sends no X-Forwarded-Proto the page is
    https and we see http."""
    req = req if req is not None else request
    try:
        origin_host = _norm_netloc(urlsplit(origin).netloc)
    except ValueError:
        return False
    if not origin_host:
        return False
    # request.host only: ProxyFix rewrites it from X-Forwarded-Host when
    # MC_TRUST_PROXY is on; the raw header is the client's to forge.
    hosts = {_norm_netloc(req.host)}
    from app.config import config
    if config.MC_PUBLIC_URL:
        hosts.add(_norm_netloc(urlsplit(config.MC_PUBLIC_URL).netloc))
    return origin_host in hosts


def cross_site_request(req=None) -> Optional[str]:
    """Why this request did not come from our own pages or from the user
    agent itself (an app's web view loading a URL), or None when it may have.

    ``Sec-Fetch-Site`` decides when present: only ``none`` (typed or loaded by
    the embedding app) and ``same-origin`` pass. Browsers send it to HTTPS and
    localhost only, so without it ``Origin`` decides: a foreign one is refused,
    a missing or opaque (``null``) one passes. That leaves a sandboxed frame on
    a plain-HTTP instance, which has no integrity against a network attacker
    anyway."""
    req = req if req is not None else request
    site = (req.headers.get('Sec-Fetch-Site') or '').strip().lower()
    if site:
        return None if site in ('none', 'same-origin') else f'sec-fetch-site={site[:20]}'
    origin = (req.headers.get('Origin') or '').strip()
    if not origin or origin == 'null':
        return None
    return None if origin_is_ours(origin, req) else 'foreign origin'


def request_is_https() -> bool:
    """HTTPS as the browser sees it. The forwarded header only ever adds the
    Secure flag, so trusting it without MC_TRUST_PROXY cannot weaken anything."""
    return request.is_secure or request.headers.get('X-Forwarded-Proto', '').lower() == 'https'


def is_api_path(path: str) -> bool:
    return path.startswith('/api/')


@dataclass
class LiveSocket:
    """A long-lived connection the guard can end when its credential goes:
    a Socket.IO client (``close`` None: disconnected through Socket.IO) or a
    plain /api/v1/ws client (``close`` asks its handler thread to close)."""
    namespace: str
    principal: Principal
    session_id: Optional[str]
    close: Optional[Callable[[], None]] = None


class AuthGuard:
    def __init__(self, service: AuthService, mode: str = 'on', demo: bool = False):
        self.service = service
        # Demo mode with auth off would hand the radio to the internet: refuse.
        if mode == 'off' and demo:
            logger.error("MC_AUTH=off is ignored in demo mode (MC_DEMO): auth stays on")
            mode = 'on'
        self.mode = mode
        self.demo = demo
        self.cookie_name = 'mc_session_' + service.keys.instance_id[:8]
        self.known_cookie_name = 'mc_known_' + service.keys.instance_id[:8]
        self._socketio = None
        self._sockets: Dict[str, LiveSocket] = {}     # sid or ws key -> LiveSocket
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._sweeper = None
        self.sweep_hooks = []               # called after each sweep (app/web/gate.py)
        service.add_revoke_listener(self._on_revoked)

    @property
    def enabled(self) -> bool:
        return self.mode != 'off'

    # ------------------------------------------------------------ install

    def install(self, app, socketio=None) -> None:
        self._socketio = socketio
        app.extensions['mc_auth'] = self
        app.before_request(self._before_request)
        app.after_request(self._after_request)
        # Live pushes reach admitted sockets only (app/web/socket_manager.py).
        manager = getattr(getattr(socketio, 'server', None), 'manager', None)
        if manager is not None:
            manager.admitted = self.socket_admitted

    def viewer_can_send(self) -> bool:
        return True if self.demo else self.service.viewer_can_send()

    # ------------------------------------------------------------ principal

    def _resolve(self, cookies, token, ip) -> Tuple[Optional[Principal], Optional[str], bool]:
        """(principal, session id, bad_token)."""
        if not self.enabled:
            return AUTH_OFF, None, False
        if token:
            p = self.service.resolve_token(token, ip)
            return p, None, p is None
        session_id = cookies.get(self.cookie_name)
        if session_id:
            p = self.service.resolve_session(session_id)
            if p is not None:
                return p, session_id, False
        if self.demo:
            return ANONYMOUS_VIEWER, None, False
        return None, None, False

    def resolve_request(self, req) -> Optional[Principal]:
        """Whose request this is, before Flask sees it (app/web/gate.py)."""
        return self._resolve(req.cookies, req.headers.get(TOKEN_HEADER), req.remote_addr)[0]

    def current(self) -> Optional[Principal]:
        return getattr(g, 'mc_principal', None)

    # ------------------------------------------------------------ HTTP

    def _refuse(self, code: str, status: int, retry_after: float = 0):
        if request.path == '/api/v1' or request.path.startswith('/api/v1/'):
            # The v1 error shape (R16); 2.x /api keeps its own below.
            from app.api.v1.errors import refusal
            return refusal(code, status, retry_after,
                           required_role='owner' if code == 'forbidden' else None)
        if is_api_path(request.path):
            body = {'success': False, 'error': code}
            if code == 'forbidden':
                body['required_role'] = 'owner'
            resp = jsonify(body)
            resp.status_code = status
            if retry_after:
                resp.headers['Retry-After'] = str(int(retry_after) + 1)
            return resp
        if code == 'setup_required':
            return redirect('/setup')
        if code in ('auth_required', 'invalid_token'):
            nxt = safe_next(request.full_path.rstrip('?'))
            return redirect('/login' + ('' if nxt == '/' else '?next=' + quote(nxt, safe='/')))
        return render_template('auth_forbidden.html'), status

    def _before_request(self):
        principal, session_id, bad_token = self._resolve(
            request.cookies, request.headers.get(TOKEN_HEADER), client_ip())
        g.mc_principal = principal
        g.mc_session_id = session_id
        if not self.enabled:
            return None
        rule = request.url_rule.rule if request.url_rule is not None else None
        key = roles.rule_key(request.method, rule)
        if roles.is_public(key):
            # A password or a code: anyone may send it, nobody needs more.
            request.max_content_length = PUBLIC_BODY_MAX
            self._refuse_large_body()
            return None
        if bad_token:
            return self._refuse('invalid_token', 401)
        if principal is None and not self.service.has_password():
            return self._refuse('setup_required', 401)
        refusal = roles.decide(principal.role if principal else None, key, self.viewer_can_send())
        if refusal:
            return self._refuse(refusal, 401 if refusal == 'auth_required' else 403)
        self._refuse_large_body()
        g.mc_rule_key = key
        needs_csrf = request.method not in roles.SAFE_METHODS or key in roles.TRANSMITTING_GETS
        if (principal.kind == 'session' and needs_csrf
                and not self.service.check_csrf(session_id, request.headers.get(CSRF_HEADER))):
            return self._refuse('csrf_failed', 403)
        return None

    @staticmethod
    def _refuse_large_body() -> None:
        """413 before a route reads (and some catch) anything."""
        limit = request.max_content_length
        if limit is not None and (request.content_length or 0) > limit:
            raise RequestEntityTooLarge()

    def _after_request(self, response):
        session_id = getattr(g, 'mc_session_id', None)
        refresh = getattr(g, 'mc_rule_key', None) is not None     # not on public/static answers
        if session_id and refresh and getattr(g, 'mc_set_cookie', None) is None:
            # Sliding expiry in the browser too (the server side slides hourly).
            current = getattr(g, 'mc_principal', None)
            app_session = current is not None and getattr(current, 'via_device', None) is not None
            self.set_session_cookie(response, session_id, app_session=app_session)
        new = getattr(g, 'mc_set_cookie', None)
        if new == '':
            response.delete_cookie(self.cookie_name, path='/')
        elif new:
            self.set_session_cookie(response, new,
                                    app_session=bool(getattr(g, 'mc_set_cookie_app', False)))
        known = getattr(g, 'mc_known_browser', None)
        if known:
            # Only the login page needs it, and only same-site.
            response.set_cookie(self.known_cookie_name, known, max_age=KNOWN_BROWSER_SECONDS,
                                path='/login', httponly=True, samesite='Strict',
                                secure=request_is_https())
        if request.path in ('/login', '/setup'):
            response.headers['Cache-Control'] = 'no-store'
        elif refresh and 'Cache-Control' not in response.headers:
            # Somebody's own data (and cookie): never in a shared cache.
            response.headers['Cache-Control'] = 'private, no-cache'
        return response

    def set_session_cookie(self, response, session_id: str, app_session: bool = False) -> None:
        # An app sign-on session lives 12 h on the server: its cookie no longer
        # (security review F5), so the browser forgets it with the server.
        max_age = APP_SESSION_MAX_AGE if app_session else SESSION_MAX_AGE
        response.set_cookie(self.cookie_name, session_id, max_age=max_age, path='/',
                            httponly=True, samesite='Lax', secure=request_is_https())

    def csrf_for_request(self) -> str:
        session_id = getattr(g, 'mc_set_cookie', None) or getattr(g, 'mc_session_id', None)
        return self.service.csrf_token(session_id) if session_id else ''

    # ------------------------------------------------------------ Socket.IO

    @staticmethod
    def origin_allowed(req=None) -> bool:
        """A browser's Socket.IO connect must come from a page of this server
        (audit 10.7 item 6). Compared by host, not scheme: behind a TLS proxy
        that sends no X-Forwarded-Proto the page is https and we see http.
        Native clients send no Origin."""
        req = req if req is not None else request
        origin = req.headers.get('Origin')
        if not origin:
            return True
        return origin_is_ours(origin, req)

    def socket_connect(self, namespace: str, auth, sid: str) -> Tuple[bool, str]:
        """Called from a connect handler. (accepted, reason)."""
        if not self.origin_allowed():
            return False, 'bad_origin'
        if not self.enabled:
            with self._lock:
                self._sockets[sid] = LiveSocket(namespace, AUTH_OFF, None)
            return True, ''
        auth = auth if isinstance(auth, dict) else {}
        token = auth.get('token') or request.headers.get(TOKEN_HEADER)
        principal, session_id, bad_token = self._resolve(request.cookies, token, None)
        if bad_token or principal is None:
            return False, 'auth_required'
        if principal.kind == 'session' and not self.service.check_csrf(session_id, auth.get('csrf')):
            # A page on another port of the same host shares our cookies; the
            # CSRF value (readable only by our own pages) proves the origin.
            return False, 'csrf_failed'
        if namespace in ('/console', '/logs') and not principal.is_owner:
            return False, 'forbidden'
        with self._lock:
            self._sockets[sid] = LiveSocket(namespace, principal, session_id)
        # Look it up again now that a revocation would find the socket: one that
        # landed in between found nothing to drop (as for /api/v1/ws).
        again = self._resolve(request.cookies, token, None)[0]
        if again != principal:
            self.socket_disconnect(sid)
            return False, 'auth_required'
        return True, ''

    def socket_admitted(self, sid: str) -> bool:
        """May this Socket.IO client receive anything: admitted by its connect
        handler and not dropped (revoked, expired) since."""
        with self._lock:
            return sid in self._sockets

    def socket_disconnect(self, sid: str) -> None:
        with self._lock:
            self._sockets.pop(sid, None)

    def socket_principal(self, sid: str) -> Optional[Principal]:
        if not self.enabled:
            return AUTH_OFF
        with self._lock:
            entry = self._sockets.get(sid)
        return entry.principal if entry else None

    # ------------------------------------------------------------ /api/v1/ws

    def authenticate_ws(self, cookies, token, csrf, ip: Optional[str] = None
                        ) -> Tuple[Optional[Principal], Optional[str], str]:
        """(principal, session id, refusal reason or '') for the first message
        of a /api/v1/ws client, as socket_connect decides for Socket.IO: the
        origin must be ours; a token that does not resolve never falls back to
        the cookie; a browser session must present its CSRF value (another
        port of this host shares our cookies); a demo visitor is the anonymous
        viewer. Call inside the handshake's request context."""
        if not self.origin_allowed():
            return None, None, 'bad_origin'
        if not self.enabled:
            return AUTH_OFF, None, ''
        if token is not None and not isinstance(token, str):
            return None, None, 'invalid_token'
        principal, session_id, bad_token = self._resolve(cookies, token or None, ip)
        if bad_token:
            return None, None, 'invalid_token'
        if principal is None:
            return None, None, ('auth_required' if self.service.has_password()
                                else 'setup_required')
        if principal.kind == 'session' and not self.service.check_csrf(
                session_id, csrf if isinstance(csrf, str) else None):
            return None, None, 'csrf_failed'
        return principal, session_id, ''

    def register_ws(self, key: str, principal: Principal, session_id: Optional[str],
                    close: Callable[[], None]) -> None:
        """Track an authenticated /api/v1/ws client; ``close()`` is called (from
        any thread) when its credential is revoked or vanishes."""
        with self._lock:
            self._sockets[key] = LiveSocket('/api/v1/ws', principal, session_id, close)

    def unregister_ws(self, key: str) -> None:
        with self._lock:
            self._sockets.pop(key, None)

    # ------------------------------------------------------------ revocation

    def _end(self, victims) -> None:
        for sid, entry in victims:
            try:
                if entry.close is not None:
                    entry.close()
                elif self._socketio is not None:
                    self._socketio.server.disconnect(sid, namespace=entry.namespace)
            except Exception:
                logger.debug("socket disconnect failed for %s", sid, exc_info=True)

    def _disconnect(self, matches) -> None:
        with self._lock:
            victims = [(sid, e) for sid, e in self._sockets.items() if matches(e.principal)]
            for sid, _ in victims:
                self._sockets.pop(sid, None)
        self._end(victims)

    def _on_revoked(self, kind: str, ident) -> None:
        if kind == 'session':
            self._disconnect(lambda p: p.kind == 'session' and p.session_hash == ident)
        elif kind == 'sessions_except':
            self._disconnect(lambda p: p.kind == 'session' and p.session_hash != ident)
        elif kind == 'device':
            # its token, and the browser sessions opened from it (revision 8)
            self._disconnect(lambda p: (p.kind == 'token' and p.device_id == ident)
                             or (p.kind == 'session' and p.via_device == ident))
        elif kind == 'devices_all':
            self._disconnect(lambda p: p.kind == 'token' or p.via_device is not None)

    def revalidate_sockets(self) -> int:
        """Drop sockets whose credential is gone (changed by another process,
        e.g. the reset-password CLI). Returns the number dropped."""
        self.service.invalidate_cache()
        with self._lock:
            entries = list(self._sockets.items())
        dead = set()
        for sid, entry in entries:
            p, session_id = entry.principal, entry.session_id
            if p.kind == 'session':
                now = self.service.resolve_session(session_id) if session_id else p
                if now is None or now.role != p.role:
                    dead.add(sid)
            elif p.kind == 'token' and p.device_id is not None:
                device = self.service.repo.get_device(p.device_id)
                if device is None or device['role'] != p.role:
                    dead.add(sid)
                else:
                    # An open socket is use: an app that only listens (notify
                    # mode) must not look idle (demo devices expire unused).
                    self.service.touch_live_device(device)
        if dead:
            self._disconnect_sids(dead)
        return len(dead)

    def _disconnect_sids(self, sids: Set[str]) -> None:
        with self._lock:
            victims = [(sid, self._sockets.pop(sid)) for sid in list(sids) if sid in self._sockets]
        self._end(victims)

    def start_sweeper(self) -> None:
        if not self.enabled or self._sweeper is not None:
            return

        def run():
            while not self._stop.wait(REVALIDATE_SECONDS):
                try:
                    self.revalidate_sockets()
                    for hook in self.sweep_hooks:
                        hook()
                except Exception:
                    logger.exception("auth socket sweep failed")

        self._sweeper = threading.Thread(target=run, name='auth-sweeper', daemon=True)
        self._sweeper.start()

    def stop(self) -> None:
        self._stop.set()


def current_principal() -> Optional[Principal]:
    return getattr(g, 'mc_principal', None)


def current_role() -> str:
    p = current_principal()
    return p.role if p else 'none'
