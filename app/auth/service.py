"""AuthService: owner password, web sessions, device tokens, pairing (ADR-003).

No Flask here (app/auth/guard.py is the adapter). Everything stored is a hash;
the clear values (session id, device token, codes) exist only in the caller's
hands and in the setup-code file.

Decisions (Marek, 2026-11-29; notes stage3-r13-r16-decisions.md):

- Until a password exists, setting one needs the one-time setup code printed
  in the log and written to ``setup-code.txt``. ``MC_OWNER_PASSWORD`` sets it
  for headless installs and is re-applied at every start when it differs.
- Device tokens never expire; they are revoked by hand. Browser sessions last
  30 days, sliding. A password change ends the other browser sessions; app
  tokens stay valid (``revoke_all_devices`` is separate).
"""

import ipaddress
import logging
import threading
import time
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional

from app.auth import passwords, tokens
from app.auth.instance import (InstanceKeys, read_setup_code, remove_setup_code,
                               write_setup_code)
from app.auth.ratelimit import Backoff

logger = logging.getLogger(__name__)

ROLES = ('owner', 'viewer')

SESSION_SECONDS = 30 * 86400
KNOWN_BROWSER_SECONDS = 365 * 86400
SESSION_TOUCH_EVERY = 3600          # sliding expiry is written at most hourly
DEVICE_TOUCH_EVERY = 300
PAIRING_CODE_SECONDS = 300
PRINCIPAL_CACHE_SECONDS = 10
MAX_DEVICE_NAME = 64

SETTING_VIEWER_CAN_SEND = 'viewer_can_send'


class AuthError(Exception):
    """A refused auth action. ``code`` is the API error string."""

    def __init__(self, code: str, retry_after: float = 0.0):
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after


@dataclass(frozen=True)
class Principal:
    role: str                       # 'owner' | 'viewer'
    kind: str                       # 'session' | 'token' | 'anonymous' | 'auth_off'
    device_id: Optional[int] = None
    session_hash: Optional[str] = None
    name: Optional[str] = None

    @property
    def is_owner(self) -> bool:
        return self.role == 'owner'


AUTH_OFF = Principal(role='owner', kind='auth_off')
ANONYMOUS_VIEWER = Principal(role='viewer', kind='anonymous')


def principal_key(p: Optional[Principal]) -> str:
    """Who started something, as a short stable string (R16): ``device:<id>``
    for a token, ``session:<16 hex of the session hash>`` for a browser,
    ``auth_off`` or ``anonymous``. Never a credential."""
    if p is None:
        return 'anonymous'
    if p.kind == 'token' and p.device_id is not None:
        return f'device:{p.device_id}'
    if p.kind == 'session' and p.session_hash:
        return f'session:{p.session_hash[:16]}'
    if p.kind == 'auth_off':
        return 'auth_off'
    return 'anonymous'


def clean_name(name, default='Device') -> str:
    if not isinstance(name, str):
        return default
    name = ' '.join(name.split())[:MAX_DEVICE_NAME]
    return name or default


