"""Remote repeater administration (stage 3, R8).

Moved from app/device_manager.py (login, logout, CLI commands, binary
requests) and app/routes/api.py (settings batches, region tree read and the
safe region move). The routes keep HTTP status mapping, input validation and
the "logged in / admin" gates.

The companion firmware tracks a single pending remote request (each new send
clears the previous one), so every remote call holds ``lock``. A CLI reply
carries no correlation id: it is matched by sender prefix to the one waiter
in ``cli()``; ``offer_cli_reply()`` runs on the radio loop thread and takes
no lock.
"""
import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Dict, Optional

from app.radio import repeater as radio_repeater
from app.radio.commands import RadioError, RadioRejected, RadioTimeout
from app.services.base import RadioService

logger = logging.getLogger(__name__)

BUSY_ERROR = 'Another repeater operation is in progress'


class RepeaterBusy(RadioError):
    def __init__(self, message: str = BUSY_ERROR):
        super().__init__(message)


class ContactNotFound(LookupError):
    pass


class RepeaterService(RadioService):
    LOCK_WAIT = 180.0

    def __init__(self, radio, find_contact: Callable):
        super().__init__(radio, logger)
        self._find_contact = find_contact   # name_or_key -> (contact, error)
        self.lock = threading.Lock()
        self.sessions: Dict[str, dict] = {}  # {public_key: {is_admin, permissions, logged_in_at}}
        # Single-slot waiter for a CLI text reply (guarded by ``lock``):
        # {'prefix': 12-hex, 'event': threading.Event, 'reply': str|None}
        self.cli_waiter: Optional[dict] = None

    # -- plumbing --------------------------------------------------------

    def _contact(self, name_or_key: str) -> dict:
        self._require_connected()
        contact, error = self._find_contact(name_or_key)
        if error:
            raise ContactNotFound(error)
        return contact

    @contextmanager
    def _locked(self):
        if not self.lock.acquire(timeout=self.LOCK_WAIT):
            raise RepeaterBusy()
        try:
            yield
        finally:
            self.lock.release()

    def session(self, public_key: str) -> Optional[dict]:
        return self.sessions.get((public_key or '').lower())

    def offer_cli_reply(self, prefix: str, text: str) -> bool:
        """A txt_type=1 DM arrived: hand it to the waiting cli() call if it is the one."""
        waiter = self.cli_waiter
        prefix = (prefix or '').lower()
        if waiter and prefix and waiter['prefix'] == prefix:
            waiter['reply'] = text
            waiter['event'].set()
            logger.debug(f"CLI reply consumed from {prefix}")
            return True
        return False

    # -- remote calls ----------------------------------------------------

    def login(self, name_or_key: str, password: str) -> dict:
        """Log in; returns {is_admin, permissions, name} and records the session.

        A wrong password is indistinguishable from an unreachable repeater:
        the firmware never replies, so both raise RadioTimeout.
        """
        contact = self._contact(name_or_key)
        with self._locked():
            try:
                result = self._radio.execute(radio_repeater.login(self.mc, contact, password),
                                             timeout=75)
            except Exception as e:
                logger.error(f"Repeater login failed: {e}")
                raise
            if not result.get('success'):
                if result.get('timeout'):
                    raise RadioTimeout(result['error'])
                raise RadioRejected(result['error'])
            pubkey = (contact.get('public_key') or '').lower()
            self.sessions[pubkey] = {
                'is_admin': result.get('is_admin', False),
                'permissions': result.get('permissions'),
                'logged_in_at': time.time(),
            }
        return {k: result[k] for k in ('is_admin', 'permissions', 'name')}

    def logout(self, name_or_key: str) -> str:
        """Log out; returns the repeater's display name."""
        contact = self._contact(name_or_key)
        with self._locked():
            self._run('Repeater logout', lambda: self.mc.commands.send_logout(contact), 15)
            self.sessions.pop((contact.get('public_key') or '').lower(), None)
        return contact.get('adv_name', name_or_key)

    def send_cmd(self, name_or_key: str, cmd: str) -> str:
        """Fire-and-forget command (the reply arrives as a DM). Returns the display name."""
        contact = self._contact(name_or_key)
        with self._locked():
            self._run('Repeater cmd', lambda: self.mc.commands.send_cmd(contact, cmd), 15)
        return contact.get('adv_name', name_or_key)

    def cli(self, name_or_key: str, cmd: str, timeout: float = 45.0) -> dict:
        """Send a CLI command and wait for its text reply: {reply, elapsed_ms}."""
        contact = self._contact(name_or_key)
        with self._locked():
            prefix = (contact.get('public_key') or '')[:12].lower()
            waiter = {'prefix': prefix, 'event': threading.Event(), 'reply': None}
            self.cli_waiter = waiter
            try:
                started = time.time()
                res = self._run('repeater_cmd_wait',
                                lambda: self.mc.commands.send_cmd(contact, cmd), 15)
                wait_s = 30.0
                payload = getattr(res, 'payload', None) or {}
                if isinstance(payload, dict) and 'suggested_timeout' in payload:
                    wait_s = payload['suggested_timeout'] / 800
                wait_s = min(max(wait_s, 10.0), float(timeout))

                if waiter['event'].wait(timeout=wait_s):
                    elapsed_ms = int((time.time() - started) * 1000)
                    return {'reply': waiter['reply'] or '', 'elapsed_ms': elapsed_ms}
                raise RadioTimeout(f'No reply from repeater within {wait_s:.0f}s')
            finally:
                self.cli_waiter = None

    def request(self, name_or_key: str, kind: str, *args) -> Any:
        """A binary request (status, telemetry, neighbours, clock, ...); returns its data."""
        factory, label = radio_repeater.BINARY_REQUESTS[kind]
        contact = self._contact(name_or_key)
        with self._locked():
            result = self._run(f'req_{kind}', lambda: factory(self.mc, contact, *args), 120)
        if result is None:
            raise RadioTimeout(f'No {label} response (timeout)')
        return result
