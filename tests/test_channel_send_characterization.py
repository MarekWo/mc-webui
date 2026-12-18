"""
Characterization of channel send, resend and echo arming (v3 stage 2, audit T8).

Freezes what ``DeviceManager.send_channel_message`` and
``resend_channel_message`` do today on a real, connected ``DeviceManager``
over the shared fake radio (``device`` fixture, tests/fakes.py):

- the commands the firmware gets, in order and with their exact arguments
  (scope key, then the send, then the per-send channel re-read);
- the stored ``channel_messages`` row, the ``raw_packet`` snapshot;
- the pending echo entry armed for correlation;
- the Socket.IO emits;
- every failure reply: not connected, scope set refused / lost / raising,
  send refused / lost / raising, the channel re-read failing;
- an echo heard back through the real ``RX_LOG_DATA`` handler.

Bugs are pinned as they are. D3 (ERROR replies read as success) is already
fixed in this tree (7aef9be), so the failure tests pin the fixed behaviour.
What the audit still calls wrong is marked ``pinned_bug``; fragilities that
only the raw sweep notes describe are characterized unmarked and say so.

Builds on tests/test_device_errors.py (stubbed ``execute``) and
tests/test_echo_correlation.py (``_process_echo`` on a fake DB) without
repeating them: here everything goes through the real ``execute()`` bridge,
the real database and the real dispatcher.
"""

import hashlib

import pytest

pytest.importorskip('meshcore', reason='the fake radio is built on meshcore events')

from meshcore.events import Event, EventType  # noqa: E402

from app.device_manager import (  # noqa: E402
    _build_grp_txt_raw_packet,
    compute_pkt_payload,
)
from app.domain.regions import (  # noqa: E402
    PAYLOAD_TYPE_GRP_TXT,
    calc_transport_code,
    derive_scope_key_hex,
)
from tests.fakes import LOST, OK, REFUSED, Call, FakeClock, ok  # noqa: E402

pytestmark = [pytest.mark.characterization]

IDX = 4
CHANNEL = '#mcwebui'
SECRET = hashlib.sha256(CHANNEL.encode()).digest()[:16].hex()
OTHER_SECRET = hashlib.sha256(b'#somewhere-else').digest()[:16].hex()
TS = int(FakeClock.START)
NAME = 'MarWoj'
ZERO_KEY = b'\x00' * 16


# ----------------------------------------------------------------------------
# Helpers (candidates for tests/fakes.py, see the report)
# ----------------------------------------------------------------------------

def channel_info(idx, name, secret_hex=None):
    """A CHANNEL_INFO reply shaped as meshcore's reader builds it."""
    secret = bytes.fromhex(secret_hex) if secret_hex else b'\x00' * 16
    return Event(EventType.CHANNEL_INFO, {
        'channel_idx': idx, 'channel_name': name, 'channel_secret': secret,
        'channel_hash': hashlib.sha256(secret).hexdigest()[:2],
    })


def serve_channels(device, slots):
    """Answer every get_channel(idx) from ``slots`` {idx: (name, secret_hex)};
    unknown slots come back empty, as the firmware reports them."""
    def reply(call):
        idx = call.args[0]
        name, secret = slots.get(idx, ('', None))
        return channel_info(idx, name, secret)
    device.commands.default('get_channel', reply)


def rx_log(raw_hex, snr=6.25, rssi=-97):
    """An RX_LOG_DATA push as meshcore's reader builds it (lowercase hex)."""
    raw_hex = raw_hex.lower()
    return Event(EventType.RX_LOG_DATA, {
        'snr': snr, 'rssi': rssi, 'payload': raw_hex,
        'payload_length': len(raw_hex) // 2,
    })


def heard(raw_packet_hex, hops='ab'):
    """The snapshot as a repeater relays it: one 1-byte hop appended.

    Only for snapshots with a 1-byte path hash and no path yet.
    """
    raw = bytes.fromhex(raw_packet_hex)
    head = 5 if (raw[0] & 0x03) in (0, 3) else 1
    hop_bytes = bytes.fromhex(hops)
    return (raw[:head] + bytes([len(hop_bytes)]) + hop_bytes + raw[head + 1:]).hex()


