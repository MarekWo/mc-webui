"""Channel messaging and echo correlation (stage 3, R10).

Moved verbatim from app/device_manager.py: channel send and raw resend,
received channel messages, the channel-secret cache that pkt_payload needs,
and the correlation of heard repeats (RX_LOG GRP_TXT frames) with our own
sent messages. Sending builds the echo candidates, so the two stay together.

Threads:
- send / resend / _register_pending_echo / refresh_channel_secret: request
  threads; ``_echo_lock`` is taken with no database call under it.
- _process_echo: one whole job on the database writer thread (it takes
  ``_echo_lock`` and publishes ``echo``); never the send lock.
- _on_channel_message / _load_channel_secrets: the radio loop; database work
  through ``run_db`` (the facade's writer helper, keeps its cancel rules).
- the echo checks of a sent message (T25, ``_check_*``): timer threads, so a
  resend blocks neither the loop nor the writer.

The 2.x result dicts are kept. Facade methods tests patch
(``_refresh_channel_secret``, ``set_flood_scope_key``, ``force_reconnect``)
are called through the facade.
"""
import hashlib
import json
import logging
import threading
import time
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Dict, List, Optional

from app.domain.packets import (
    GRP_TXT_TYPE_BYTE,
    _PAYLOAD_TYPE_GRP_TXT,
    _ROUTE_TYPE_TRANSPORT_DIRECT,
    _ROUTE_TYPE_TRANSPORT_FLOOD,
    _build_grp_txt_raw_packet,
    compute_pkt_payload,
    _payload_from_raw_packet,
    decode_path_len,
    pack_path_len,
)
from app.radio.commands import (
    NotConnected, RadioError, RadioRejected, RadioTimeout,
    _event_error_text, _event_failed, check, failure_kind,
)
from app.radio.raw import send_expect_ok
from app.services.base import RadioService
from app.services.sends import DatabaseSwapped, db_path, in_database

logger = logging.getLogger(__name__)

# T25 (revision 13): seconds a repeater echo is waited for after a send, and
# again after a resend. Repeaters forward a flood packet within a few seconds.
ECHO_WAIT = 15
# A message still 'waiting'/'resent' this long after its send lost its checks
# to a restart (wait + the longest delay + wait is 150 s)
ECHO_STALE_AFTER = 300


class NotResendable(Exception):
    """Not an own channel message with a stored raw packet."""


class FirmwareTooOld(Exception):
    """The radio's firmware has no CMD_SEND_RAW_PACKET."""