class AuthService:
    def __init__(self, repo, keys: InstanceKeys, setup_code_path, *,
                 env_password: str = '', clock: Callable[[], float] = time.time,
                 limiter_clock: Callable[[], float] = time.monotonic):
        self.repo = repo
        self.keys = keys
        self.setup_code_path = setup_code_path
        self.env_password = env_password or ''
        self._clock = clock
        self._login_limit = Backoff(free_failures=5, clock=limiter_clock)
        # Argon2 costs ~19 MiB and tens of ms: at most two verifies at a time,
        # the rest are told to retry, so a burst of unauthenticated requests
        # cannot exhaust memory. No global failure brake: behind a tunnel every
        # client shares one address and it would lock the owner out.
        self._verify_slots = threading.BoundedSemaphore(2)
        self._cache: Dict[str, tuple] = {}
        self._cache_lock = threading.Lock()
        self._generation = 0
        self._revoke_listeners: List[Callable[[str, object], None]] = []

    # ------------------------------------------------------------ helpers

    def now(self) -> int:
        return int(self._clock())

    @property
    def csrf_key(self) -> bytes:
        return self.keys.csrf_key

    def csrf_token(self, session_id: str) -> str:
        return tokens.csrf_token(self.keys.csrf_key, session_id)

    def check_csrf(self, session_id: str, presented) -> bool:
        return bool(session_id) and tokens.same(presented, self.csrf_token(session_id))

    def add_revoke_listener(self, fn: Callable[[str, object], None]) -> None:
        """fn(kind, ident), used to close live sockets:
        ('session', hash), ('sessions_except', kept hash or None),
        ('device', id), ('devices_all', None)."""
        self._revoke_listeners.append(fn)

    def _revoked(self, kind: str, ident=None) -> None:
        self.invalidate_cache()
        for fn in list(self._revoke_listeners):
            try:
                fn(kind, ident)
            except Exception:
                logger.exception("auth revoke listener failed")

    def invalidate_cache(self) -> None:
        with self._cache_lock:
            self._generation += 1
            self._cache.clear()

    def _cached(self, key):
        """(hit, value, generation): pass the generation to _store, so a
        lookup that read the DB before a revoke cannot re-cache the old row."""
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and hit[0] == self._generation and time.monotonic() - hit[1] < PRINCIPAL_CACHE_SECONDS:
                return True, hit[2], self._generation
            return False, None, self._generation

    def _store(self, key, value, generation):
        with self._cache_lock:
            if generation != self._generation:
                return
            if len(self._cache) > 1000:
                self._cache.clear()
            self._cache[key] = (generation, time.monotonic(), value)

    # -- known browsers: a login cookie with an attempt counter of its own ------
    #
    # Behind a proxy or tunnel all clients may share one address, and with it
    # one attempt counter: a stranger's wrong passwords then delay the owner's
    # login too. A browser that has logged in before is counted by its cookie
    # instead. The cookie logs nobody in, it only says which counter applies.

    def known_browser_id(self, cookie) -> str:
        if not cookie:
            return ''
        owner = self.repo.get_owner()
        if owner is None:
            return ''
        return tokens.known_browser_id(self.keys.known_browser_key, owner['password_hash'],
                                       cookie, self.now())

    def issue_known_browser(self, browser_id: str = '') -> str:
        """The cookie after a successful login (same id for a browser known already)."""
        owner = self.repo.get_owner()
        if owner is None:
            return ''
        return tokens.known_browser(self.keys.known_browser_key, owner['password_hash'],
                                    browser_id or tokens.new_session_id()[:22],
                                    self.now() + KNOWN_BROWSER_SECONDS)

    def _rate_check(self, scope: str, ip: Optional[str]) -> None:
        """Refuse when throttled; otherwise charge the attempt as a failure
        up front (parallel requests cannot all slip through before the first
        one is recorded). _rate_success clears it."""
        key = self._rate_key(scope, ip)
        wait = self._login_limit.retry_after(key)
        if wait > 0:
            raise AuthError('too_many_attempts', retry_after=wait)
        self._login_limit.failure(key)

    def _rate_failure(self, scope: str, ip: Optional[str]) -> None:
        """The failure was charged by _rate_check already."""

    def _rate_success(self, scope: str, ip: Optional[str]) -> None:
        self._login_limit.success(self._rate_key(scope, ip))

    @staticmethod
    def _rate_key(scope: str, ip: Optional[str]) -> str:
        """``ip`` is a client address, or ``browser=<id>`` of a known browser."""
        if ip and ip.startswith('browser='):
            return f'{scope}:{ip}'
        # One IPv6 host has a whole /64 to rotate through.
        if ip and ':' in ip:
            try:
                addr = ipaddress.ip_address(ip.split('%')[0])
                ip = str(addr.ipv4_mapped or ipaddress.ip_network((addr, 64), strict=False))
            except ValueError:
                pass
        return f'{scope}:{ip or "?"}'

    def _verify(self, stored_hash: str, password) -> bool:
        if not self._verify_slots.acquire(timeout=2.0):
            raise AuthError('too_many_attempts', retry_after=1)
        try:
            return passwords.verify(stored_hash, password)
        finally:
            self._verify_slots.release()

    # ------------------------------------------------------------ owner password

    def has_password(self) -> bool:
        return self.repo.get_owner() is not None

    @property
    def password_managed_by_env(self) -> bool:
        return bool(self.env_password)

    def bootstrap(self) -> None:
        """At startup: apply MC_OWNER_PASSWORD, make sure a setup code exists
        while no password does, drop expired rows."""
        if self.env_password:
            problem = passwords.validate(self.env_password)
            if problem:
                logger.error("MC_OWNER_PASSWORD is not usable (%s); ignoring it", problem)
            else:
                owner = self.repo.get_owner()
                if owner is None or not passwords.verify(owner['password_hash'], self.env_password):
                    self.repo.set_owner(passwords.hash_password(self.env_password), 'env', self.now())
                    logger.info("Owner password set from MC_OWNER_PASSWORD; browser sessions ended")
        if self.has_password():
            remove_setup_code(self.setup_code_path)
        else:
            code = self.ensure_setup_code()
            logger.warning("=" * 64)
            logger.warning("No owner password is set. Open the web UI and enter this setup code:")
            logger.warning("    SETUP CODE: %s", code)
            logger.warning("(also in %s; or set MC_OWNER_PASSWORD)", self.setup_code_path)
            logger.warning("=" * 64)
        try:
            self.repo.purge_expired(self.now())
        except Exception:
            logger.exception("Could not purge expired auth rows")

    def ensure_setup_code(self) -> str:
        code = read_setup_code(self.setup_code_path)
        if tokens.normalize_code(code) and len(tokens.normalize_code(code)) >= 16:
            return code
        code = tokens.new_code(groups=4, group_len=4)        # 80 bits
        write_setup_code(self.setup_code_path, code)
        return code

    def complete_setup(self, code, password, ip: Optional[str] = None,
                       user_agent: Optional[str] = None) -> str:
        """First password, with the setup code. Returns a new session id."""
        self._rate_check('setup', ip)
        if self.has_password():
            raise AuthError('already_set')
        expected = tokens.normalize_code(read_setup_code(self.setup_code_path))
        if not expected or not tokens.same(tokens.normalize_code(code), expected):
            self._rate_failure('setup', ip)
            raise AuthError('invalid_setup_code')
        problem = passwords.validate(password)
        if problem:
            raise AuthError(problem)
        if not self.repo.create_owner(passwords.hash_password(password), 'setup', self.now()):
            raise AuthError('already_set')
        self._rate_success('setup', ip)
        remove_setup_code(self.setup_code_path)
        logger.info("Owner password set through the setup page")
        return self.create_session(ip, user_agent)

    def verify_password(self, password, ip: Optional[str] = None, scope: str = 'login') -> bool:
        """Rate-limited check of the owner password (raises AuthError when
        throttled or when no password exists)."""
        self._rate_check(scope, ip)
        owner = self.repo.get_owner()
        if owner is None:
            raise AuthError('setup_required')
        try:
            right = self._verify(owner['password_hash'], password)
        except AuthError:               # no slot: the password was not looked at
            self._login_limit.refund(self._rate_key(scope, ip))
            raise
        if not right:
            self._rate_failure(scope, ip)
            return False
        self._rate_success(scope, ip)
        return True

    def login(self, password, ip: Optional[str] = None, user_agent: Optional[str] = None,
              browser_id: str = '') -> str:
        """``browser_id``: from known_browser_id(), never from the client as is."""
        who = f'browser={browser_id}' if browser_id else ip
        if not self.verify_password(password, who, 'login'):
            raise AuthError('invalid_password')
        return self.create_session(ip, user_agent)

    def change_password(self, current, new, session_id: Optional[str] = None,
                        ip: Optional[str] = None) -> int:
        """From the UI: needs the current password. Ends every other browser
        session, keeps the caller's. Returns the number ended."""
        if self.password_managed_by_env:
            raise AuthError('password_managed_by_env')
        if not self.verify_password(current, ip, 'password'):
            raise AuthError('invalid_password')
        problem = passwords.validate(new)
        if problem:
            raise AuthError(problem)
        keep = tokens.sha256_hex(session_id) if session_id else None
        ended = self.repo.set_owner(passwords.hash_password(new), 'ui', self.now(),
                                    keep_session_hash=keep)
        self._revoked('sessions_except', keep)
        logger.info("Owner password changed; %d other browser session(s) ended", ended)
        return ended

    def reset_password(self, new, source: str = 'cli') -> int:
        """Admin reset (CLI): no current password, every browser session ends."""
        problem = passwords.validate(new)
        if problem:
            raise AuthError(problem)
        ended = self.repo.set_owner(passwords.hash_password(new), source, self.now())
        remove_setup_code(self.setup_code_path)
        self._revoked('sessions_except', None)
        return ended

    # ------------------------------------------------------------ web sessions

    def create_session(self, ip: Optional[str] = None, user_agent: Optional[str] = None) -> str:
        session_id = tokens.new_session_id()
        now = self.now()
        self.repo.create_session(tokens.sha256_hex(session_id), now, now + SESSION_SECONDS,
                                 ip, (user_agent or '')[:200] or None)
        return session_id

    def resolve_session(self, session_id) -> Optional[Principal]:
        """The owner principal for a live session id, or None. Slides the
        expiry (written at most hourly)."""
        if not isinstance(session_id, str) or not session_id or len(session_id) > 128:
            return None
        id_hash = tokens.sha256_hex(session_id)
        hit, principal, gen = self._cached('s:' + id_hash)
        if hit:
            return principal
        row = self.repo.get_session(id_hash)
        now = self.now()
        principal = None
        if row and row['expires_at'] > now:
            principal = Principal(role='owner', kind='session', session_hash=id_hash)
            if now - row['last_seen_at'] >= SESSION_TOUCH_EVERY:
                self.repo.touch_session(id_hash, now, now + SESSION_SECONDS)
        self._store('s:' + id_hash, principal, gen)
        return principal

    def logout(self, session_id) -> None:
        if not session_id:
            return
        id_hash = tokens.sha256_hex(session_id)
        if self.repo.delete_session(id_hash):       # a made-up id ends (and flushes) nothing
            self._revoked('session', id_hash)

    def logout_other_sessions(self, session_id) -> int:
        keep = tokens.sha256_hex(session_id) if session_id else None
        n = self.repo.delete_sessions(except_hash=keep)
        self._revoked('sessions_except', keep)
        return n

    def logout_all_sessions(self) -> int:
        n = self.repo.delete_sessions()
        self._revoked('sessions_except', None)
        return n

    # ------------------------------------------------------------ device tokens

    def still_owner(self, principal: Optional[Principal]) -> bool:
        """Whether what a request was authenticated with still makes an owner
        (asked again by operations that outlive their request)."""
        if principal is None or principal.role != 'owner':
            return False
        if principal.kind == 'token':
            row = self.repo.get_device(principal.device_id)
            return bool(row) and row['role'] == 'owner'
        if principal.kind == 'session':
            row = self.repo.get_session(principal.session_hash)
            return bool(row) and row['expires_at'] > self.now()
        return principal.kind == 'auth_off'

    def resolve_token(self, token, ip: Optional[str] = None) -> Optional[Principal]:
        if not isinstance(token, str) or not token or len(token) > 128:
            return None
        token_hash = tokens.sha256_hex(token)
        hit, principal, gen = self._cached('t:' + token_hash)
        if hit:
            return principal
        row = self.repo.device_by_token(token_hash)
        principal = None
        if row:
            principal = Principal(role=row['role'], kind='token', device_id=row['id'],
                                  name=row['name'])
            now = self.now()
            if not row['last_seen_at'] or now - row['last_seen_at'] >= DEVICE_TOUCH_EVERY:
                self.repo.touch_device(row['id'], now, ip)
        self._store('t:' + token_hash, principal, gen)
        return principal

    def create_pairing_code(self, role: str = 'owner', device_name: Optional[str] = None,
                            ttl: int = PAIRING_CODE_SECONDS) -> Dict:
        if role not in ROLES:
            raise AuthError('invalid_role')
        code = tokens.new_code()
        now = self.now()
        name = clean_name(device_name, default='') or None
        self.repo.replace_pairing_code(tokens.code_hash(code), role, name, now, now + ttl)
        return {'code': code, 'role': role, 'device_name': name, 'expires_at': now + ttl}

    def pairing_status(self) -> Optional[Dict]:
        """The latest code's state (never the code itself)."""
        row = self.repo.latest_pairing_code()
        if not row:
            return None
        now = self.now()
        if row['used_at']:
            state = 'used'
        elif row['expires_at'] <= now:
            state = 'expired'
        else:
            state = 'pending'
        return {'state': state, 'role': row['role'], 'device_name': row['device_name'],
                'expires_at': row['expires_at'], 'device_id': row['device_id']}

    def cancel_pairing(self) -> int:
        return self.repo.cancel_pairing_codes()

    def pair_with_code(self, code, device_name=None, ip: Optional[str] = None,
                       user_agent: Optional[str] = None) -> Dict:
        self._rate_check('pair', ip)
        normalized = tokens.normalize_code(code)
        token = tokens.new_device_token()
        result = None
        if normalized:
            result = self.repo.consume_pairing_code(
                tokens.code_hash(normalized), self.now(),
                clean_name(device_name, default='') or None, tokens.sha256_hex(token),
                ip, (user_agent or '')[:200] or None)
        if result is None:
            self._rate_failure('pair', ip)
            raise AuthError('invalid_pairing_code')
        self._rate_success('pair', ip)
        logger.info("Device paired with a code: id=%s role=%s", result['device_id'], result['role'])
        return {'token': token, **result}

    def pair_with_password(self, password, device_name=None, role: str = 'owner',
                           ip: Optional[str] = None, user_agent: Optional[str] = None) -> Dict:
        if role not in ROLES:
            raise AuthError('invalid_role')
        if not self.verify_password(password, ip, 'pair'):
            raise AuthError('invalid_password')
        token = tokens.new_device_token()
        name = clean_name(device_name)
        device_id = self.repo.create_device(name, role, tokens.sha256_hex(token), 'password',
                                            self.now(), ip, (user_agent or '')[:200] or None)
        logger.info("Device paired with the password: id=%s role=%s", device_id, role)
        return {'token': token, 'device_id': device_id, 'role': role, 'name': name}

    def list_devices(self) -> List[Dict]:
        return [self._device_dict(row) for row in self.repo.list_devices()]

    @staticmethod
    def _device_dict(row) -> Dict:
        d = {k: row[k] for k in ('id', 'name', 'role', 'paired_via', 'created_at',
                                 'last_seen_at', 'last_seen_ip', 'user_agent')}
        d['notify_enabled'] = bool(row.get('notify_enabled', 1))
        d['notify_sound'] = bool(row.get('notify_sound', 1))
        return d

    # -- per-device notification settings (R17, server DB m0003) ------------

    def device_notify(self, device_id: Optional[int]) -> Optional[Dict]:
        """{'enabled', 'sound'} of a paired device, None for no such device."""
        if device_id is None:
            return None
        row = self.repo.get_device(device_id)
        if row is None:
            return None
        return {'enabled': bool(row.get('notify_enabled', 1)),
                'sound': bool(row.get('notify_sound', 1))}

    def set_device_notify(self, device_id: int, enabled: Optional[bool] = None,
                          sound: Optional[bool] = None) -> Optional[Dict]:
        """Change them; returns the new settings, None for no such device."""
        if enabled is not None or sound is not None:
            if not self.repo.set_device_notify(device_id, enabled, sound):
                return None
        return self.device_notify(device_id)

    def update_device(self, device_id: int, name=None, role=None) -> bool:
        if role is not None and role not in ROLES:
            raise AuthError('invalid_role')
        if name is not None:
            name = clean_name(name)
        ok = self.repo.update_device(device_id, name, role)
        if ok and role is not None:
            self._revoked('device', device_id)     # live sockets reconnect with the new role
        else:
            self.invalidate_cache()
        return ok

    def revoke_device(self, device_id: int) -> bool:
        ok = self.repo.delete_device(device_id)
        if ok:
            logger.info("Device token revoked: id=%s", device_id)
            self._revoked('device', device_id)
        return ok

    def revoke_all_devices(self) -> int:
        n = self.repo.delete_all_devices()
        logger.info("All device tokens revoked (%d)", n)
        self._revoked('devices_all')
        return n

    # ------------------------------------------------------------ settings

    def viewer_can_send(self) -> bool:
        return self.repo.get_setting(SETTING_VIEWER_CAN_SEND, '0') == '1'

    def set_viewer_can_send(self, value: bool) -> None:
        self.repo.set_setting(SETTING_VIEWER_CAN_SEND, '1' if value else '0')