def candidates(ts, text, secret=SECRET, sender=NAME):
    return {compute_pkt_payload(secret, ts + dt, 0, f'{sender}: {text}')
            for dt in range(-3, 4)}


def payload(ts, text, secret=SECRET, sender=NAME):
    return compute_pkt_payload(secret, ts, 0, f'{sender}: {text}')


def own_rows(db):
    return db.get_channel_messages(limit=1000)


def echo_rows(db, pkt_payload):
    return db.get_echoes_for_message(pkt_payload)


@pytest.fixture
def radio(device):
    """The device harness with #mcwebui in slot 4 and its secret cached."""
    serve_channels(device, {IDX: (CHANNEL, SECRET)})
    device.dm._channel_secrets[IDX] = SECRET
    return device


@pytest.fixture
def pl_scope(db):
    """Region 'pl' mapped to channel 4; returns its key hex."""
    key = derive_scope_key_hex('pl')
    db.set_channel_scope(IDX, db.create_region('pl', key))
    return key


# ============================================================================
# Happy path
# ============================================================================

class TestSendUnscoped:
    def test_commands_in_order_with_exact_arguments(self, radio):
        radio.dm.send_channel_message(IDX, 'hello')

        # No sender prefix: the firmware prepends the node name itself. The
        # timestamp is ours, so the snapshot is of the packet on air.
        assert radio.commands.calls == [
            Call('set_flood_scope', (ZERO_KEY,), {}),
            Call('send_chan_msg', (IDX, 'hello'), {'timestamp': TS}),
            Call('get_channel', (IDX,), {}),
        ]

    def test_result(self, radio):
        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result == {'success': True, 'message': 'Message sent',
                          'id': result['id'], 'timestamp': TS}
        assert isinstance(result['id'], int)

    def test_stored_row(self, radio, db):
        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']

        row = db.get_channel_message_by_id(msg_id)
        guess = payload(TS, 'hello')
        assert {k: row[k] for k in (
            'channel_idx', 'sender', 'content', 'timestamp', 'sender_timestamp',
            'is_own', 'txt_type', 'snr', 'path_len', 'pkt_payload', 'raw_packet',
            'raw_json')} == {
            'channel_idx': IDX, 'sender': NAME, 'content': 'hello',
            'timestamp': TS,
            # own rows never get a sender_timestamp, so the API cannot
            # recompute their packet hash until an echo stores pkt_payload
            'sender_timestamp': None,
            'is_own': 1, 'txt_type': 0, 'snr': None, 'path_len': None,
            'pkt_payload': None,
            'raw_packet': '1500' + guess,   # FLOOD GRP_TXT, path_len 0, 1-byte hashes
            'raw_json': None,
        }

    def test_echo_entry_armed(self, radio):
        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']

        assert radio.dm._pending_echoes == [{
            'timestamp': FakeClock.START,
            'channel_idx': IDX,
            'msg_id': msg_id,
            'pkt_payload': None,
            # host clock ±3 s, text "<name>: <text>", txt_type 0, attempt 0
            'expected_payloads': candidates(TS, 'hello'),
            'guess_pkt_payload': payload(TS, 'hello'),
        }]

    def test_emits_one_new_message(self, radio):
        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']

        assert [(e.event, e.data, e.namespace, e.kwargs)
                for e in radio.socketio.emits] == [
            ('new_message', {
                'type': 'channel', 'channel_idx': IDX, 'sender': NAME,
                'content': 'hello', 'timestamp': TS, 'is_own': True, 'id': msg_id,
            }, '/chat', {}),
        ]

    def test_unchanged_secret_is_not_written_back(self, radio, db):
        radio.dm.send_channel_message(IDX, 'hello')

        assert db.get_channels() == []
        assert radio.dm._channel_secrets == {IDX: SECRET}

    def test_stale_cached_secret_is_replaced_from_the_device(self, radio, db):
        """Deleting a channel shifts later slots down, so the boot-time cache
        can hold another channel's key for this index."""
        radio.dm._channel_secrets[IDX] = OTHER_SECRET

        radio.dm.send_channel_message(IDX, 'hello')

        assert radio.dm._channel_secrets[IDX] == SECRET
        assert [(c['idx'], c['name'], c['secret']) for c in db.get_channels()] == [
            (IDX, CHANNEL, SECRET)]
        assert radio.dm._pending_echoes[0]['expected_payloads'] == candidates(TS, 'hello')

    def test_sender_is_the_current_device_name(self, radio, db):
        radio.dm._device_name = 'Renamed'

        msg_id = radio.dm.send_channel_message(IDX, 'hi')['id']

        assert db.get_channel_message_by_id(msg_id)['sender'] == 'Renamed'
        assert radio.dm._pending_echoes[0]['guess_pkt_payload'] == payload(
            TS, 'hi', sender='Renamed')

    def test_pkt_payload_from_the_send_reply_is_stored(self, radio, db):
        """Dead read in practice (meshcore's OK carries no pkt_payload; raw
        notes, section 6 item 8), but a reply that had one would be stored."""
        radio.commands.reply('send_chan_msg', ok({'pkt_payload': 'feedface'}))

        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']

        assert db.get_channel_message_by_id(msg_id)['pkt_payload'] == 'feedface'