class ChannelMessagingService(RadioService):

    def __init__(self, radio, db, *, run_db, send_lock):
        super().__init__(radio, logger)
        self._database = db          # callable -> Database
        self._run_db = run_db        # async (fn, *a, **k): the facade's writer helper
        self._send_lock = send_lock  # shared with DeviceService.rename
        self._channel_secrets = {}   # {channel_idx: secret_hex} for pkt_payload
        self._scan_over = threading.Event()
        self._scan_over.set()
        self._writes = {}            # {channel_idx: how many writes were announced}
        self._writes_lock = threading.Lock()
        # [{'timestamp','channel_idx','msg_id','pkt_payload','expected_payloads','guess_pkt_payload'}]
        self._pending_echoes = []
        self._echo_lock = threading.Lock()
        self._echo_watch = {}        # {msg_id: generation} of the running echo checks (T25)
        self._watch_lock = threading.Lock()

    @property
    def scanning(self) -> bool:
        """The channel scan of a connection is under way."""
        return not self._scan_over.is_set()

    @scanning.setter
    def scanning(self, value: bool) -> None:
        self._scan_over.clear() if value else self._scan_over.set()

    def scan_over(self, wait: float) -> bool:
        """Wait for the end of a scan (request threads only)."""
        return self._scan_over.wait(wait)

    def note_write(self, idx: int) -> None:
        """A channel write other than the scan's: call it before the radio
        command and again before the database write. What the scan read of the
        slot before either is not stored."""
        with self._writes_lock:
            self._writes[idx] = self._writes.get(idx, 0) + 1

    async def _scan_write(self, idx: int, seen: int, fn) -> bool:
        """Run ``fn`` as a database job unless slot ``idx`` was written since
        ``seen``. Checked on the writer thread: the second note_write() comes
        before its own database write, so that one is then still to come."""
        def job():
            if self._writes.get(idx, 0) != seen:
                return False
            fn()
            return True
        return await self._run_db(job)

    async def _load_channel_secrets(self):
        self.scanning = True
        try:
            await self._scan_channels()
        finally:
            self.scanning = False

    async def _scan_channels(self):
        """Load channel secrets from device for pkt_payload computation and persist to DB."""
        # A slot is empty iff firmware returns no name for it. The returned
        # "secret" on an empty slot is not reliable — some firmwares send all
        # zeros, others send SHA256("")[:16] — so we anchor on name presence.
        EMPTY_SECRET = '0' * 32
        # Removing a channel empties its slot in place, so configured channels
        # can sit behind any number of empty slots: every slot is read. Only a
        # run of failed reads (lost replies, a dead link) ends the scan early.
        consecutive_errors = 0
        valid_channel_indices = set()
        empty_indices = {}      # slots the device itself reported as empty -> writes then
        try:
            for idx in range(self._radio._max_channels):
                seen = self._writes.get(idx, 0)
                event = None
                for _ in range(2):      # a late reply is about another slot: ask again
                    try:
                        event = await self.mc.commands.get_channel(idx)
                    except Exception:
                        event = None
                    data = getattr(event, 'payload', None) or {}
                    if _event_failed(event) or data.get('channel_idx') == idx:
                        break
                    event = None
                if _event_failed(event):
                    consecutive_errors += 1
                    if consecutive_errors >= 3:
                        logger.warning(
                            f"Channel scan stopped at slot {idx} after 3 failed reads")
                        break
                    continue
                consecutive_errors = 0

                secret = data.get('channel_secret', data.get('secret', b''))
                if isinstance(secret, bytes):
                    secret = secret.hex()
                name = data.get('channel_name', data.get('name', ''))
                if isinstance(name, str):
                    name = name.strip('\x00').strip()
                secret_valid = (
                    isinstance(secret, str)
                    and len(secret) == 32
                    and secret != EMPTY_SECRET
                )
                if name:
                    # A channel may have no secret (e.g. Public). Persisted so
                    # API endpoints can read without device calls.
                    key = secret if secret_valid else None

                    def store(idx=idx, name=name, key=key):
                        self._database().upsert_channel(idx, name, key)
                        if key:
                            self._channel_secrets[idx] = key
                    await self._scan_write(idx, seen, store)
                    valid_channel_indices.add(idx)
                else:
                    empty_indices[idx] = seen

            # Remove stale channels from DB that no longer exist on the device.
            # Only slots the device answered as empty: a slot that was not
            # read, or whose read failed, says nothing about the channel.
            if valid_channel_indices:
                db_channels = (await self._run_db(self._database().get_channels))
                for ch in db_channels:
                    idx = ch['idx']
                    if idx in empty_indices and await self._scan_write(
                            idx, empty_indices[idx],
                            lambda idx=idx: self._database().delete_channel(idx)):
                        logger.debug(f"Removed stale channel {idx} ({ch['name']}) from DB")

            logger.info(f"Cached {len(self._channel_secrets)} channel secrets")
        except Exception as e:
            logger.error(f"Failed to load channel secrets: {e}")

    def refresh_channel_secret(self, channel_idx: int) -> Optional[str]:
        """Re-read a single channel from the device and update local caches.

        Returns the current secret (hex string) for use in pkt_payload
        computation. Deleting a channel on the device shifts later indices
        down, so the boot-time _channel_secrets cache can map this idx to
        a stale or removed channel; re-querying guarantees we encrypt the
        echo-correlation candidates with the right key.
        """
        if not self._radio.is_connected:
            return self._channel_secrets.get(channel_idx)
        try:
            info = self._radio.get_channel_info(channel_idx)
        except Exception as e:
            logger.warning(f"_refresh_channel_secret({channel_idx}) failed: {e}")
            return self._channel_secrets.get(channel_idx)
        if not info:
            # get_channel_info() returns None for a timeout, a lost reply or an
            # empty payload: the read failed, which says nothing about the
            # slot. Keep the cache and the channels row (an empty slot comes
            # back as a CHANNEL_INFO without a name, never as None).
            logger.warning(f"_refresh_channel_secret({channel_idx}): no reply, "
                           f"keeping the cached secret")
            return self._channel_secrets.get(channel_idx)
        secret = info.get('secret') or ''
        name = info.get('name') or ''
        if not (isinstance(secret, str) and len(secret) == 32 and secret != '0' * 32):
            # Channel slot exists but has no usable secret (e.g. Public)
            return None
        old = self._channel_secrets.get(channel_idx)
        if old != secret:
            self._channel_secrets[channel_idx] = secret
            logger.info(f"Channel idx {channel_idx} ('{name}') secret refreshed (cache was stale)")
            try:
                if name:
                    self._database().upsert_channel(channel_idx, name, secret)
            except Exception as e:
                logger.debug(f"DB upsert for channel {channel_idx} failed: {e}")
        return secret

    async def _on_channel_message(self, event):
        """Handle incoming channel message."""
        try:
            data = getattr(event, 'payload', {})
            ts = data.get('timestamp', int(time.time()))
            raw_text = data.get('text', '')
            channel_idx = data.get('channel_idx', 0)

            # Parse sender from "SenderName: message" format
            if ':' in raw_text:
                sender, content = raw_text.split(':', 1)
                sender = sender.strip()
                content = content.strip()
            else:
                sender = 'Unknown'
                content = raw_text

            # Self-echo guard for raw resends.
            #
            # CMD_SEND_RAW_PACKET (used by /api/messages/<id>/resend) bypasses
            # firmware's sendFlood() and therefore the _tables->hasSeen()
            # self-mark. The 160-entry seen-table is RAM-only and rolls over
            # in minutes on a busy mesh, so a resend issued after the original's
            # hash got evicted comes back via repeater echo, passes hasSeen
            # ("not seen"), and is delivered to companion as RESP_CODE_CHANNEL_MSG_RECV.
            # Without this guard the user sees their own resend pop up as an
            # incoming message from themselves.
            #
            # Compute the same pkt_payload we would have stored for the original
            # send and ask the DB if we already have an own row with that hash.
            # The sender's name is not compared: a message sent before a rename
            # carries the old one, and only our own packet can match anyway.
            sender_ts = data.get('sender_timestamp')
            txt_type = data.get('txt_type', 0)
            expected_pkt_payload = None   # stored with the row (R12): its packet hash and echoes
            if sender_ts:
                try:
                    secret = self._channel_secrets.get(channel_idx)
                    if secret:
                        expected_pkt_payload = compute_pkt_payload(
                            secret, sender_ts, txt_type, raw_text
                        )
                        if (await self._run_db(self._database().has_own_channel_message_with_pkt_payload, 
                            expected_pkt_payload
                        )):
                            logger.info(
                                f"Self-echo of own ch{channel_idx} msg detected "
                                f"(sender_ts={sender_ts}) — stale resend "
                                f"firmware-loopback. Skipping insertion."
                            )
                            return
                except Exception as e:
                    # Don't let detection failures drop legitimate inbound
                    # messages — fall through to normal handling.
                    logger.debug(f"Self-echo check inconclusive: {e}")

            # Check if sender is blocked (store but don't emit)
            blocked_names = (await self._run_db(self._database().get_blocked_contact_names))
            is_blocked = sender in blocked_names

            # Recombine masked path_len + path_hash_mode (lib 2.x splits them)
            # so decode_path_len() works downstream.
            path_len_packed = pack_path_len(data)
            msg_id = (await self._run_db(self._database().insert_channel_message, 
                channel_idx=channel_idx,
                sender=sender,
                content=content,
                timestamp=ts,
                sender_timestamp=data.get('sender_timestamp'),
                snr=data.get('SNR', data.get('snr')),
                path_len=path_len_packed,
                pkt_payload=data.get('pkt_payload') or expected_pkt_payload,
                raw_json=json.dumps(data, default=str),
                txt_type=data.get('txt_type', 0) or 0,
            ))

            logger.info(f"Channel msg #{msg_id} from {sender} on ch{channel_idx}")

            if is_blocked:
                logger.debug(f"Blocked channel msg from {sender}, stored but not emitted")
                return

            if self._radio.events:
                snr = data.get('SNR', data.get('snr'))
                path_len_raw = path_len_packed
                pkt_payload = data.get('pkt_payload')

                # Decode path_len into hop_count and path_hash_size
                hop_count = None
                path_hash_size = 1
                if path_len_raw is not None:
                    hop_count, path_hash_size, _ = decode_path_len(path_len_raw)

                # Compute packet hash from pkt_payload (frontend builds URL)
                packet_hash = None
                if pkt_payload:
                    try:
                        raw = bytes([GRP_TXT_TYPE_BYTE]) + bytes.fromhex(pkt_payload)
                        packet_hash = hashlib.sha256(raw).hexdigest()[:16].upper()
                    except (ValueError, TypeError):
                        pass

                self._radio._publish('new_message', {
                    'type': 'channel',
                    'channel_idx': channel_idx,
                    'sender': sender,
                    'content': content,
                    'timestamp': ts,
                    'id': msg_id,
                    'snr': snr,
                    'path_len': path_len_raw,
                    'hop_count': hop_count,
                    'path_hash_size': path_hash_size,
                    'pkt_payload': pkt_payload,
                    'packet_hash': packet_hash,
                })
                logger.debug(f"SocketIO emitted new_message for ch{channel_idx} msg #{msg_id}")

        except Exception as e:
            logger.error(f"Error handling channel message: {e}")

    def _refresh_raw_packet_if_drifted(self, pe: dict, actual_pkt_payload: str) -> None:
        """Rebuild raw_packet when the echo's pkt_payload doesn't match our ts+0 guess.

        Called from _process_echo under _echo_lock once a sent message is
        correlated with its echo. If firmware ended up using a different
        sender_timestamp than our local clock predicted, the raw_packet stored
        at send time would resend a packet with a different hash than the
        original. We rebuild from the actual pkt_payload so resend dedupes
        cleanly at the repeaters.
        """
        guess = pe.get('guess_pkt_payload')
        if guess == actual_pkt_payload:
            return  # ts+0 guess was correct, nothing to refresh
        try:
            scope = self._database().get_channel_scope(pe['channel_idx'])
        except Exception as e:
            logger.warning(f"Failed to fetch scope for raw_packet refresh: {e}")
            return
        try:
            raw_packet = _build_grp_txt_raw_packet(
                actual_pkt_payload,
                scope_key_hex=scope['key_hex'] if scope else None,
                path_hash_size=self._radio.path_hash_size,
            )
            if raw_packet:
                self._database().update_message_raw_packet(pe['msg_id'], raw_packet)
                logger.debug(f"Refreshed raw_packet for msg #{pe['msg_id']} (clock-drift correction)")
        except Exception as e:
            logger.warning(f"Failed to refresh raw_packet for msg #{pe['msg_id']}: {e}")

    def _get_channel_hash(self, channel_idx: int) -> str:
        """Get the expected channel hash byte (hex) for a channel index."""
        import hashlib
        secret_hex = self._channel_secrets.get(channel_idx)
        if not secret_hex:
            return None
        return hashlib.sha256(bytes.fromhex(secret_hex)).digest()[0:1].hex()

    # Echo correlation windows. Exact payload matching is safe over a long
    # window (the payload is unique), and repeats do trickle in minutes late,
    # so it gets 5 min. The loose channel-hash fallback can mis-attribute a
    # foreign message on the same channel, so it keeps the original 60 s.
    _ECHO_MATCH_TTL = 300
    _ECHO_FALLBACK_TTL = 60
    _MAX_PENDING_ECHOES = 32

    def _register_pending_echo(self, msg_id: int, channel_idx: int,
                               pkt_payload: str = None,
                               expected_payloads=None,
                               guess_pkt_payload: str = None) -> None:
        """Arm echo correlation for a message we just put on air.

        Kept as a list, not a single slot: a resend (or a second send) used to
        overwrite the pending entry, so an echo arriving milliseconds later was
        filed as foreign traffic and its message stayed without a route badge.
        """
        entry = {
            'timestamp': time.time(),
            'channel_idx': channel_idx,
            'msg_id': msg_id,
            'pkt_payload': pkt_payload,
            'expected_payloads': expected_payloads or None,
            'guess_pkt_payload': guess_pkt_payload,
        }
        with self._echo_lock:
            # One entry per message — a resend refreshes its own, not a pile-up
            self._pending_echoes = [pe for pe in self._pending_echoes
                                    if pe['msg_id'] != msg_id]
            self._pending_echoes.append(entry)
            if len(self._pending_echoes) > self._MAX_PENDING_ECHOES:
                del self._pending_echoes[:-self._MAX_PENDING_ECHOES]

    def _process_echo(self, pkt_payload: str, path: str, snr: float = None,
                       hash_size: int = 1, transport_codes: str = None, rssi: int = None):
        """Classify and store an echo: sent echo or incoming echo.

        For sent messages: correlate with a pending send to get pkt_payload.
        For incoming: store as echo keyed by pkt_payload for route display.
        `transport_codes` is the packet's 4-byte region-scope stamp (hex), or
        None for an unscoped packet; stored as-is for region attribution.
        """
        with self._echo_lock:
            current_time = time.time()
            direction = 'incoming'
            matched = None
            match_stage = None  # which rule fired — recorded for support captures

            # Drop pending sends that are past any correlation window
            self._pending_echoes = [
                pe for pe in self._pending_echoes
                if current_time - pe['timestamp'] <= self._ECHO_MATCH_TTL]

            # Snapshot of what the matcher is about to work against. Only built
            # while a diagnostic capture runs: "no badge" reports hinge on why
            # an echo did *not* match, which nothing else records.
            diag = self._radio.diagnostics
            diag_on = diag is not None and diag.recording
            pending_snapshot = [
                {
                    'msg_id': pe['msg_id'],
                    'channel_idx': pe['channel_idx'],
                    'age': round(current_time - pe['timestamp'], 2),
                    'has_pkt': pe['pkt_payload'] is not None,
                    'n_expected': len(pe.get('expected_payloads') or ()),
                }
                for pe in self._pending_echoes
            ] if diag_on else None

            # 1) Another repeater echoing a send we already correlated
            for pe in self._pending_echoes:
                if pe['pkt_payload'] == pkt_payload:
                    matched = pe
                    match_stage = 'repeat'
                    break

            # 2) Exact match against the payloads pre-computed at send time
            if matched is None:
                for pe in self._pending_echoes:
                    if pe['pkt_payload'] is not None:
                        continue
                    if pkt_payload in (pe.get('expected_payloads') or ()):
                        pe['pkt_payload'] = pkt_payload
                        self._database().update_message_pkt_payload(pe['msg_id'], pkt_payload)
                        self._refresh_raw_packet_if_drifted(pe, pkt_payload)
                        logger.info(f"Echo: matched pkt_payload with sent msg #{pe['msg_id']}, path={path}")
                        matched = pe
                        match_stage = 'exact'
                        break

            # 3) Fallback: channel hash matching (no secret available)
            if matched is None:
                echo_hash = pkt_payload[:2] if pkt_payload else None
                for pe in self._pending_echoes:
                    if pe['pkt_payload'] is not None or pe.get('expected_payloads'):
                        continue
                    if current_time - pe['timestamp'] > self._ECHO_FALLBACK_TTL:
                        continue
                    expected_hash = self._get_channel_hash(pe['channel_idx'])
                    if expected_hash and echo_hash and expected_hash == echo_hash:
                        pe['pkt_payload'] = pkt_payload
                        self._database().update_message_pkt_payload(pe['msg_id'], pkt_payload)
                        self._refresh_raw_packet_if_drifted(pe, pkt_payload)
                        logger.info(f"Echo: correlated pkt_payload with sent msg #{pe['msg_id']} (channel hash fallback), path={path}")
                        matched = pe
                        match_stage = 'fallback'
                        break

            if matched is not None:
                direction = 'sent'
                # A repeater has it (T25); also a late echo after 'failed'
                if self._database().set_echo_state(matched['msg_id'], 'heard',
                                                   only_from=('waiting', 'resent', 'failed')):
                    self._unwatch(matched['msg_id'])
            elif self._pending_echoes:
                logger.debug("Echo: no pending send matches this payload — not ours")

            if diag_on:
                diag.record('echo', direction=direction, path=path, snr=snr,
                            hash_size=hash_size, codes=transport_codes,
                            pkt=pkt_payload,
                            match=match_stage,
                            msg_id=matched['msg_id'] if matched else None,
                            pending=pending_snapshot)

            # Store echo in DB
            self._database().insert_echo(
                pkt_payload=pkt_payload,
                path=path,
                snr=snr,
                direction=direction,
                hash_size=hash_size,
                transport_codes=transport_codes,
                cm_id=matched['msg_id'] if matched else None,
                rssi=rssi,
            )

            logger.debug(f"Echo ({direction}): path={path} snr={snr} hash_size={hash_size} "
                         f"codes={transport_codes} pkt={pkt_payload[:16]}...")

            # Carry msg_id when the echo was correlated to a sent message —
            # the UI uses it to force-refresh that specific badge, bypassing
            # the "already has route info, skip" guard in refreshMessagesMeta.
            correlated_msg_id = matched['msg_id'] if matched else None

            # Emit SocketIO event for real-time UI update
            if self._radio.events:
                payload = {
                    'pkt_payload': pkt_payload,
                    'path': path,
                    'snr': snr,
                    'direction': direction,
                    'hash_size': hash_size,
                }
                if correlated_msg_id is not None:
                    payload['msg_id'] = correlated_msg_id
                self._radio._publish('echo', payload)

    # -- echo checks and the automatic resend (T25) ---------------------------------

    def sweep_echo_states(self) -> int:
        """End the checks a previous process left running (writer thread)."""
        return self._database().fail_stale_echo_states(int(time.time()) - ECHO_STALE_AFTER)

    def _watch(self, msg_id: int, seconds: float, check, database) -> None:
        """Run ``check(msg_id, database)`` after ``seconds`` on a timer thread,
        unless the message's checks are started anew before (a manual resend)."""
        with self._watch_lock:
            generation = self._echo_watch.get(msg_id, 0) + 1
            self._echo_watch[msg_id] = generation

        def fire():
            with self._watch_lock:
                if self._echo_watch.get(msg_id) != generation:
                    return
            try:
                if self._database() is not database:
                    return          # the radio (and its database) changed meanwhile
                check(msg_id, database)
            except Exception as e:
                logger.warning(f"Echo check of msg #{msg_id} failed: {e}")

        self._start_timer(seconds, fire)

    @staticmethod
    def _start_timer(seconds: float, fn) -> None:
        """A daemon timer thread (tests replace this to run checks at will)."""
        timer = threading.Timer(seconds, fn)
        timer.daemon = True
        timer.start()

    def _set_echo_state(self, database, msg_id: int, state: str, only_from,
                        auto_resent: bool = False) -> bool:
        """Store the state; the web UI hears of it on Socket.IO, /api/v1
        clients through message.updated."""
        changed = database.set_echo_state(msg_id, state, only_from=only_from,
                                          auto_resent=auto_resent)
        if changed and self._radio.events:
            self._radio._publish('echo_state', {'msg_id': msg_id, 'state': state})
        return changed

    def _unwatch(self, msg_id: int) -> None:
        with self._watch_lock:
            self._echo_watch.pop(msg_id, None)

    def _check_first(self, msg_id: int, database) -> None:
        """The first window is over: heard, or resend after the delay, or failed."""
        from app.services.settings import channel_resend
        if database.echo_state_of(msg_id) != 'waiting':
            self._unwatch(msg_id)
            return
        settings = channel_resend(database)
        if settings['enabled'] and self._radio.supports_raw_resend:
            self._watch(msg_id, settings['delay'], self._check_resend, database)
            return
        self._set_echo_state(database, msg_id, 'failed', ('waiting',))
        self._unwatch(msg_id)

    def _check_resend(self, msg_id: int, database) -> None:
        """Still nothing heard after the delay: the one automatic resend."""
        if database.echo_state_of(msg_id) != 'waiting':
            self._unwatch(msg_id)
            return
        result = self.resend(msg_id, auto=True)
        if result.get('success'):
            logger.info(f"Channel msg #{msg_id}: no echo, resent automatically")
            return                  # the resend armed the second window
        logger.warning(f"Channel msg #{msg_id}: no echo, automatic resend failed: "
                       f"{result.get('error')}")
        self._set_echo_state(database, msg_id, 'failed', ('waiting',))
        self._unwatch(msg_id)

    def _check_second(self, msg_id: int, database) -> None:
        """The window after a resend is over: nothing heard means failed."""
        self._set_echo_state(database, msg_id, 'failed', ('resent',))
        self._unwatch(msg_id)

    def send_channel_message(self, channel_idx: int, text: str, expect=None) -> Dict:
        """Send a message to a channel. Returns result dict.

        Before each send, the per-channel region scope (if any) is pushed to
        the firmware via CMD_SET_FLOOD_SCOPE_KEY. The scope-set + send pair is
        serialised under _send_lock so two Flask threads can't swap each
        other's send_scope at an await boundary. Channels without a mapping
        get an all-zero key so a previously-set scope doesn't leak across
        channels (firmware's send_scope is sticky until overwritten).

        A failure carries ``error_kind`` as send_dm() does (R16): 'not_connected',
        'timeout' (the message may still have gone out), 'device' (the radio
        refused the scope or the message), 'exception'; ``not_sent`` with a
        failure of the scope, which comes before the message.

        ``expect`` (/api/v1, app/services/sends.py Expected): what the request
        saw when it came in. It is checked last thing before the packet
        command ('radio_changed', nothing sent), and the failures are told
        apart more finely; without it the 2.x answers are as they were.
        """
        if not self._radio.is_connected:
            return {'success': False, 'error_kind': 'not_connected',
                    'error': 'Device not connected'}

        # Look up scope outside the lock — DB is thread-safe and fast.
        try:
            scope = self._database().get_channel_scope(channel_idx)
        except Exception as e:
            logger.warning(f"get_channel_scope({channel_idx}) failed: {e}")
            scope = None

        try:
            with self._send_lock:
                scope_res = self._radio.set_flood_scope_key(scope['key_hex'] if scope else None)
                # Degraded long-lived TCP: set_flood_scope_key can time out while
                # other commands still work. Force one in-place reconnect and
                # retry the scope+send pair before surfacing an error.
                if not scope_res.get('success') and scope_res.get('timed_out'):
                    logger.warning(
                        "set_flood_scope_key timed out — forcing reconnect and retrying send"
                    )
                    if self._radio.force_reconnect():
                        scope_res = self._radio.set_flood_scope_key(scope['key_hex'] if scope else None)
                if not scope_res.get('success'):
                    scope_name = scope['name'] if scope else 'none'
                    kind = 'timeout' if scope_res.get('timed_out') else 'device'
                    if expect is not None and scope_res.get('not_connected'):
                        kind = 'not_connected'
                    return {
                        'success': False,
                        'error_kind': kind,
                        'not_sent': True,       # the scope comes before the message
                        'error': f"Could not set region scope ({scope_name}): {scope_res.get('error')}",
                    }
                mc = self.mc
                if expect is not None:
                    refused = expect.refusal(self._radio, mc, self._database(), channel_idx)
                    if refused:
                        return refused
                database = self._database()
                path = expect.db_path if expect is not None else db_path(database)
                # The packet's own timestamp, so the snapshot and the echo
                # candidates below are of the packet that goes on air.
                ts = int(time.time())
                try:
                    event = self._radio.execute(
                        mc.commands.send_chan_msg(channel_idx, text, timestamp=ts))
                except NotConnected as e:
                    if expect is None:
                        raise
                    return {'success': False, 'error_kind': 'not_connected', 'error': str(e)}
                except FuturesTimeoutError:
                    # The bridge gave up waiting; the coroutine may still send.
                    logger.error(f"send_chan_msg on channel {channel_idx} timed out")
                    return {'success': False, 'timed_out': True, 'error_kind': 'timeout',
                            'error': 'No reply from the device (timeout); '
                                     'the message may still have gone out'}
                # The name the firmware just put in front of the text. A rename
                # waits for this lock, so it cannot change before it is read.
                sender = self._radio.device_name

                # An ERROR reply means the firmware did not take the message (or
                # never answered). Storing it would show a send that did not happen.
                try:
                    check(event)
                except RadioError as e:
                    reason = str(e)
                    logger.error(f"send_chan_msg on channel {channel_idx} failed: {reason}")
                    kind = 'timeout' if isinstance(e, RadioTimeout) else 'device'
                    if expect is not None:
                        kind = failure_kind(event)
                    return {'success': False, 'error_kind': kind,
                            'error': f'Device did not accept the message: {reason}'}

                # Stored while the lock is held: whatever empties or refills
                # the slot (it takes the lock too) comes before the packet or
                # after its row. The writer thread never takes the lock.
                try:
                    msg_id = in_database(
                        database, path, database.insert_channel_message,
                        channel_idx=channel_idx,
                        sender=sender,
                        content=text,
                        timestamp=ts,
                        is_own=True,
                        pkt_payload=getattr(event, 'payload', {}).get('pkt_payload')
                        if event else None,
                        echo_state='waiting',
                    )
                except DatabaseSwapped as e:
                    # On air, but its database is not open any more
                    logger.error(f"Message on channel {channel_idx} not stored: {e}")
                    return {'success': False, 'timed_out': True, 'error_kind': 'timeout',
                            'error': 'The radio was swapped while it was sending; '
                                     'the message may have gone out'}

            # Pre-compute expected pkt_payloads for echo correlation.
            # ts is the packet's own timestamp; ±3 s stays as a margin.
            # Refresh channel secret from the device first: deleting a channel
            # shifts subsequent indices down, so the cache loaded at startup
            # may map this idx to a different (or removed) channel.
            secret = self._radio._refresh_channel_secret(channel_idx)
            expected_payloads = set()
            guess_pkt_payload = None
            if secret and sender:
                full_text = f"{sender}: {text}"
                for dt in range(-3, 4):
                    try:
                        candidate = compute_pkt_payload(secret, ts + dt, 0, full_text)
                        expected_payloads.add(candidate)
                        if dt == 0:
                            guess_pkt_payload = candidate
                    except Exception:
                        pass

            # Capture raw_packet for raw resend. We use the ts+0 guess up front;
            # if echo correlation later matches a different ±dt candidate, the
            # _process_echo path rebuilds raw_packet from the actual pkt_payload.
            raw_packet = None
            if guess_pkt_payload:
                try:
                    raw_packet = _build_grp_txt_raw_packet(
                        guess_pkt_payload,
                        scope_key_hex=scope['key_hex'] if scope else None,
                        path_hash_size=self._radio.path_hash_size,
                    )
                    if raw_packet:
                        in_database(database, path, database.update_message_raw_packet,
                                    msg_id, raw_packet)
                except Exception as e:
                    logger.warning(f"Failed to build raw_packet for msg #{msg_id}: {e}")

            # Register for echo correlation
            self._register_pending_echo(
                msg_id=msg_id,
                channel_idx=channel_idx,
                expected_payloads=expected_payloads or None,
                guess_pkt_payload=guess_pkt_payload,
            )

            # Wait for a repeater to echo it (T25)
            self._watch(msg_id, ECHO_WAIT, self._check_first, database)

            # What we put on air and what we therefore expect to overhear —
            # the other half of every echo question in a support capture.
            diag = self._radio.diagnostics
            if diag is not None and diag.recording:
                diag.record('send', msg_id=msg_id, channel_idx=channel_idx, ts=ts,
                            sender=sender, text=text,
                            scope=scope['name'] if scope else None,
                            has_secret=bool(secret),
                            guess=guess_pkt_payload,
                            expected=sorted(expected_payloads) if expected_payloads else [],
                            raw_packet=raw_packet)

            # Emit SocketIO event so sender's UI updates immediately
            if self._radio.events:
                self._radio._publish('new_message', {
                    'type': 'channel',
                    'channel_idx': channel_idx,
                    'sender': sender,
                    'content': text,
                    'timestamp': ts,
                    'is_own': True,
                    'id': msg_id,
                })

            return {'success': True, 'message': 'Message sent', 'id': msg_id, 'timestamp': ts}

        except Exception as e:
            logger.error(f"Failed to send channel message: {e}")
            return {'success': False, 'error_kind': 'exception', 'error': str(e)}

    def resend_channel_message(self, msg_id: int) -> Dict:
        """``resend`` in the 2.x shape: without the typed failure."""
        result = self.resend(msg_id)
        result.pop('error_kind', None)
        return result

    def resend(self, msg_id: int, expect=None, auto: bool = False) -> Dict:
        """Re-broadcast an own channel message verbatim so repeaters can dedupe.

        Looks up channel_messages.raw_packet (captured at send time, refreshed
        from echo correlation when clock drift is detected) and pushes the
        full wire bytes through CMD_SEND_RAW_PACKET. Repeaters that already
        forwarded the original packet ignore it via Mesh::hasSeen; repeaters
        that missed it can now pick it up — so the only new echoes we see are
        from previously-unreached nodes.

        A failure carries ``error_kind``: 'not_connected', 'firmware',
        'not_found', 'not_resendable' (not ours, no usable snapshot), 'device'
        (refused), 'radio_changed' (``expect``, as in send_channel_message) --
        or 'timeout' / 'exception', after which the packet may be on air.
        Runs under _send_lock: a radio whose send is waiting out a reconnect
        takes no other packet meanwhile.

        A message not heard yet (or failed) is checked again (T25): 'resent',
        then 'failed' unless an echo comes. ``auto``: the server's own resend.
        """
        if not self._radio.is_connected:
            return {'success': False, 'error_kind': 'not_connected',
                    'error': 'Device not connected'}
        if not self._radio.supports_raw_resend:
            return {'success': False, 'error_kind': 'firmware',
                    'error': f'Firmware too old for raw resend (need ≥1.16, '
                             f'device reports fw_ver_code={self._radio._fw_ver_code})'}

        with self._send_lock:
            return self._resend_locked(msg_id, expect, auto)

    def _resend_locked(self, msg_id: int, expect, auto: bool = False) -> Dict:
        msg = self._database().get_channel_message_by_id(msg_id)
        if not msg:
            return {'success': False, 'error_kind': 'not_found',
                    'error': f'Message #{msg_id} not found'}
        if not msg.get('is_own'):
            return {'success': False, 'error_kind': 'not_resendable',
                    'error': 'Can only resend own messages'}
        raw_packet_hex = msg.get('raw_packet')
        if not raw_packet_hex:
            return {'success': False, 'error_kind': 'not_resendable',
                    'error': 'Message has no raw_packet snapshot (likely sent before this feature was deployed)'}

        try:
            raw_packet = bytes.fromhex(raw_packet_hex)
        except (ValueError, TypeError) as e:
            return {'success': False, 'error_kind': 'not_resendable',
                    'error': f'Corrupt raw_packet: {e}'}

        cmd_frame = bytes([self._radio._CMD_SEND_RAW_PACKET, 0]) + raw_packet  # priority 0
        try:
            mc = self.mc
            if expect is not None:
                refused = expect.refusal(self._radio, mc, self._database())
                if refused:
                    return refused
            try:
                event = self._radio.execute(send_expect_ok(mc, cmd_frame))
            except NotConnected as e:
                if expect is None:
                    raise
                return {'success': False, 'error_kind': 'not_connected', 'error': str(e)}
            if event is None:
                return {'success': False, 'error_kind': 'timeout',
                        'error': 'No response from device'}
            if _event_failed(event):
                logger.warning(f"Resend msg #{msg_id} failed: payload={getattr(event, 'payload', None)}")
                return {'success': False,
                        'error_kind': failure_kind(event),
                        'error': f'Device rejected resend: {_event_error_text(event)}'}
            logger.info(f"Resent channel msg #{msg_id} via CMD_SEND_RAW_PACKET ({len(raw_packet)} bytes)")

            # Re-arm echo correlation so incoming echoes for this packet hash
            # get classified as 'sent' and carry msg_id in the SocketIO emit —
            # that's what tells the UI to extend the repeater list on the
            # existing badge instead of skipping it.
            # When the message never caught its own echo it has no stored
            # payload, and that is exactly the case a resend should repair:
            # the bytes we just put back on air carry it, so recover it from
            # the snapshot and let the match write it onto the message row.
            stored_pkt_payload = msg.get('pkt_payload')
            expected = stored_pkt_payload or _payload_from_raw_packet(raw_packet)
            if expected:
                self._register_pending_echo(
                    msg_id=msg_id,
                    channel_idx=msg.get('channel_idx', 0),
                    pkt_payload=stored_pkt_payload,
                    expected_payloads={expected},
                    guess_pkt_payload=expected,
                )

            database = self._database()
            if self._set_echo_state(database, msg_id, 'resent', ('waiting', 'resent', 'failed'),
                                    auto_resent=auto):
                self._watch(msg_id, ECHO_WAIT, self._check_second, database)

            return {'success': True, 'message': 'Resent', 'id': msg_id, 'bytes': len(raw_packet)}
        except FuturesTimeoutError as e:
            # The bridge gave up waiting; the coroutine may still send.
            logger.error(f"resend_channel_message #{msg_id} timed out")
            return {'success': False, 'error_kind': 'timeout', 'error': str(e)}
        except Exception as e:
            logger.error(f"resend_channel_message #{msg_id} failed: {e}")
            return {'success': False, 'error_kind': 'exception', 'error': str(e)}
