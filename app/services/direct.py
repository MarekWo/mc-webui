"""Direct messages: send, the retry engine and delivery confirmation (stage 3, R11).

Moved verbatim from app/device_manager.py in R11 C1; the following R11
commits persist the retry state, make one confirmation function, add the
startup sweep and cancel.

Threads: send_dm runs on a request thread and schedules dm_retry_task on
the radio loop; everything else here runs on the loop, with database work
through ``run_db`` (the facade's writer helper).
"""
import asyncio
import json
import logging
import time
import uuid
from collections import OrderedDict
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from app.domain.contacts import _to_str
from app.radio.commands import (
    NotConnected, _event_error_text, _event_failed, _reply_was_lost, failure_kind,
)
from app.radio.raw import wait_for_dispatcher
from app.services.base import RadioService
from app.services.sends import DatabaseSwapped, db_path, in_database, live_radio

logger = logging.getLogger(__name__)


MAX_STRAYS = 256


class RetryAbandoned(Exception):
    """The DM went out on another radio, or its row is in another file."""


@dataclass(frozen=True, eq=False)
class Home:
    """Where a DM went out: its retries go there too, or nowhere. A reconnect
    to the same radio is the same home. While the key of the radio is not
    known (no connection, no answer yet) it is not another one: a connection
    brings its key before anything can be sent on it. A home without a key is
    told by its connection."""
    mc: Any
    radio: str
    db_path: str

    def same_file(self, db) -> bool:
        return db_path(db) == self.db_path

    def holds(self, manager, db) -> bool:
        if not self.same_file(db):
            return False
        if not self.radio:
            return manager.mc is self.mc
        return live_radio(manager) in ('', self.radio)