class TestSendScoped:
    def test_scope_key_is_sent_before_the_message(self, radio, pl_scope):
        radio.dm.send_channel_message(IDX, 'hello')

        assert radio.commands.calls[:2] == [
            Call('set_flood_scope', (bytes.fromhex(pl_scope),), {}),
            Call('send_chan_msg', (IDX, 'hello'), {'timestamp': TS}),
        ]

    def test_raw_packet_is_transport_flood_with_the_region_stamp(self, radio, db, pl_scope):
        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']

        raw = db.get_channel_message_by_id(msg_id)['raw_packet']
        guess = payload(TS, 'hello')
        code = calc_transport_code(bytes.fromhex(pl_scope), PAYLOAD_TYPE_GRP_TXT,
                                   bytes.fromhex(guess)).hex()
        assert raw == '14' + code + '0000' + '00' + guess

    def test_other_channels_keep_the_zero_key(self, radio, pl_scope):
        serve_channels(radio, {IDX: (CHANNEL, SECRET), 2: ('#other', OTHER_SECRET)})

        radio.dm.send_channel_message(2, 'unscoped')

        assert radio.commands.called('set_flood_scope')[0].args == (ZERO_KEY,)

    def test_failing_scope_lookup_sends_unscoped(self, radio, db, monkeypatch):
        def broken(idx):
            raise RuntimeError('db locked')
        monkeypatch.setattr(db, 'get_channel_scope', broken)

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result['success'] is True
        assert radio.commands.called('set_flood_scope')[0].args == (ZERO_KEY,)

    def test_path_hash_mode_sets_the_snapshot_path_len_byte(self, radio, db):
        radio.dm._path_hash_mode = 2   # 3-byte hop hashes

        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']

        assert db.get_channel_message_by_id(msg_id)['raw_packet'][:4] == '1580'


# ============================================================================
# _send_lock
# ============================================================================

class TestSendLock:
    def test_held_across_scope_and_send_not_the_reread(self, radio):
        dm = radio.dm
        held = {}

        def watch(name, reply):
            def fn(call):
                held[name] = dm._send_lock.locked()
                return reply(call) if callable(reply) else reply
            return fn
        radio.commands.default('set_flood_scope', watch('set_flood_scope', OK))
        radio.commands.default('send_chan_msg', watch('send_chan_msg', OK))
        radio.commands.default('get_channel', watch(
            'get_channel', lambda call: channel_info(IDX, CHANNEL, SECRET)))

        dm.send_channel_message(IDX, 'hello')

        assert held == {'set_flood_scope': True, 'send_chan_msg': True,
                        'get_channel': False}
        assert not dm._send_lock.locked()

    @pytest.mark.parametrize('command, reply', [
        ('set_flood_scope', RuntimeError('boom')),
        ('send_chan_msg', RuntimeError('boom')),
        ('send_chan_msg', LOST),
        ('get_channel', RuntimeError('boom')),
    ])
    def test_released_after_failures(self, radio, command, reply):
        radio.commands.reply(command, reply)

        radio.dm.send_channel_message(IDX, 'hello')

        assert not radio.dm._send_lock.locked()


