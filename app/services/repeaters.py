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

from app.domain.repeater_cli import (
    _parse_region_tree, _region_descendants, _region_tree_truncated,
    classify_set_reply, parse_default_scope, read_get_reply, region_reply_ok, set_command,
)
from app.radio import repeater as radio_repeater
from app.radio.commands import RadioError, RadioRejected, RadioTimeout
from app.services.base import RadioBusy, RadioService

logger = logging.getLogger(__name__)

BUSY_ERROR = 'Another repeater operation is in progress'


class RepeaterBusy(RadioBusy):
    def __init__(self, message: str = BUSY_ERROR):
        super().__init__(message)


class ContactNotFound(LookupError):
    pass


class RepeaterRefused(RadioRejected):
    """The repeater answered, with `Err...` (e.g. the region tree)."""


class RegionMoveRefused(ValueError):
    """A region move that would break the tree, refused before anything is sent."""


# Per CLI round-trip in a batch; a lost packet should not stall it for long.
FIELD_TIMEOUT = 30.0


def _batch_fatal(exc) -> bool:
    """True when a failure will also hit every remaining field of a batch."""
    return isinstance(exc, RepeaterBusy) or 'not connected' in str(exc).lower()


class RepeaterService(RadioService):
    LOCK_WAIT = 180.0

    def __init__(self, radio, find_contact: Callable):
        super().__init__(radio, logger)
        self._find_contact = find_contact   # name_or_key -> (contact, error)
        self.lock = threading.Lock()
        # {public_key: {is_admin, permissions, acl_permissions, server_timestamp, logged_in_at}}
        self.sessions: Dict[str, dict] = {}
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
        """Log in; returns {is_admin, permissions, acl_permissions, server_timestamp, name}
        and records the session (the last two are None on old firmware).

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
                'acl_permissions': result.get('acl_permissions'),
                'server_timestamp': result.get('server_timestamp'),
                'logged_in_at': time.time(),
            }
        return {k: result.get(k) for k in ('is_admin', 'permissions', 'acl_permissions',
                                           'server_timestamp', 'name')}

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

    # -- batches (moved from the settings and regions routes) ------------

    def read_settings(self, name_or_key: str, fields, progress=None) -> dict:
        """`get` each field in turn: {values, errors, unsupported}.

        One failed field marks only that field; a busy lock or a lost radio
        marks every remaining one with the same error.
        """
        values, errors, unsupported = {}, {}, {}
        abort_error = None
        for field in fields:
            if abort_error:
                errors[field] = abort_error
                continue
            try:
                reply = self.cli(name_or_key, f'get {field}', timeout=FIELD_TIMEOUT)['reply']
            except Exception as e:
                errors[field] = str(e) or 'Request failed'
                if _batch_fatal(e):
                    abort_error = errors[field]
                continue
            kind, text = read_get_reply(reply)
            {'value': values, 'unsupported': unsupported, 'error': errors}[kind][field] = text
            if progress:
                progress(field=field, status=kind)
        return {'values': values, 'errors': errors, 'unsupported': unsupported}

    def apply_settings(self, name_or_key: str, values: dict, progress=None) -> dict:
        """`set` each field in turn: {field: {status, reply?, error?}}."""
        results = {}
        abort_error = None
        for field, raw in values.items():
            if abort_error:
                results[field] = {'status': 'failed', 'error': abort_error}
                continue
            cmd, error = set_command(field, raw)
            if error:
                results[field] = {'status': 'failed', 'error': error}
                continue
            try:
                reply = self.cli(name_or_key, cmd, timeout=FIELD_TIMEOUT)['reply']
            except Exception as e:
                results[field] = {'status': 'failed', 'error': str(e) or 'Request failed'}
                if _batch_fatal(e):
                    abort_error = results[field]['error']
                continue
            results[field] = classify_set_reply(reply)
            if progress:
                progress(field=field, status=results[field]['status'])
        return results

    def read_regions(self, name_or_key: str) -> dict:
        """The region tree plus the default flood scope (two round-trips).

        A failed tree read raises (RepeaterRefused for an `Err` reply); a
        failed default read is reported next to the tree, not over it.
        """
        raw = self.cli(name_or_key, 'region', timeout=FIELD_TIMEOUT)['reply'] or ''
        if raw.strip().lower().startswith('err'):
            raise RepeaterRefused(raw.strip())
        payload = {'entries': _parse_region_tree(raw), 'truncated': _region_tree_truncated(raw),
                   'raw': raw}
        try:
            reply = self.cli(name_or_key, 'region default', timeout=FIELD_TIMEOUT)['reply']
        except Exception as e:
            payload['default_error'] = str(e) or 'Request failed'
        else:
            kind, value = parse_default_scope(reply)
            payload['default_scope' if kind == 'scope' else 'default_error'] = value
        return payload

    def move_region(self, name_or_key: str, name: str, parent: str) -> dict:
        """Re-parent a region, reading the tree first to do it safely.

        `region put <name> <parent>` on an existing name re-parents it
        (RegionMap::putRegion), the only way to move a region without
        deleting and recreating it. Two firmware behaviours make a blind
        `put` unsafe; the one tree read up front settles both:

        1. Cycles are not checked. The firmware refuses only a region as its
           own parent; moving one into its own descendant is accepted and
           detaches the branch from the root: it vanishes from the `region`
           listing but still occupies slots and matches packets. Invisible
           and unrecoverable from the UI, so it is refused here.
        2. `put` resets the flags. Moving a flood-denied region silently
           re-allows flood, and the reply does not say so. The pre-move flag
           is re-applied with `denyf`, so a move moves and nothing else.

        Raises RegionMoveRefused for a move refused up front.
        """
        tree = self.cli(name_or_key, 'region', timeout=FIELD_TIMEOUT)
        entries = _parse_region_tree(tree['reply'] or '')
        by_name = {e['name']: e for e in entries}
        if name not in by_name:
            raise RegionMoveRefused(f'Unknown region: {name}')
        if parent and parent not in by_name:
            raise RegionMoveRefused(f'Unknown parent: {parent}')
        if parent == name:
            raise RegionMoveRefused('A region cannot be moved into itself')
        if parent and parent in _region_descendants(entries, name):
            raise RegionMoveRefused(f'{name} cannot be moved into {parent}, '
                                    f'which is already nested under it')

        was_denied = not by_name[name]['flood_allowed']
        cmd = f'region put {name} {parent}' if parent else f'region put {name}'
        result = self.cli(name_or_key, cmd, timeout=FIELD_TIMEOUT)
        reply = (result['reply'] or '').strip()
        ok = region_reply_ok(reply)
        payload = {'ok': ok, 'action': 'move', 'command': cmd,
                   'reply': reply, 'error': None if ok else (reply or 'Empty reply'),
                   'dirty': ok, 'elapsed_ms': result.get('elapsed_ms')}
        if not (ok and was_denied):
            return payload

        # Put cleared the deny flag; put it back so the move changed only the
        # position. A failure here is reported, not swallowed: the region has
        # moved but now forwards flood traffic it was set to drop.
        try:
            restore_reply = (self.cli(name_or_key, f'region denyf {name}',
                                      timeout=FIELD_TIMEOUT)['reply'] or '').strip()
            restore_error = None
        except Exception as e:
            restore_reply, restore_error = '', (str(e) or 'Request failed')
        if restore_error is None and restore_reply.lower().startswith('ok'):
            payload['flood_restored'] = True
        else:
            payload['flood_restore_failed'] = True
            payload['flood_restore_error'] = restore_reply or restore_error or 'Request failed'
        return payload