class DirectMessagingService(RadioService):

    def __init__(self, radio, db, *, run_db):
        super().__init__(radio, logger)
        self._database = db          # callable -> Database
        self._run_db = run_db        # async (fn, *a, **k): the facade's writer helper
        self._pending_acks = {}      # {ack_code_hex: dm_id} — maps retry acks to DM
        self._retry_tasks = {}       # {dm_id: concurrent Future} — active retry coroutines
        self._retry_context = {}     # {dm_id: {attempt, max_attempts, path}} — for _on_ack
        # R11: the retry state is also persisted (dm_retries, dm_ack_codes) so
        # a restart can close what it interrupted; these dicts are the live
        # process's view. Rows of this boot belong to tasks of this process.
        self.boot_id = uuid.uuid4().hex
        self._rotated = set()         # contact keys switched to a configured path
        self._cancel_requested = set()  # dm_ids whose retry the user cancelled
        self._delivered = set()       # dm_ids confirmed while their task still runs
        self._homes = {}              # {dm_id: Home} of DMs with a retry
        # ACKs stored as nobody's, newest last: {code: n-th}; the count so far
        self._strays = OrderedDict()
        self._stray_count = 0
        # {db file: dm_ids} of retries given up after a radio swap: closed by
        # the sweep when that file is opened again
        self._abandoned = {}

    # -- persisted state (R11) -------------------------------------------------

    def _has_state(self) -> bool:
        return hasattr(self._database(), 'dm_retry_confirm')

    def _home(self, mc, expect=None) -> Home:
        if expect is not None:
            return Home(mc, expect.radio, expect.db_path)
        return Home(mc, live_radio(self._radio), db_path(self._database()))

    def _require_home(self, home: Optional[Home]) -> None:
        """Raise RetryAbandoned when the radio on the line is not the one the
        DM went out on. On the loop: nothing can change before the caller's
        next await."""
        if home is not None and not home.holds(self._radio, self._database()):
            raise RetryAbandoned('another radio was connected meanwhile')

    async def _at_home(self, home: Optional[Home], fn, *args, **kwargs):
        """One database job, in the file the DM is in or not at all."""
        def job():
            if home is not None and not home.same_file(self._database()):
                raise RetryAbandoned('another database was opened meanwhile')
            return fn(*args, **kwargs)
        return await self._run_db(job)

    async def _persist(self, method: str, *args, home: Optional[Home] = None, **kwargs):
        """Write retry state through the writer; best effort, never fails a send."""
        db = self._database()
        fn = getattr(db, method, None)
        if fn is None:
            return None
        try:
            return await self._at_home(home, fn, *args, **kwargs)
        except RetryAbandoned:
            raise
        except Exception as e:
            logger.warning(f"DM retry state not saved ({method}): {e}")
            return None

    def _resolve_dm_recipient(self, key: str):
        """Find the device contact for a full public key or a unique prefix.

        Returns (contact, None) or (None, failure), failure being the
        result dict send_dm() returns.
        """
        matches = self._radio._match_contact_key(key)
        if len(matches) == 1:
            return matches[0], None
        if matches:
            return None, {'success': False, 'error_kind': 'ambiguous',
                          'error': self._radio._ambiguous_prefix_error(key, len(matches))}
        # Contact must exist on device to send DM
        return None, {'success': False, 'error_kind': 'not_on_device',
                      'error': (f'Contact not on device. '
                                f'Re-add {(key or "").strip().lower()[:12]}... '
                                f'via Contacts page.')}

    def send_dm(self, recipient_pubkey: str, text: str,
                timestamp: Optional[int] = None, expect=None) -> Dict:
        """Send a direct message with background retry. Returns result dict.

        ``timestamp`` (unix seconds) overrides the send time: a room post
        must not repeat the previous one's (R18, the room's replay guard).

        A failure carries error_kind, so a route can answer with the right
        status without parsing the text: 'not_connected', 'not_on_device' and
        'ambiguous' (the recipient), 'timeout' and 'device' (the radio's
        reply), 'exception'.

        ``expect`` (/api/v1, app/services/sends.py Expected): what the request
        saw when it came in, checked right before the packet command
        ('radio_changed', nothing sent). With it the bridge giving up is
        'timeout' and a radio loop that is not running 'not_connected'; 2.x
        callers get 'exception' for both, as before.
        """
        if not self._radio.is_connected:
            return {'success': False, 'error_kind': 'not_connected',
                    'error': 'Device not connected'}

        try:
            # Find contact in device's contact table. A key prefix must match
            # exactly one contact, and everything after this point (the stored
            # row, the ACK mapping, the retries) uses the contact's full key.
            contact, failure = self._resolve_dm_recipient(recipient_pubkey)
            if failure:
                return failure
            recipient_pubkey = contact.get('public_key', '').lower()

            # Generate timestamp once — same for all retries (enables receiver dedup)
            if timestamp is None:
                timestamp = int(time.time())

            mc = self.mc
            db = self._database()
            if expect is not None:
                refused = expect.refusal(self._radio, mc, db)
                if refused:
                    return refused
            home = self._home(mc, expect)
            strays = self._stray_count
            try:
                event = self._radio.execute(
                    mc.commands.send_msg(contact, text, timestamp=timestamp, attempt=0))
            except (NotConnected, FuturesTimeoutError) as e:
                if expect is None:
                    raise
                if isinstance(e, NotConnected):
                    return {'success': False, 'error_kind': 'not_connected', 'error': str(e)}
                logger.error(f"send_msg to {recipient_pubkey[:12]} timed out")
                return {'success': False, 'timed_out': True, 'error_kind': 'timeout',
                        'error': 'No reply from the device (timeout); '
                                 'the message may still have gone out'}

            event_data = getattr(event, 'payload', None) or {}

            if _event_failed(event):
                # The ERROR payload is a device ERR frame ({error_code,
                # code_string}) or a client-side {reason}; say which.
                logger.warning(f"Device error sending DM to {recipient_pubkey[:12]}: "
                               f"payload={event_data}, contact_type={type(contact).__name__}")
                if _reply_was_lost(event):
                    return {'success': False, 'timed_out': True, 'error_kind': 'timeout',
                            'error': 'Device error sending DM: device not responding (timeout)'}
                return {'success': False,
                        'error_kind': 'device' if expect is None else failure_kind(event),
                        'error': f'Device error sending DM: {_event_error_text(event)}'}

            ack = _to_str(event_data.get('expected_ack'))
            suggested_timeout = event_data.get('suggested_timeout', 15000)

            # Store sent DM in database (single record, not per-retry)
            dm_row = dict(
                contact_pubkey=recipient_pubkey.lower(),
                direction='out',
                content=text,
                timestamp=timestamp,
                expected_ack=ack or None,
                pkt_payload=_to_str(event_data.get('pkt_payload')) or None,
            )
            try:
                if self._has_state():
                    dm_id = in_database(
                        db, home.db_path, db.insert_dm_with_retry,
                        dm_row, dict(boot_id=self.boot_id, code=ack or None, now=timestamp))
                else:
                    dm_id = in_database(db, home.db_path, db.insert_direct_message, **dm_row)
            except DatabaseSwapped as e:
                # On air, but its database is not open any more
                logger.error(f"DM to {recipient_pubkey[:12]} not stored: {e}")
                return {'success': False, 'timed_out': True, 'error_kind': 'timeout',
                        'error': 'The radio was swapped while it was sending; '
                                 'the message may have gone out'}

            # What an earlier DM with this id (in another file) left behind
            self._delivered.discard(dm_id)
            self._cancel_requested.discard(dm_id)
            self._homes[dm_id] = home

            # Register ack → dm_id mapping for _on_ack handler
            if ack:
                self._pending_acks[ack] = dm_id

            def start_retry():
                task = asyncio.run_coroutine_threadsafe(
                    self._radio._dm_retry_task(
                        dm_id, contact, text, timestamp,
                        ack, suggested_timeout
                    ),
                    self._radio._loop
                )
                self._retry_tasks[dm_id] = task
                task.add_done_callback(lambda _: self._forget_home(dm_id, home))

            if ack and self._confirm_early_ack(home, dm_id, ack, strays, contact, start_retry):
                return {'success': True, 'message': 'DM sent', 'id': dm_id,
                        'expected_ack': ack}

            # Launch background retry task
            start_retry()

            return {
                'success': True,
                'message': 'DM sent',
                'id': dm_id,
                'expected_ack': ack,
            }

        except Exception as e:
            logger.error(f"Failed to send DM: {e}")
            return {'success': False, 'error_kind': 'exception', 'error': str(e)}

    def _forget_home(self, dm_id: int, home: Home) -> None:
        if self._homes.get(dm_id) is home:
            self._homes.pop(dm_id, None)

    def _stray(self, code) -> None:
        """On the writer thread: an ACK that is (so far) nobody's."""
        self._stray_count += 1
        self._strays[code] = self._stray_count
        self._strays.move_to_end(code)
        while len(self._strays) > MAX_STRAYS:
            self._strays.popitem(last=False)

    def _confirm_early_ack(self, home: Home, dm_id: int, code: str, after: int, contact,
                           start_retry) -> bool:
        """An ACK that came before the code was registered was stored as
        nobody's: give it to its DM. True when there was one: the DM is
        delivered and needs no retries (they start after all when that cannot
        be stored)."""
        db = self._database()
        # The writer runs the ACK's job before the DM's insert (then it is a
        # stray here by now) or after it (then it finds the code in the row)
        if self._strays.get(code, 0) <= after:
            return False
        try:
            early = in_database(db, home.db_path, db.claim_ack, dm_id, code)
        except DatabaseSwapped:
            return False
        if early is None:
            return False
        hops = contact.get('out_path_len', -1)
        mode = contact.get('out_path_hash_mode', 0)
        self._retry_context[dm_id] = {
            'attempt': 1, 'max_attempts': 1,
            'path': self._extract_path_hex(contact.get('out_path', ''), hops, mode),
            'hash_size': mode + 1 if hops > 0 and mode >= 0 else 1}
        asyncio.run_coroutine_threadsafe(
            self._confirm_or_retry(code, early, dm_id, home, start_retry), self._radio._loop)
        return True

    async def _confirm_or_retry(self, code: str, early, dm_id: int, home: Home, start_retry):
        try:
            outcome = await self.confirm(code, early, source='ack', dm_id=dm_id, claimed=True)
            if outcome == 'other':
                # Another radio's file is open: its sweep closes the retry when
                # its own is opened again
                self._give_up(dm_id, home)
            return
        except Exception as e:
            logger.error(f"Early ACK of dm_id={dm_id} not stored: {e}")
        try:
            row = await self._persist('get_dm_retry', dm_id, home=home)
        except RetryAbandoned:
            row = None
        if row and row.get('state') != 'active':
            return                              # stored; what failed came after it
        start_retry()

    async def _change_path_async(self, contact, path_hex: str, hash_size: int = 1,
                                 home: Optional[Home] = None):
        """Change contact path on device with proper hash_size encoding.
        Returns the radio's reply."""
        path_hash_mode = hash_size - 1  # 0=1B, 1=2B, 2=3B
        self._require_home(home)
        event = await self.mc.commands.change_contact_path(contact, path_hex,
                                                           path_hash_mode=path_hash_mode)
        # Invalidate contacts cache so UI gets fresh path data
        self._radio._publish('contacts.changed')
        await self._path_changed(event, contact, path_hex, len(path_hex) // (2 * hash_size), home)
        return event

    async def _reset_path(self, contact, home: Optional[Home]) -> None:
        self._require_home(home)
        try:
            event = await self.mc.commands.reset_path(contact)
        except Exception:
            return
        await self._path_changed(event, contact, '', -1, home)

    async def _path_changed(self, event, contact, path_hex: str, hops: int,
                            home: Optional[Home]) -> None:
        """The stored contact follows the device path (J5); best effort."""
        key = contact.get('public_key') if isinstance(contact, dict) else None
        if _event_failed(event) or not key:
            return
        try:
            await self._at_home(home or self._home(self.mc), self._radio.paths.store_device_path,
                                key, path_hex, hops)
        except Exception as e:
            logger.debug(f"Device path of {key[:12]} not stored: {e}")

    async def _restore_primary_path(self, contact, contact_pubkey: str,
                                    home: Optional[Home] = None):
        """Restore the primary configured path on the device after retry exhaustion."""
        self._require_home(home)
        try:
            primary = (await self._at_home(home, self._database().get_primary_contact_path,
                                           contact_pubkey))
            if primary:
                await self._change_path_async(contact, primary['path_hex'], primary['hash_size'],
                                              home)
                logger.info(f"Restored primary path for {contact_pubkey[:12]}")
            else:
                logger.debug(f"No primary path to restore for {contact_pubkey[:12]}")
            self._rotated.discard(contact_pubkey)
        except RetryAbandoned:
            raise
        except Exception as e:
            logger.warning(f"Failed to restore primary path for {contact_pubkey[:12]}: {e}")

    async def _dm_retry_send_and_wait(self, contact, text, timestamp, attempt,
                                       dm_id, suggested_timeout, min_wait, home=None):
        """Send a DM retry attempt and wait for ACK. Returns True if delivered."""

        logger.debug(f"DM retry attempt #{attempt}: sending dm_id={dm_id}")

        self._require_home(home)
        try:
            result = await self.mc.commands.send_msg(
                contact, text, timestamp=timestamp, attempt=attempt
            )
        except Exception as e:
            logger.warning(f"DM retry #{attempt}: send error: {e}")
            return False

        if _event_failed(result):
            logger.warning(f"DM retry #{attempt}: device error")
            return False

        retry_ack = _to_str(result.payload.get('expected_ack'))
        if retry_ack:
            self._require_home(home)
            self._pending_acks[retry_ack] = dm_id
            ctx = self._retry_context.get(dm_id) or {}
            await self._persist('dm_retry_add_code', dm_id, retry_ack, ctx.get('attempt', attempt + 1),
                                ctx.get('path', ''), ctx.get('hash_size', 1), int(time.time()),
                                home=home)
            new_timeout = result.payload.get('suggested_timeout', suggested_timeout)
            wait_s = max(new_timeout / 1000 * 1.2, min_wait)

            logger.debug(f"DM retry #{attempt}: waiting {wait_s:.0f}s for ACK {retry_ack[:8]}...")

            ack_event = await wait_for_dispatcher(
                self.mc, 'ACK',
                attribute_filters={"code": retry_ack},
                timeout=wait_s
            )
            if ack_event:
                await self._radio._no_cancel_point(self._confirm_delivery(dm_id, retry_ack, ack_event))
                return True

            logger.debug(f"DM retry #{attempt}: no ACK received (timeout)")

        return False

    def _emit_retry_status(self, dm_id: int, expected_ack: str,
                            attempt: int, max_attempts: int):
        """Notify frontend about retry progress."""
        if self._radio.events:
            self._radio._publish('dm_retry_status', {
                'dm_id': dm_id,
                'expected_ack': expected_ack,
                'attempt': attempt,
                'max_attempts': max_attempts,
            })

    def _emit_retry_failed(self, dm_id: int, expected_ack: str,
                            attempt: int = 0, max_attempts: int = 0):
        """Notify frontend that all retry attempts were exhausted."""
        if self._radio.events:
            self._radio._publish('dm_retry_failed', {
                'dm_id': dm_id,
                'expected_ack': expected_ack,
                'attempt': attempt,
                'max_attempts': max_attempts,
            })

    @staticmethod
    def _paths_match(contact_out_path: str, contact_out_path_len: int,
                     contact_out_path_hash_mode: int,
                     configured_path: dict) -> bool:
        """Check if device's current path matches a configured path.

        contact_out_path_len holds the hop count (meshcore lib 2.x already
        masks the upper bits). contact_out_path_hash_mode is the hash-size
        mode: 0=1B, 1=2B, 2=3B per hop.
        """
        if contact_out_path_len <= 0:
            return False
        cfg_hash_size = configured_path['hash_size']
        device_hash_size = max(1, contact_out_path_hash_mode + 1) if contact_out_path_hash_mode >= 0 else 1
        if device_hash_size != cfg_hash_size:
            return False
        hop_count = contact_out_path_len
        meaningful_len = hop_count * device_hash_size * 2
        return (contact_out_path.lower()[:meaningful_len] ==
                configured_path['path_hex'].lower()[:meaningful_len])

    @staticmethod
    def _extract_path_hex(out_path: str, out_path_len: int, out_path_hash_mode: int = 0) -> str:
        """Extract meaningful hex portion from a device contact path.

        out_path_len holds the hop count. out_path_hash_mode is the hash-size
        mode: 0=1B, 1=2B, 2=3B per hop.
        """
        if out_path_len <= 0 or not out_path:
            return ''
        hop_count = out_path_len
        hash_size = max(1, out_path_hash_mode + 1) if out_path_hash_mode >= 0 else 1
        meaningful_len = hop_count * hash_size * 2
        return out_path[:meaningful_len].lower() if meaningful_len > 0 else ''

    async def delayed_path_backfill(self, dm_id: int, pubkey: str, delay: float = 3.0):
        """After a FLOOD delivery with empty path, wait and read the contact's updated path."""
        home = self._homes.get(dm_id) or self._home(self.mc)
        try:
            await asyncio.sleep(delay)
            self._require_home(home)
            if not self.mc or not self.mc.contacts:
                return
            contact = self.mc.contacts.get(pubkey)
            if not contact:
                return
            out_path = contact.get('out_path', '')
            out_path_len = contact.get('out_path_len', -1)
            out_path_hash_mode = contact.get('out_path_hash_mode', 0)
            path_hex = self._extract_path_hex(out_path, out_path_len, out_path_hash_mode)
            bf_hash_size = max(1, out_path_hash_mode + 1) if (out_path_len > 0 and out_path_hash_mode >= 0) else 1
            if not path_hex:
                logger.debug(f"Delayed path backfill: still no path for dm_id={dm_id}")
                return
            # Check DB — only update if delivery_path is still empty
            dm = (await self._at_home(home, self._database().get_dm_by_id, dm_id))
            if not dm or dm.get('delivery_path'):
                return  # already has a path, skip
            (await self._at_home(home, self._database().update_dm_delivery_info,
                dm_id,
                dm.get('delivery_attempt') or 1,
                dm.get('delivery_max_attempts') or 1,
                path_hex,
                bf_hash_size))
            if self._radio.events:
                self._radio._publish('dm_delivered_info', {
                    'dm_id': dm_id,
                    'attempt': dm.get('delivery_attempt') or 1,
                    'max_attempts': dm.get('delivery_max_attempts') or 1,
                    'path': path_hex,
                    'hash_size': bf_hash_size,
                })
            logger.info(f"Delayed path backfill: updated dm_id={dm_id} with path {path_hex[:16]}")
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.debug(f"Delayed path backfill failed for dm_id={dm_id}: {e}")

    # -- startup sweep and cancel (R11) ------------------------------------------

    async def _grace_period(self) -> int:
        saved = await self._persist('get_setting_json', 'dm_retry_settings', {})
        if isinstance(saved, dict) and saved.get('grace_period') is not None:
            return int(saved['grace_period'])
        return 60

    async def sweep(self) -> int:
        """At connect: close what a previous process left (Marek, 2026-11-28).

        A retry still 'active' under another boot id was interrupted by a
        shutdown: it becomes 'interrupted' (the DM reads 'failed'), with one
        more grace period for a late ACK. A contact left on a rotated path
        gets its primary path back. Retries of this process are not touched
        (a reconnect runs this too). Returns the number of retries closed.
        """
        if not self._has_state():
            return 0
        db = self._database()
        path = db_path(db)
        given_up = self._abandoned.pop(path, set())
        try:
            rows = await self._run_db(db.dm_retry_left_over, self.boot_id, sorted(given_up))
        except Exception:
            self._abandoned.setdefault(path, set()).update(given_up)
            raise
        if not rows:
            return 0
        now = int(time.time())
        grace = await self._grace_period()
        closed_count = 0
        for row in rows:
            dm_id = row['dm_id']
            if row['state'] == 'active':
                closed = await self._run_db(db.dm_retry_finish, dm_id, 'interrupted', now,
                                            accept_until=now + grace)
                if closed:
                    closed_count += 1
                    logger.warning(f"DM retry interrupted by a restart: dm_id={dm_id}, "
                                   f"attempt {row['attempt']}/{row['max_attempts']}; marked failed")
                    self._emit_retry_failed(dm_id, row.get('expected_ack') or '',
                                            row['attempt'] or 0, row['max_attempts'] or 0)
            if row['path_rotated']:
                pubkey = (row.get('contact_pubkey') or '').lower()
                contact = (getattr(self.mc, 'contacts', None) or {}).get(pubkey) if self.mc else None
                if contact:
                    await self._restore_primary_path(contact, pubkey)
                    await self._run_db(db.dm_retry_set_path_rotated, dm_id, False, now)
                else:
                    logger.warning(f"DM retry: {pubkey[:12]} was left on a rotated path, "
                                   "but it is not on the device; not restored")
        return closed_count

    def cancel_retry(self, dm_id: int) -> None:
        """Stop the retries of a DM (request thread). The DM then reads 'failed'.

        The task's finally restores the primary path and closes the retry as
        'cancelled' (Marek, 2026-11-28: API only, status failed).
        """
        task = self._retry_tasks.get(dm_id)
        if task is None or task.done():
            raise LookupError('No retry in progress for this message')
        self._cancel_requested.add(dm_id)
        # Task.cancel is not thread-safe: hand it to the task's own loop
        # unless we are already on it (R15).
        import asyncio
        loop = task.get_loop() if hasattr(task, 'get_loop') else None   # else a thread-safe future
        try:
            on_loop = loop is not None and asyncio.get_running_loop() is loop
        except RuntimeError:
            on_loop = False
        if loop is None or on_loop or not loop.is_running():
            task.cancel()
        else:
            loop.call_soon_threadsafe(task.cancel)

    async def dm_retry_task(self, dm_id: int, contact, text: str,
                            timestamp: int, initial_ack: str,
                            suggested_timeout: int):
        """The retry task, with cleanup in a finally (audit section 2, R11).

        Whatever ends it (delivery, exhaustion, a cancel from an ACK handler
        or from the user, an exception), a contact left on a rotated path
        gets its primary path back and the bookkeeping is released.
        """
        contact_pubkey = (contact.get('public_key') or '').lower()
        home = self._homes.get(dm_id)
        if home is None:
            home = self._homes[dm_id] = self._home(self.mc)
        try:
            try:
                await self._retry_body(dm_id, contact, text, timestamp, initial_ack,
                                       suggested_timeout, home)
            finally:
                await self._retry_cleanup(dm_id, contact, contact_pubkey, initial_ack, home)
        except RetryAbandoned as e:
            logger.warning(f"DM retry given up: dm_id={dm_id}: {e}")
            await self._close_abandoned(dm_id, contact_pubkey, initial_ack, home)

    def drop_foreign(self) -> None:
        """At connect, before anything is sent on it: give up the retries of
        another radio or database (on the loop)."""
        for dm_id, home in list(self._homes.items()):
            if not home.holds(self._radio, self._database()):
                task = self._retry_tasks.get(dm_id)
                self._give_up(dm_id, home)
                if task is not None and not task.done():
                    task.cancel()

    def _give_up(self, dm_id: int, home: Home) -> None:
        """Forget a retry whose radio is gone: nothing of it may match a DM or
        an ACK of the radio that is there now."""
        self._abandoned.setdefault(home.db_path, set()).add(dm_id)
        if self._homes.get(dm_id) is not home:
            return                      # the id is another file's DM already
        self._homes.pop(dm_id, None)
        self._retry_tasks.pop(dm_id, None)
        self._retry_context.pop(dm_id, None)
        self._cancel_requested.discard(dm_id)
        self._delivered.discard(dm_id)
        for code in [k for k, v in self._pending_acks.items() if v == dm_id]:
            self._pending_acks.pop(code, None)

    async def _close_abandoned(self, dm_id: int, contact_pubkey: str, initial_ack: str,
                               home: Home) -> None:
        """Mark it failed if its file is still the open one, else the sweep
        does when that file is opened again. A rotated path stays marked in
        its row: the sweep restores it on the radio it is on."""
        ctx = self._retry_context.get(dm_id) or {}
        self._give_up(dm_id, home)
        self._rotated.discard(contact_pubkey)
        now = int(time.time())
        try:
            closed = await self._persist('dm_retry_finish', dm_id, 'interrupted', now,
                                         accept_until=now + await self._grace_period(),
                                         home=home)
        except RetryAbandoned:
            return
        if closed:
            self._emit_retry_failed(dm_id, initial_ack, ctx.get('attempt', 0),
                                    ctx.get('max_attempts', 0))

    async def _retry_cleanup(self, dm_id, contact, contact_pubkey, initial_ack, home):
        self._require_home(home)
        if contact_pubkey in self._rotated and self._radio.is_connected:
            try:
                await asyncio.wait_for(
                    self._restore_primary_path(contact, contact_pubkey, home), 10)
            except RetryAbandoned:
                raise
            except Exception as e:
                logger.warning(f"DM retry: primary path not restored for {contact_pubkey[:12]}: {e}")
        if dm_id in self._cancel_requested:
            self._cancel_requested.discard(dm_id)
            now = int(time.time())
            grace = 60
            saved = await self._persist('get_setting_json', 'dm_retry_settings', {}, home=home)
            if isinstance(saved, dict) and saved.get('grace_period') is not None:
                grace = int(saved['grace_period'])
            closed = await self._persist('dm_retry_finish', dm_id, 'cancelled', now,
                                         accept_until=now + grace, home=home)
            if closed:
                logger.info(f"DM retry cancelled by the user: dm_id={dm_id}")
                ctx = self._retry_context.get(dm_id) or {}
                self._emit_retry_failed(dm_id, initial_ack, ctx.get('attempt', 0),
                                        ctx.get('max_attempts', 0))
        still_rotated = contact_pubkey in self._rotated
        if still_rotated:
            logger.warning(f"DM retry: {contact_pubkey[:12]} left on a rotated path "
                           "(radio gone); the next start restores it")
        await self._persist('dm_retry_set_path_rotated', dm_id, still_rotated, int(time.time()),
                            home=home)
        self._rotated.discard(contact_pubkey)
        self._forget_home(dm_id, home)
        self._retry_tasks.pop(dm_id, None)
        self._retry_context.pop(dm_id, None)
        self._delivered.discard(dm_id)
        # Codes still registered here would let a much later ACK or
        # PATH_UPDATE confirm without the accept window: the database's
        # window (accept_until) serves late ACKs from now on.
        for code in [k for k, v in self._pending_acks.items() if v == dm_id]:
            self._pending_acks.pop(code, None)

    async def _retry_body(self, dm_id: int, contact, text: str,
                          timestamp: int, initial_ack: str,
                          suggested_timeout: int, home: Home):
        """Background retry with same timestamp for dedup on receiver.

        4-scenario matrix based on (has_path × has_configured_paths):
        - Scenario 1: No path, no configured paths → FLOOD only
        - Scenario 2: Has path, no configured paths → DIRECT + optional FLOOD
        - Scenario 3: No path, has configured paths → FLOOD first, then configured path rotation
        - Scenario 4: Has path, has configured paths → DIRECT on current path, configured path rotation, optional FLOOD

        The no_auto_flood per-contact flag prevents automatic DIRECT→FLOOD reset
        in Scenarios 2 and 4.  Ignored in Scenarios 1 and 3.
        Settings loaded from app_settings DB table (key: dm_retry_settings).
        """

        # ── Load configurable retry settings from DB ──
        _defaults = {
            'direct_max_retries': 3, 'direct_flood_retries': 1,
            'flood_max_retries': 3, 'direct_interval': 30,
            'flood_interval': 60, 'grace_period': 60,
        }
        self._require_home(home)
        saved = (await self._at_home(home, self._database().get_setting_json, 'dm_retry_settings', {}))
        cfg = {**_defaults, **(saved or {})}
        if self._has_state():
            # An ACK may have confirmed it before this task was registered
            row = await self._at_home(home, self._database().get_dm_retry, dm_id)
            if row and row['state'] != 'active':
                return

        contact_pubkey = contact.get('public_key', '').lower()
        # 0 hops is a path too (a direct neighbour): the radio sends direct, and
        # only a reset makes it flood. -1: none.
        has_path = contact.get('out_path_len', -1) >= 0

        # Capture original device path for dedup (contact dict may mutate)
        original_out_path = contact.get('out_path', '').lower()
        original_out_path_len = contact.get('out_path_len', -1)
        original_out_path_hash_mode = contact.get('out_path_hash_mode', 0)

        # Load user-configured paths and no_auto_flood flag
        configured_paths = (await self._at_home(home, self._database().get_contact_paths, contact_pubkey)) if contact_pubkey else []
        no_auto_flood = (await self._at_home(home, self._database().get_contact_no_auto_flood, contact_pubkey)) if contact_pubkey else False
        has_configured_paths = bool(configured_paths)

        min_wait = float(cfg['direct_interval']) if has_path else float(cfg['flood_interval'])
        wait_s = max(suggested_timeout / 1000 * 1.2, min_wait)

        # Determine scenario for logging
        if has_path and has_configured_paths:
            scenario = "S4_DIRECT_SD_FLOOD"
        elif has_path:
            scenario = "S2_DIRECT_FLOOD"
        elif has_configured_paths:
            scenario = "S3_FLOOD_SD"
        else:
            scenario = "S1_FLOOD"

        # ── Pre-compute path split and max_attempts ──
        def _split_primary_and_others(paths):
            primary = None
            others = []
            for p in paths:
                if p.get('is_primary') and primary is None:
                    primary = p
                else:
                    others.append(p)
            return primary, others

        primary_path = None
        other_paths = []
        rotation_order = []
        if has_configured_paths:
            primary_path, other_paths = _split_primary_and_others(configured_paths)
            rotation_order = ([primary_path] if primary_path else []) + other_paths

        retries_per_path = max(1, cfg['direct_max_retries'])

        if scenario == "S1_FLOOD":
            max_attempts = 1 + cfg['flood_max_retries']
        elif scenario == "S2_DIRECT_FLOOD":
            max_attempts = 1 + cfg['direct_max_retries']
            if not no_auto_flood:
                max_attempts += cfg['direct_flood_retries']
        elif scenario == "S3_FLOOD_SD":
            max_attempts = (1 + cfg['flood_max_retries']
                            + len(rotation_order) * retries_per_path)
        else:  # S4
            deduped = sum(1 for p in rotation_order
                          if self._paths_match(original_out_path, original_out_path_len,
                                               original_out_path_hash_mode, p))
            effective_sd = len(rotation_order) - deduped
            max_attempts = 1 + cfg['direct_max_retries'] + effective_sd * retries_per_path
            if not no_auto_flood:
                max_attempts += cfg['flood_max_retries']

        # Track current path hex and hash_size for delivery info
        path_desc = self._extract_path_hex(original_out_path, original_out_path_len,
                                            original_out_path_hash_mode) if has_path else ''
        path_hash_size = (max(1, original_out_path_hash_mode + 1)
                          if has_path and original_out_path_len > 0
                              and original_out_path_hash_mode >= 0 else 1)

        logger.info(f"DM retry task started: dm_id={dm_id}, scenario={scenario}, "
                     f"configured_paths={len(configured_paths)}, no_auto_flood={no_auto_flood}, "
                     f"max_attempts={max_attempts}, wait={wait_s:.0f}s")

        # ── Local helper: update context, emit status, send ──
        # Delivery info is stored by _on_ack() using _retry_context (avoids cancel race)
        async def _retry(attempt_num, min_wait_s):
            if dm_id in self._delivered:
                return True   # a handler confirmed it while the previous wait ended
            self._require_home(home)
            display = attempt_num + 1  # attempt 0 = initial send = display 1
            self._retry_context[dm_id] = {
                'attempt': display, 'max_attempts': max_attempts,
                'path': path_desc, 'hash_size': path_hash_size,
            }
            self._emit_retry_status(dm_id, initial_ack, display, max_attempts)
            await self._persist('dm_retry_set_attempt', dm_id, display, max_attempts,
                                path_desc, path_hash_size, int(time.time()), home=home)
            return await self._dm_retry_send_and_wait(
                contact, text, timestamp, attempt_num, dm_id,
                suggested_timeout, min_wait_s, home
            )

        # ── Wait for initial ACK (attempt 1) ──
        # Delivery info stored by _on_ack() via _retry_context (avoids cancel race)
        self._retry_context[dm_id] = {
            'attempt': 1, 'max_attempts': max_attempts,
            'path': path_desc, 'hash_size': path_hash_size,
        }
        self._emit_retry_status(dm_id, initial_ack, 1, max_attempts)
        await self._persist('dm_retry_set_attempt', dm_id, 1, max_attempts,
                            path_desc, path_hash_size, int(time.time()), home=home)
        if initial_ack:
            logger.debug(f"DM retry: waiting {wait_s:.0f}s for initial ACK {initial_ack[:8]}...")
            ack_event = await wait_for_dispatcher(
                self.mc, 'ACK',
                attribute_filters={"code": initial_ack},
                timeout=wait_s
            )
            if ack_event:
                await self._radio._no_cancel_point(self._confirm_delivery(dm_id, initial_ack, ack_event))
                return
            logger.debug(f"DM retry: initial ACK not received (timeout)")

        attempt = 0  # Global attempt counter (0 = initial send already done)

        # ════════════════════════════════════════════════════════════
        # Scenario 1: No path, no configured paths → FLOOD only
        # ════════════════════════════════════════════════════════════
        if not has_path and not has_configured_paths:
            for _ in range(cfg['flood_max_retries']):
                attempt += 1
                if await _retry(attempt, float(cfg['flood_interval'])):
                    return

        # ════════════════════════════════════════════════════════════
        # Scenario 2: Has path, no configured paths → DIRECT + optional FLOOD
        # ════════════════════════════════════════════════════════════
        elif has_path and not has_configured_paths:
            # Phase 1: Direct retries on current path
            for _ in range(cfg['direct_max_retries']):
                attempt += 1
                if await _retry(attempt, float(cfg['direct_interval'])):
                    return

            # Phase 2: Optional FLOOD fallback (controlled by no_auto_flood)
            if not no_auto_flood:
                logger.info("DM retry: direct exhausted, resetting to FLOOD")
                await self._reset_path(contact, home)
                path_desc = ''
                path_hash_size = 1
                for _ in range(cfg['direct_flood_retries']):
                    attempt += 1
                    if await _retry(attempt, float(cfg['flood_interval'])):
                        return

        # ════════════════════════════════════════════════════════════
        # Scenario 3: No path, has configured paths → FLOOD first, then configured path rotation
        # ════════════════════════════════════════════════════════════
        elif not has_path and has_configured_paths:
            # Phase 1: FLOOD retries per NoPath settings (discover new path)
            logger.info("DM retry: FLOOD first to discover new path")
            for _ in range(cfg['flood_max_retries']):
                attempt += 1
                if await _retry(attempt, float(cfg['flood_interval'])):
                    return  # Firmware sets discovered path automatically

            # Phase 2: Configured path rotation (primary first, then others by sort_order)
            logger.info("DM retry: FLOOD exhausted, rotating through configured paths")
            direct_interval = float(cfg['direct_interval'])

            for path_info in rotation_order:
                try:
                    await self._change_path_async(contact, path_info['path_hex'],
                                                  path_info['hash_size'], home)
                    label = path_info.get('label', '')
                    path_desc = path_info['path_hex']
                    path_hash_size = path_info['hash_size']
                    logger.info(f"DM retry: switched to path '{label}' ({path_info['path_hex']})")
                    self._rotated.add(contact_pubkey)
                    await self._persist('dm_retry_set_path_rotated', dm_id, True, int(time.time()),
                                        home=home)
                except RetryAbandoned:
                    raise
                except Exception as e:
                    logger.warning(f"DM retry: failed to switch path: {e}")
                    continue

                for _ in range(retries_per_path):
                    attempt += 1
                    if await _retry(attempt, direct_interval):
                        await self._restore_primary_path(contact, contact_pubkey, home)
                        return

            # Restore primary path regardless of outcome
            await self._restore_primary_path(contact, contact_pubkey, home)

        # ════════════════════════════════════════════════════════════
        # Scenario 4: Has path + has configured paths → DIRECT on current path, configured path rotation, optional FLOOD
        # ════════════════════════════════════════════════════════════
        else:  # has_path and has_configured_paths
            # Phase 1: Direct retries on current path
            for _ in range(cfg['direct_max_retries']):
                attempt += 1
                if await _retry(attempt, float(cfg['direct_interval'])):
                    return  # Delivered on current path, no change needed

            # Phase 2: Configured path rotation with dedup
            logger.info("DM retry: direct retries exhausted, rotating through configured paths")
            direct_interval = float(cfg['direct_interval'])

            for path_info in rotation_order:
                # Dedup: skip if this configured path matches original device path
                if self._paths_match(original_out_path, original_out_path_len,
                                     original_out_path_hash_mode, path_info):
                    logger.debug(f"DM retry: skipping path '{path_info.get('label', '')}' "
                                 f"({path_info['path_hex']}) — matches current device path")
                    continue

                try:
                    await self._change_path_async(contact, path_info['path_hex'],
                                                  path_info['hash_size'], home)
                    label = path_info.get('label', '')
                    path_desc = path_info['path_hex']
                    path_hash_size = path_info['hash_size']
                    logger.info(f"DM retry: switched to path '{label}' ({path_info['path_hex']})")
                    self._rotated.add(contact_pubkey)
                    await self._persist('dm_retry_set_path_rotated', dm_id, True, int(time.time()),
                                        home=home)
                except RetryAbandoned:
                    raise
                except Exception as e:
                    logger.warning(f"DM retry: failed to switch path: {e}")
                    continue

                for _ in range(retries_per_path):
                    attempt += 1
                    if await _retry(attempt, direct_interval):
                        await self._restore_primary_path(contact, contact_pubkey, home)
                        return

            # Phase 3: Optional FLOOD fallback (controlled by no_auto_flood)
            if not no_auto_flood:
                logger.info("DM retry: all paths exhausted, falling back to FLOOD")
                await self._reset_path(contact, home)
                path_desc = ''
                path_hash_size = 1
                for _ in range(cfg['flood_max_retries']):
                    attempt += 1
                    if await _retry(attempt, float(cfg['flood_interval'])):
                        await self._restore_primary_path(contact, contact_pubkey, home)
                        return

            # Restore primary path regardless of outcome
            await self._restore_primary_path(contact, contact_pubkey, home)

        # ── Common epilogue: mark failed, grace period for late ACKs ──
        now = int(time.time())
        closed = await self._persist('dm_retry_finish', dm_id, 'failed', now,
                                     accept_until=now + int(cfg['grace_period']),
                                     attempt=attempt + 1, max_attempts=max_attempts, home=home)
        if closed is False or dm_id in self._delivered:
            # Confirmed while the last wait was ending (ACK handler or PATH):
            # the retry is delivered, not failed.
            logger.info(f"DM retry: dm_id={dm_id} was confirmed during the last wait")
            return
        (await self._at_home(home, self._database().update_dm_delivery_info, dm_id, attempt + 1, max_attempts, ''))
        (await self._at_home(home, self._database().update_dm_delivery_status, dm_id, 'failed'))
        self._emit_retry_failed(dm_id, initial_ack, attempt + 1, max_attempts)
        logger.warning(f"DM retry exhausted ({attempt + 1} total attempts, scenario={scenario}) "
                       f"for dm_id={dm_id}")
        self._retry_tasks.pop(dm_id, None)
        self._retry_context.pop(dm_id, None)
        await asyncio.sleep(cfg['grace_period'])
        stale = [k for k, v in self._pending_acks.items() if v == dm_id]
        if stale:
            for k in stale:
                self._pending_acks.pop(k, None)
            logger.debug(f"Grace period expired, cleaned {len(stale)} pending acks for dm_id={dm_id}")

    async def _confirm_delivery(self, dm_id: int, ack_code: str, ack_event):
        """The retry task saw the ACK it was waiting for (see confirm())."""
        await self.confirm(ack_code, getattr(ack_event, 'payload', {}) or {},
                           source='wait', dm_id=dm_id)

    # -- the one confirmation (R11) -------------------------------------------

    async def on_ack(self, ack_code: str, data: dict) -> None:
        """ACK push from the device: confirm the DM it belongs to, if any."""
        await self.confirm(ack_code, data, source='ack', dm_id=self._pending_acks.get(ack_code))

    async def confirm_by_path(self, pubkey: str, data: dict) -> None:
        """PATH_UPDATE from a contact with a DM in flight: the backup confirmation.

        The firmware sends a piggybacked ACK by flood as both ACK and
        PATH_UPDATE; if the ACK was missed, the path confirms. Only the oldest
        DM in flight to this contact is confirmed.
        """
        for ack_code, dm_id in list(self._pending_acks.items()):
            if await self.confirm(ack_code, data, source='path', dm_id=dm_id,
                                  contact_pubkey=pubkey) != 'other':
                return
        if self._has_state():
            row = await self._run_db(self._database().dm_retry_oldest_open_for_contact,
                                     pubkey, int(time.time()))
            if row:
                await self.confirm(row.get('confirmed_code'), data, source='path',
                                   dm_id=row['dm_id'], contact_pubkey=pubkey)

    async def confirm(self, code: Optional[str], data: dict, *, source: str,
                      dm_id: Optional[int] = None, contact_pubkey: Optional[str] = None,
                      claimed: bool = False):
        """The one way a DM becomes delivered (audit section 2, R11).

        ``source``: 'ack' (the ACK handler), 'wait' (the retry task saw its
        own ACK), 'path' (PATH_UPDATE). The database part is one writer job:
        the acks row, the retry transition and the DM row's delivery fields,
        so whichever path comes first wins and the others change nothing.
        A late ACK after 'failed' still confirms inside the accept window.
        ``claimed``: the acks row is there already and was given to this DM.
        Returns 'confirmed', 'already', 'stored' (an ACK of no DM), or
        'other' (PATH: this DM is not to that contact).
        """
        now = int(time.time())
        events = bool(self._radio.events)
        discovered = data.get('path', '') if source == 'path' else None
        disc_hash = None
        if source == 'path':
            mode = data.get('path_hash_mode')
            if isinstance(mode, int) and mode >= 0:
                disc_hash = mode + 1
        if source == 'path':
            ack = {'route_type': 'PATH_FLOOD'}
        else:
            ack = {'snr': data.get('snr'), 'rssi': data.get('rssi'),
                   'route_type': data.get('route_type', '')}

        # Known to this process: the code is still registered (live retry, or
        # its grace period); the database window is for codes from a restart.
        in_memory = dm_id is not None
        home = self._homes.get(dm_id) if in_memory else None

        def job():
            nonlocal dm_id, in_memory
            db = self._database()
            state = self._has_state()
            if home is not None and not home.same_file(db):
                # dm_id is of another radio's file, not of this one
                if source != 'ack' or claimed:
                    return 'other', None, None
                dm_id, in_memory = None, False
            if source == 'path':
                dm = db.get_dm_by_id(dm_id)
                if not (dm and dm.get('contact_pubkey') == contact_pubkey
                        and dm.get('direction') == 'out'):
                    return 'other', None, None
            if source in ('ack', 'path') and code and not claimed and db.get_ack_for_dm(code):
                return 'already', None, None
            if dm_id is None and code and state:
                row = db.dm_retry_lookup_code(code, now)
                if row:
                    dm_id = row['dm_id']
            if dm_id is None:
                db.insert_ack(expected_ack=code, dm_id=None, **ack)
                self._stray(code)
                return 'stored', None, None

            ctx = self._retry_context.pop(dm_id, None)
            if ctx is None and state:
                row = db.get_dm_retry(dm_id)
                if row:
                    ctx = {'attempt': row['attempt'], 'max_attempts': row['max_attempts'],
                           'path': row['path'] or '', 'hash_size': row['hash_size'] or 1}
            if ctx is not None and source == 'path':
                ctx = dict(ctx, path=discovered or '',
                           hash_size=disc_hash or ctx.get('hash_size', 1))
            info = dict(attempt=ctx['attempt'], max_attempts=ctx['max_attempts'],
                        path=ctx['path'], hash_size=ctx.get('hash_size', 1)) if ctx else {}
            if state:
                done = db.dm_retry_confirm(dm_id, code, source, now, ack=ack,
                                           in_window=in_memory, **info)
            else:
                if code and not db.get_ack_for_dm(code):
                    db.insert_ack(expected_ack=code, dm_id=dm_id, **ack)
                if info:
                    db.update_dm_delivery_info(dm_id, info['attempt'], info['max_attempts'],
                                               info['path'], info['hash_size'])
                done = (db.get_dm_by_id(dm_id) or {}).get('delivery_status') != 'delivered'
                if done:
                    db.update_dm_delivery_status(dm_id, 'delivered')
            if not done:
                return 'already', None, None
            dm = db.get_dm_by_id(dm_id) if (events or not (ctx or {}).get('path')) else None
            return 'confirmed', ctx, dm

        outcome, ctx, dm = await self._run_db(job)
        if outcome in ('other', 'already'):
            return outcome

        if outcome == 'stored':
            logger.info(f"ACK received: {code}")
        elif source == 'path':
            logger.info(f"PATH delivery confirmed for dm_id={dm_id}")
        elif source == 'ack':
            logger.info(f"ACK received: {code} (dm_id={dm_id})")
        else:
            logger.info(f"DM delivery confirmed: dm_id={dm_id}, ack={code}")

        if events:
            original = (dm or {}).get('expected_ack') or code
            if source == 'path':
                payload = {'expected_ack': original, 'dm_id': dm_id, 'route_type': 'PATH_FLOOD'}
            elif source == 'ack':
                payload = {'expected_ack': original, 'dm_id': dm_id, 'snr': data.get('snr'),
                           'rssi': data.get('rssi'), 'route_type': data.get('route_type', '')}
            else:
                payload = {'expected_ack': original, 'dm_id': dm_id, 'snr': data.get('snr')}
            self._radio._publish('ack', payload)
            if ctx:
                self._radio._publish('dm_delivered_info', {
                    'dm_id': dm_id,
                    'attempt': ctx['attempt'],
                    'max_attempts': ctx['max_attempts'],
                    'path': ctx['path'],
                    'hash_size': ctx.get('hash_size', 1),
                })
        if outcome == 'stored':
            return outcome
        if dm_id in self._retry_tasks or (dm_id in self._homes and not claimed):
            self._delivered.add(dm_id)

        # A FLOOD delivery has no path yet: read it from the device shortly
        if ctx and not ctx['path'] and source in ('ack', 'path'):
            pubkey = contact_pubkey or (dm or {}).get('contact_pubkey', '')
            if pubkey:
                asyncio.ensure_future(self._radio._delayed_path_backfill(dm_id, pubkey))

        if source != 'wait':
            task = self._retry_tasks.get(dm_id)
            if task and not task.done():
                task.cancel()
                why = 'PATH confirmed' if source == 'path' else 'ACK received'
                logger.info(f"Cancelled retry task for dm_id={dm_id} ({why})")
        for k in [k for k, v in self._pending_acks.items() if v == dm_id]:
            self._pending_acks.pop(k, None)
        self._retry_tasks.pop(dm_id, None)
        if claimed and home is not None:
            self._forget_home(dm_id, home)      # there is no task that would
        return outcome