# ============================================================================
# Not connected
# ============================================================================

class TestNotConnected:
    @pytest.mark.parametrize('state', ['flag', 'no_mc'])
    def test_nothing_happens(self, radio, db, state):
        if state == 'flag':
            radio.dm._connected = False
        else:
            radio.dm.mc = None

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result == {'success': False, 'error_kind': 'not_connected',
                          'error': 'Device not connected'}
        assert radio.commands.calls == []
        assert own_rows(db) == []
        assert radio.socketio.emits == []
        assert radio.dm._pending_echoes == []


# ============================================================================
# Scope set failures
# ============================================================================

def assert_nothing_sent(radio, db):
    assert 'send_chan_msg' not in radio.commands.names()
    assert own_rows(db) == []
    assert radio.socketio.emits == []
    assert radio.dm._pending_echoes == []


class TestScopeFailures:
    def test_refused_scope_blocks_the_send(self, radio, db, pl_scope):
        radio.commands.reply('set_flood_scope', REFUSED)

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result == {'success': False, 'not_sent': True, 'error_kind': 'device', 'error': (
            'Could not set region scope (pl): '
            'Device refused the region scope: ERR_CODE_NOT_FOUND')}
        assert radio.commands.names() == ['set_flood_scope']
        assert_nothing_sent(radio, db)

    def test_refused_clear_still_sends(self, radio, db):
        """Firmware without scope support refuses the zero key; unscoped
        channels must keep working there."""
        radio.commands.reply('set_flood_scope', REFUSED)

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result['success'] is True
        assert radio.commands.names() == ['set_flood_scope', 'send_chan_msg', 'get_channel']

    def test_bad_key_length_never_reaches_the_device(self, radio, db, monkeypatch):
        monkeypatch.setattr(db, 'get_channel_scope',
                            lambda idx: {'name': 'bad', 'key_hex': 'abcd'})

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result == {'success': False, 'not_sent': True, 'error_kind': 'device', 'error': (
            'Could not set region scope (bad): '
            'Scope key must be 16 bytes (32 hex chars)')}
        assert radio.commands.calls == []

    def test_raising_scope_set_is_not_retried(self, radio, db):
        reconnects = []
        radio.dm.force_reconnect = lambda: reconnects.append(1) or True
        radio.commands.reply('set_flood_scope', RuntimeError('serial write failed'))

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result == {'success': False, 'not_sent': True, 'error_kind': 'device',
                          'error': 'Could not set region scope (none): serial write failed'}
        assert reconnects == []
        assert radio.commands.names() == ['set_flood_scope']
        assert_nothing_sent(radio, db)

    @pytest.mark.parametrize('lost', [LOST, TimeoutError()], ids=['lost', 'timeout'])
    def test_lost_scope_reply_without_reconnect(self, radio, db, lost):
        reconnects = []
        radio.dm.force_reconnect = lambda: reconnects.append(1) or False
        radio.commands.reply('set_flood_scope', lost)

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result == {'success': False, 'not_sent': True, 'error_kind': 'timeout', 'error': (
            'Could not set region scope (none): Device not responding (timeout)')}
        assert reconnects == [1]
        assert radio.commands.names() == ['set_flood_scope']
        assert_nothing_sent(radio, db)

    @pytest.mark.parametrize('lost', [LOST, TimeoutError()], ids=['lost', 'timeout'])
    def test_lost_scope_reply_retries_once_through_the_real_force_reconnect(
            self, radio, db, lost):
        """The real force_reconnect inside its cooldown: it does not touch the
        connection and reports "still connected", so the pair is retried."""
        radio.dm._last_force_reconnect_at = radio.clock.now
        radio.commands.reply('set_flood_scope', lost, OK)

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result['success'] is True
        assert radio.commands.names() == [
            'set_flood_scope', 'set_flood_scope', 'send_chan_msg', 'get_channel']
        assert len(own_rows(db)) == 1

    def test_second_lost_reply_gives_up(self, radio, db):
        radio.dm._last_force_reconnect_at = radio.clock.now
        radio.commands.reply('set_flood_scope', LOST, LOST)

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result == {'success': False, 'not_sent': True, 'error_kind': 'timeout', 'error': (
            'Could not set region scope (none): Device not responding (timeout)')}
        assert radio.commands.names() == ['set_flood_scope', 'set_flood_scope']
        assert_nothing_sent(radio, db)


# ============================================================================
# Send failures
# ============================================================================

class TestSendFailures:
    @pytest.mark.parametrize('reply, reason, kind', [
        (LOST, 'no_event_received', 'timeout'),
        (REFUSED, 'ERR_CODE_NOT_FOUND', 'device'),
        (Event(EventType.ERROR, {'error_code': 6}), 'error_code=6', 'device'),
        (None, 'no reply', 'timeout'),
    ], ids=['lost', 'refused', 'bare_code', 'none'])
    def test_failed_reply(self, radio, db, reply, reason, kind):
        radio.commands.reply('send_chan_msg', reply)

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result == {'success': False, 'error_kind': kind,
                          'error': f'Device did not accept the message: {reason}'}
        # no channel re-read after a failed send
        assert radio.commands.names() == ['set_flood_scope', 'send_chan_msg']
        assert_nothing_sent_after_send(radio, db)

    def test_raising_send(self, radio, db):
        radio.commands.reply('send_chan_msg', RuntimeError('serial gone'))

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result == {'success': False, 'error_kind': 'exception', 'error': 'serial gone'}
        assert_nothing_sent_after_send(radio, db)

    def test_timed_out_send_names_the_timeout(self, radio, db):
        """Was pinned_bug new-send-timeout-empty-error ({'error': ''}); fixed in R10.
        The coroutine may still run on the loop, so the text says the message
        may have gone out. Nothing is stored, as before."""
        radio.commands.reply('send_chan_msg', TimeoutError())

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result == {'success': False, 'timed_out': True, 'error_kind': 'timeout',
                          'error': 'No reply from the device (timeout); '
                                   'the message may still have gone out'}
        assert_nothing_sent_after_send(radio, db)


def assert_nothing_sent_after_send(radio, db):
    assert own_rows(db) == []
    assert radio.socketio.emits == []
    assert radio.dm._pending_echoes == []
    assert not radio.dm._send_lock.locked()


# ============================================================================
# Channel re-read after the send (_refresh_channel_secret)
# ============================================================================

class TestChannelRereadFailures:
    """The message is on air and stored in every case; what changes is
    whether echo candidates and a resend snapshot exist."""

    @pytest.mark.parametrize('reply', [TimeoutError(), None, OK],
                             ids=['timeout', 'none', 'empty_ok'])
    def test_unanswered_reread_keeps_the_channel(self, radio, db, reply):
        """get_channel_info() returns None for an exception, a None reply or
        an empty payload. That is a failed read, not an empty slot: the cached
        secret and the channels row stay, and the message gets echo candidates
        and a raw_packet from the cached secret. Was pinned as
        new-reread-failure-deletes-channel; fixed on dev in 904941d."""
        db.upsert_channel(IDX, CHANNEL, SECRET)
        radio.commands.reply('get_channel', reply)

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result['success'] is True
        assert radio.dm._channel_secrets == {IDX: SECRET}
        assert len(db.get_channels()) == 1
        row = db.get_channel_message_by_id(result['id'])
        assert row['raw_packet'] is not None
        assert radio.dm._pending_echoes[0]['expected_payloads']
        assert radio.dm._pending_echoes[0]['guess_pkt_payload'] == payload(TS, 'hello')

    @pytest.mark.parametrize('reply', [LOST, REFUSED], ids=['lost', 'refused'])
    def test_error_reread_falls_back_to_the_cached_secret(self, radio, db, reply):
        """Was pinned_bug audit-10.2-error-reread-as-no-secret: an ERROR from
        the get_channel re-read was read as "no usable secret", so the message
        got no echo candidates and no raw_packet. Since R3 get_channel_info()
        runs the reply through check() and an ERROR is a failed read: the
        cached secret is used, exactly as for a timeout."""
        db.upsert_channel(IDX, CHANNEL, SECRET)
        radio.commands.reply('get_channel', reply)

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result['success'] is True
        assert radio.dm._channel_secrets == {IDX: SECRET}   # cache kept
        assert len(db.get_channels()) == 1                  # row kept
        assert db.get_channel_message_by_id(result['id'])['raw_packet'] is not None
        entry = radio.dm._pending_echoes[0]
        assert entry['expected_payloads']
        assert entry['guess_pkt_payload'] == payload(TS, 'hello')

    def test_no_candidates_fall_back_to_the_cached_channel_hash(self, radio, db):
        """A lost re-read leaves the cached secret in place; the echo is matched
        against it. (Before R3 this ran without candidates, through the loose
        stage-3 match; it now gets candidates from the cached secret.)"""
        radio.commands.reply('get_channel', LOST)
        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']
        on_air = payload(TS, 'hello')
        radio.socketio.clear()

        radio.receive(rx_log(heard('1500' + on_air)))

        assert db.get_channel_message_by_id(msg_id)['pkt_payload'] == on_air
        assert [e['direction'] for e in echo_rows(db, on_air)] == ['sent']

    def test_zero_secret_gives_no_candidates_and_keeps_the_cache(self, radio, db):
        serve_channels(radio, {IDX: (CHANNEL, None)})   # slot with an all-zero key

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert radio.dm._channel_secrets == {IDX: SECRET}
        assert radio.dm._pending_echoes[0]['expected_payloads'] is None
        assert db.get_channel_message_by_id(result['id'])['raw_packet'] is None

    @pytest.mark.pinned_bug('new-empty-slot-keeps-stale-secret')
    def test_empty_slot_keeps_cache_and_row_but_loses_candidates(self, radio, db):
        """An empty slot comes back as a CHANNEL_INFO with no name and a zero
        key. That is a non-empty dict, so it is *not* the "slot is empty"
        branch: cache and row survive, only the candidates are lost."""
        db.upsert_channel(IDX, CHANNEL, SECRET)
        serve_channels(radio, {})

        radio.dm.send_channel_message(IDX, 'hello')

        assert radio.dm._channel_secrets == {IDX: SECRET}
        assert len(db.get_channels()) == 1
        assert radio.dm._pending_echoes[0]['expected_payloads'] is None


# ============================================================================
# Echo heard back (end to end through RX_LOG_DATA)
# ============================================================================

class TestEchoEndToEnd:
    def test_first_echo_correlates_the_message(self, radio, db):
        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']
        raw = db.get_channel_message_by_id(msg_id)['raw_packet']
        guess = payload(TS, 'hello')
        radio.socketio.clear()

        radio.receive(rx_log(heard(raw, 'ab'), snr=6.25))

        row = db.get_channel_message_by_id(msg_id)
        assert row['pkt_payload'] == guess
        assert row['raw_packet'] == raw     # ts+0 guess was right: no rebuild
        assert radio.dm._pending_echoes[0]['pkt_payload'] == guess
        assert [(e.event, e.data, e.namespace) for e in radio.socketio.emits] == [
            ('echo', {'pkt_payload': guess, 'path': 'ab', 'snr': 6.25,
                      'direction': 'sent', 'hash_size': 1, 'msg_id': msg_id}, '/chat'),
        ]

    def test_echo_row_links_its_message(self, radio, db):
        # Was pinned_bug audit-8-echo-cm-id-unused (cm_id never filled, the
        # link was only the shared pkt_payload). R12 fills it.
        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']
        raw = db.get_channel_message_by_id(msg_id)['raw_packet']

        radio.receive(rx_log(heard(raw, 'ab'), snr=6.25))

        echoes = echo_rows(db, payload(TS, 'hello'))
        assert [{k: e[k] for k in ('path', 'snr', 'direction', 'cm_id', 'hash_size',
                                   'transport_codes')} for e in echoes] == [
            {'path': 'ab', 'snr': 6.25, 'direction': 'sent', 'cm_id': msg_id,
             'hash_size': 1, 'transport_codes': None}]

    def test_scoped_echo_keeps_its_transport_codes(self, radio, db, pl_scope):
        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']
        raw = db.get_channel_message_by_id(msg_id)['raw_packet']

        radio.receive(rx_log(heard(raw, 'cd')))

        (echo,) = echo_rows(db, payload(TS, 'hello'))
        assert echo['direction'] == 'sent'
        assert echo['transport_codes'] == raw[2:10]

    def test_drifted_echo_rebuilds_the_snapshot(self, radio, db):
        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']
        drifted = payload(TS + 2, 'hello')

        radio.receive(rx_log(heard('1500' + drifted)))

        row = db.get_channel_message_by_id(msg_id)
        assert row['pkt_payload'] == drifted
        assert row['raw_packet'] == '1500' + drifted

    def test_snapshot_rebuild_reads_the_scope_at_echo_time(self, radio, db, pl_scope):
        """Raw notes section 6 item 5 (not in the audit): the region mapping is
        read when the echo arrives, not the one the message went out under."""
        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']
        db.set_channel_scope(IDX, None)               # mapping removed meanwhile
        drifted = payload(TS - 1, 'hello')

        radio.receive(rx_log(heard('1500' + drifted)))

        assert db.get_channel_message_by_id(msg_id)['raw_packet'] == '1500' + drifted

    @pytest.mark.pinned_bug('new-echo-drift-over-3s-incoming')
    def test_drift_beyond_three_seconds_is_not_ours(self, radio, db):
        """Raw notes section 6 item 1: candidates cover ±3 s, and the loose
        fallback is skipped once candidates exist."""
        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']
        late = payload(TS + 4, 'hello')

        radio.receive(rx_log(heard('1500' + late)))

        assert db.get_channel_message_by_id(msg_id)['pkt_payload'] is None
        assert [e['direction'] for e in echo_rows(db, late)] == ['incoming']

    def test_timestamp_is_the_one_in_the_packet(self, radio, db):
        """Was raw notes section 6 item 2: taken after the send returned, a slow
        send moved the candidates away from the timestamp on air."""
        def slow_send(call):
            radio.clock.advance(5)
            return OK
        radio.commands.reply('send_chan_msg', slow_send)

        result = radio.dm.send_channel_message(IDX, 'hello')

        assert result['timestamp'] == TS
        assert radio.commands.called('send_chan_msg')[0].kwargs == {'timestamp': TS}
        entry = radio.dm._pending_echoes[0]
        assert entry['expected_payloads'] == candidates(TS, 'hello')
        row = db.get_channel_message_by_id(result['id'])
        assert row['raw_packet'] == '1500' + payload(TS, 'hello')

    @pytest.mark.pinned_bug('new-echo-before-arming-incoming')
    @pytest.mark.db_on_loop_ok   # the echo is injected from inside a command reply on the loop
    def test_echo_before_arming_is_filed_as_incoming(self, radio, db):
        """Raw notes section 6 item 3: the entry is armed only after the DB
        insert and the channel re-read, so an echo in that gap is foreign.
        A later repeat still correlates."""
        on_air = payload(TS, 'hello')

        def reread_with_early_echo(call):
            radio.dm._process_echo(on_air, 'ee', 4.0, hash_size=1)
            return channel_info(IDX, CHANNEL, SECRET)
        radio.commands.reply('get_channel', reread_with_early_echo)

        msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']
        radio.receive(rx_log(heard('1500' + on_air, 'ff')))

        assert [(e['path'], e['direction']) for e in echo_rows(db, on_air)] == [
            ('ee', 'incoming'), ('ff', 'sent')]
        assert db.get_channel_message_by_id(msg_id)['pkt_payload'] == on_air
        assert radio.socketio.events() == ['echo', 'new_message', 'echo']


# ============================================================================
# Resend
# ============================================================================

@pytest.fixture
def sent(radio, db):
    """A sent message on firmware that supports raw resend; calls and emits
    cleared. Returns (msg_id, raw_packet)."""
    radio.dm._fw_ver_code = 13
    msg_id = radio.dm.send_channel_message(IDX, 'hello')['id']
    radio.commands.calls.clear()
    radio.socketio.clear()
    radio.dm._pending_echoes.clear()
    return msg_id, db.get_channel_message_by_id(msg_id)['raw_packet']


class TestResend:
    def test_sends_the_snapshot_verbatim_without_scope_under_the_lock(self, radio, sent):
        msg_id, raw = sent
        held = []

        def watch(call):
            held.append(radio.dm._send_lock.locked())
            return OK
        radio.commands.reply('send', watch)

        result = radio.dm.resend_channel_message(msg_id)

        assert result == {'success': True, 'message': 'Resent', 'id': msg_id,
                          'bytes': len(raw) // 2}
        assert radio.commands.calls == [
            Call('send', (bytes([0x41, 0x00]) + bytes.fromhex(raw),
                          [EventType.OK, EventType.ERROR]), {})]
        assert held == [True] and not radio.dm._send_lock.locked()
        # T25: a message no repeater has echoed yet is checked again
        assert [(e.event, e.data) for e in radio.socketio.emits] == [
            ('echo_state', {'msg_id': msg_id, 'state': 'resent'})]

    def test_uncorrelated_message_is_rearmed_from_the_snapshot(self, radio, sent):
        msg_id, raw = sent
        guess = payload(TS, 'hello')
        radio.clock.advance(100)

        radio.dm.resend_channel_message(msg_id)

        assert radio.dm._pending_echoes == [{
            'timestamp': FakeClock.START + 100, 'channel_idx': IDX, 'msg_id': msg_id,
            'pkt_payload': None, 'expected_payloads': {guess},
            'guess_pkt_payload': guess}]

    def test_correlated_message_is_rearmed_for_repeats(self, radio, db, sent):
        msg_id, raw = sent
        guess = payload(TS, 'hello')
        db.update_message_pkt_payload(msg_id, guess)

        radio.dm.resend_channel_message(msg_id)
        radio.receive(rx_log(heard(raw, '77')))

        assert radio.dm._pending_echoes[0]['pkt_payload'] == guess
        assert [(e.event, e.data.get('msg_id')) for e in radio.socketio.emits] == [
            ('echo_state', msg_id), ('echo', msg_id)]       # resent (T25), then the repeat

    @pytest.mark.parametrize('reply, error', [
        (REFUSED, 'Device rejected resend: ERR_CODE_NOT_FOUND'),
        (LOST, 'Device rejected resend: no_event_received'),
        (None, 'No response from device'),
        (RuntimeError('serial gone'), 'serial gone'),
    ], ids=['refused', 'lost', 'none', 'raises'])
    def test_failed_resend_is_not_rearmed(self, radio, sent, reply, error):
        msg_id, _ = sent
        radio.commands.reply('send', reply)

        assert radio.dm.resend_channel_message(msg_id) == {'success': False, 'error': error}
        assert radio.dm._pending_echoes == []

    def test_not_connected(self, radio, sent):
        radio.dm._connected = False
        assert radio.dm.resend_channel_message(sent[0]) == {
            'success': False, 'error': 'Device not connected'}
        assert radio.commands.calls == []

    @pytest.mark.parametrize('fw', [None, 12])
    def test_old_firmware(self, radio, sent, fw):
        radio.dm._fw_ver_code = fw
        assert radio.dm.resend_channel_message(sent[0]) == {'success': False, 'error': (
            f'Firmware too old for raw resend (need ≥1.16, device reports fw_ver_code={fw})')}
        assert radio.commands.calls == []

    def test_unknown_message(self, radio, sent):
        assert radio.dm.resend_channel_message(999999) == {
            'success': False, 'error': 'Message #999999 not found'}

    def test_not_own(self, radio, db, sent):
        other = db.insert_channel_message(channel_idx=IDX, sender='Kosu',
                                          content='theirs', timestamp=TS)
        assert radio.dm.resend_channel_message(other) == {
            'success': False, 'error': 'Can only resend own messages'}

    def test_no_snapshot(self, radio, db, sent):
        bare = db.insert_channel_message(channel_idx=IDX, sender=NAME, content='old',
                                         timestamp=TS, is_own=True)
        assert radio.dm.resend_channel_message(bare) == {'success': False, 'error': (
            'Message has no raw_packet snapshot (likely sent before this feature was deployed)')}

    def test_corrupt_snapshot(self, radio, db, sent):
        msg_id, _ = sent
        db.update_message_raw_packet(msg_id, 'zz')

        result = radio.dm.resend_channel_message(msg_id)

        assert result['success'] is False
        assert result['error'].startswith('Corrupt raw_packet: ')
        assert radio.commands.calls == []
