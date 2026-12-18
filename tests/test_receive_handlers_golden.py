"""
Golden tests for the message-side receive handlers (v3 stage 2, audit T9).

Characterization: each test pushes one event, shaped as meshcore 2.3.19's
reader.py dispatches it (payload AND attributes), through the real dispatcher
into the real DeviceManager handlers, then pins exactly which rows were written
(table + columns) and which Socket.IO events went out (name, namespace,
payload, in order). Together with tests/test_receive_handlers_golden_contacts.py
this is the specification of the v3 event log.

Covered here: CHANNEL_MSG_RECV, CONTACT_MSG_RECV (incl. the repeater CLI reply
hook), MSG_SENT, ACK (standalone only; the retry interplay lives with the DM
retry tests), PATH_UPDATE (standalone + one DM-confirmation case), RX_LOG_DATA
(non-echo parts) and DISCONNECTED.

Not covered on purpose (other files own them): echo matching
(test_echo_correlation), the channel self-echo guard (test_device_rename),
txt_type 0/3 DM storage (test_firmware_1_18), DM retry (T7).

Every handler swallows its exceptions into one ``Error handling ...`` log
line, so a crash would look like "wrote nothing, emitted nothing". The
autouse ``no_swallowed_errors`` fixture fails a test when that happens.

Run: python -m pytest tests/test_receive_handlers_golden.py -v
"""

import json
import logging
import sqlite3
import threading

import pytest

pytest.importorskip('meshcore', reason='the handlers consume meshcore events')

from meshcore.events import Event, EventType  # noqa: E402

from tests.fakes import ack, contact, msg_sent, path_update  # noqa: E402

pytestmark = pytest.mark.characterization

KEY = 'b1' * 32                 # a 64-hex contact key
PREFIX = KEY[:12]               # what CONTACT_MSG_RECV carries (6 bytes)
OTHER = 'c2' * 32
NOW = 1764000000                # FakeClock.START

#: columns filled from SQLite's datetime('now'), i.e. the real clock
VOLATILE = {'created_at', 'received_at', 'first_seen', 'last_seen', 'lastmod',
            'updated_at'}
TABLES = ('channel_messages', 'direct_messages', 'acks', 'echoes', 'paths',
          'advertisements', 'contacts', 'ignored_contacts', 'blocked_contacts')


# ----------------------------------------------------------------------------
# Local helpers (candidates for tests/fakes.py, see the report)
# ----------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def no_swallowed_errors(caplog):
    """Fail if a handler hit its catch-all ``except Exception`` branch."""
    caplog.set_level(logging.DEBUG, logger='app.device_manager')
    yield caplog
    swallowed = [r.getMessage() for r in caplog.get_records('call')
                 if (r.name == 'app.device_manager' or r.name.startswith('app.services')) and r.levelno >= logging.ERROR
                 and r.getMessage().startswith('Error handling')]
    assert not swallowed, f"handler crashed and swallowed it: {swallowed}"


def rows(db, table, order='rowid'):
    """Every row of ``table`` as dicts, without the real-clock columns."""
    con = sqlite3.connect(db.db_path)
    con.row_factory = sqlite3.Row
    try:
        result = con.execute(f'SELECT * FROM {table} ORDER BY {order}').fetchall()
    finally:
        con.close()
    return [{k: r[k] for k in r.keys() if k not in VOLATILE} for r in result]


def counts(db):
    con = sqlite3.connect(db.db_path)
    try:
        return {t: con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in TABLES}
    finally:
        con.close()


def written(before, after):
    """Tables whose row count changed, with the delta."""
    return {t: after[t] - before[t] for t in TABLES if after[t] != before[t]}


def emits(device):
    """Every emit as (name, namespace, payload), in order."""
    return [(e.event, e.namespace, e.data) for e in device.socketio.emits]


def channel_msg(text, channel_idx=0, sender_timestamp=NOW - 10, path_len=2,
                path_hash_mode=0, snr=7.5, txt_type=0):
    """CHANNEL_MSG_RECV_V3 as reader.py builds it (no timestamp, no pkt_payload)."""
    payload = {'type': 'CHAN', 'SNR': snr, 'channel_idx': channel_idx,
               'path_len': path_len, 'path_hash_mode': path_hash_mode,
               'txt_type': txt_type, 'sender_timestamp': sender_timestamp,
               'text': text}
    return Event(EventType.CHANNEL_MSG_RECV, payload,
                 {'channel_idx': channel_idx, 'txt_type': txt_type})


def dm_msg(text, prefix=PREFIX, sender_timestamp=NOW - 10, path_len=1,
           path_hash_mode=0, snr=5.25, txt_type=0):
    """CONTACT_MSG_RECV_V3 as reader.py builds it (pubkey_prefix only, no timestamp)."""
    payload = {'type': 'PRIV', 'SNR': snr, 'pubkey_prefix': prefix,
               'path_len': path_len, 'path_hash_mode': path_hash_mode,
               'txt_type': txt_type, 'sender_timestamp': sender_timestamp,
               'text': text}
    return Event(EventType.CONTACT_MSG_RECV, payload,
                 {'pubkey_prefix': prefix, 'txt_type': txt_type})


def path_push(public_key):
    """PATH_UPDATE exactly as reader.py 2.3.19 dispatches it: the key and nothing else."""
    payload = {'public_key': public_key}
    return Event(EventType.PATH_UPDATE, payload, dict(payload))


def rx_log(payload_hex, snr=6.5, rssi=-90):
    """RX_LOG_DATA as reader.py builds it (LOG_DATA frame, parsed header fields)."""
    data = {'raw_hex': 'xx', 'recv_time': NOW}
    attrs = {'recv_time': NOW}
    data['snr'] = snr
    data['rssi'] = rssi
    if payload_hex:
        data['payload'] = payload_hex
        data['payload_length'] = len(payload_hex) // 2
        header = int(payload_hex[:2], 16)
        data.update(route_type=header & 0x03, payload_type=(header & 0x3C) >> 2,
                    path_len=int(payload_hex[2:4], 16), path=payload_hex[4:8])
        attrs.update(route_type=data['route_type'], payload_type=data['payload_type'],
                     path_len=data['path_len'], path=data['path'])
    return Event(EventType.RX_LOG_DATA, data, attrs)


def outgoing_dm(db, expected_ack, contact_pubkey=KEY, content='hello'):
    db.upsert_contact(contact_pubkey, name='Kosu', source='device')
    return db.insert_direct_message(contact_pubkey, 'out', content, NOW - 60,
                                    expected_ack=expected_ack)


class Recorder:
    def __init__(self, raises=None):
        self.calls = []
        self.raises = raises

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.raises:
            raise self.raises


class AsyncRecorder(Recorder):
    async def __call__(self, *args, **kwargs):
        return Recorder.__call__(self, *args, **kwargs)


# ----------------------------------------------------------------------------
# CHANNEL_MSG_RECV
# ----------------------------------------------------------------------------

class TestChannelMessage:
    def test_received_row_stores_its_pkt_payload(self, device, db):
        # Was pinned_bug new-channel-recv-no-pkt-payload (always None, so no
        # stored packet hash). R12 stores the payload computed for the
        # self-echo check; repeats heard before the row are linked to it.
        from app.domain.packets import compute_pkt_payload
        secret = 'aa' * 16
        db.upsert_channel(1, '#test', secret)
        device.dm._channel_secrets[1] = secret
        expected = compute_pkt_payload(secret, NOW - 10, 0, 'Kosu: hello mesh')
        db.insert_echo(pkt_payload=expected, path='ab')         # heard before the message
        device.receive(channel_msg('Kosu: hello mesh', channel_idx=1))
        row = rows(db, 'channel_messages')[0]
        assert row['pkt_payload'] == expected and row['channel_id'] is not None
        assert rows(db, 'echoes')[0]['cm_id'] == row['id']

    def test_golden_row_and_emit(self, device, db):
        # No channel secret is known here, so no pkt_payload can be computed.
        event = channel_msg('Kosu: hello mesh', channel_idx=1)
        before = counts(db)
        device.receive(event)

        assert written(before, counts(db)) == {'channel_messages': 1}
        [row] = rows(db, 'channel_messages')
        assert row == {
            'id': 1, 'channel_idx': 1, 'sender': 'Kosu', 'content': 'hello mesh',
            # the library sends no 'timestamp': the server clock is used
            'timestamp': NOW, 'sender_timestamp': NOW - 10, 'is_own': 0,
            'txt_type': 0, 'snr': 7.5, 'path_len': 2,
            # the library never sends pkt_payload on receive
            'pkt_payload': None, 'raw_packet': None,
            'raw_json': json.dumps(event.payload, default=str),
            'channel_id': None,     # R12: no channels row for slot 1 in this test
            'echo_state': None, 'auto_resent': 0,       # T25: own messages only
        }
        assert emits(device) == [('new_message', '/chat', {
            'type': 'channel', 'channel_idx': 1, 'sender': 'Kosu',
            'content': 'hello mesh', 'timestamp': NOW, 'id': 1, 'snr': 7.5,
            'path_len': 2, 'hop_count': 2, 'path_hash_size': 1,
            'pkt_payload': None, 'packet_hash': None,
        })]

    @pytest.mark.parametrize('path_len, mode, stored, hops, hash_size', [
        (3, 1, 0x43, 3, 2),        # 2-byte hashes: mode re-packed into bits 7-6
        (2, 2, 0x82, 2, 3),        # 3-byte hashes
        (0, 0, 0, 0, 1),           # zero-hop flood
        (255, -1, 255, 0, 1),      # direct (lib: path_len 255, mode -1)
    ])
    def test_path_len_is_repacked_and_decoded(self, device, db, path_len, mode,
                                              stored, hops, hash_size):
        device.receive(channel_msg('Kosu: x', path_len=path_len, path_hash_mode=mode))
        assert rows(db, 'channel_messages')[0]['path_len'] == stored
        [(_, _, payload)] = emits(device)
        assert (payload['path_len'], payload['hop_count'], payload['path_hash_size']) \
            == (stored, hops, hash_size)

    def test_sender_is_split_on_the_first_colon_only(self, device, db):
        device.receive(channel_msg('Kosu:  see http://x.pl: now '))
        row = rows(db, 'channel_messages')[0]
        assert (row['sender'], row['content']) == ('Kosu', 'see http://x.pl: now')

    def test_text_without_colon_is_from_unknown(self, device, db):
        device.receive(channel_msg('no sender here'))
        row = rows(db, 'channel_messages')[0]
        assert (row['sender'], row['content']) == ('Unknown', 'no sender here')
        assert emits(device)[0][2]['sender'] == 'Unknown'

    def test_txt_type_from_the_frame_is_stored(self, device, db):
        # Was pinned_bug new-channel-recv-txt-type-dropped (column stayed 0,
        # so the row's recomputed pkt_payload was wrong); fixed in R10.
        device.receive(channel_msg('Kosu: signed?', txt_type=2))
        assert rows(db, 'channel_messages')[0]['txt_type'] == 2

    @pytest.mark.parametrize('block', ['name', 'pubkey'])
    def test_blocked_sender_is_stored_but_not_emitted(self, device, db, block):
        if block == 'name':
            db.set_name_blocked('Troll', True)
        else:
            db.upsert_contact(OTHER, name='Troll')
            db.set_contact_blocked(OTHER, True)
        before = counts(db)
        device.receive(channel_msg('Troll: spam'))
        assert written(before, counts(db)) == {'channel_messages': 1}
        assert rows(db, 'channel_messages')[0]['sender'] == 'Troll'
        assert emits(device) == []

    def test_no_dedup_same_frame_twice_is_two_rows(self, device, db):
        event = channel_msg('Kosu: twice')
        device.receive(event)
        device.receive(event)
        assert [r['id'] for r in rows(db, 'channel_messages')] == [1, 2]
        assert [e[0] for e in emits(device)] == ['new_message', 'new_message']


# ----------------------------------------------------------------------------
# CONTACT_MSG_RECV
# ----------------------------------------------------------------------------

class TestDirectMessage:
    def test_golden_sender_known_on_the_device(self, device, db):
        device.mc.add(contact(KEY, name='Kosu', type=1))
        event = dm_msg('hi there')
        before = counts(db)
        device.receive(event)

        assert written(before, counts(db)) == {'direct_messages': 1, 'contacts': 1}
        [row] = rows(db, 'direct_messages')
        assert row == {
            'id': 1, 'contact_pubkey': KEY, 'direction': 'in', 'content': 'hi there',
            'timestamp': NOW, 'sender_timestamp': NOW - 10, 'txt_type': 0,
            'snr': 5.25, 'path_len': 1, 'expected_ack': None, 'pkt_payload': None,
            'signature': None, 'raw_json': json.dumps(event.payload, default=str),
            'delivery_status': None, 'delivery_attempt': None,
            'delivery_max_attempts': None, 'delivery_path': None,
            'delivery_path_hash_size': 1,  # column default
            'author_prefix': None,         # R18: room posts only
        }
        # Was pinned_bug new-dm-sender-reads-name (fixed on dev, 34d0550 and
        # b870dc4): the name comes from the device contact's 'adv_name', and
        # its type is kept.
        [c] = rows(db, 'contacts')
        assert (c['public_key'], c['name'], c['source'], c['type']) == (KEY, 'Kosu', 'message', 1)
        assert emits(device) == [('new_message', '/chat', {
            'type': 'dm', 'contact_pubkey': KEY, 'sender': 'Kosu',
            'content': 'hi there', 'timestamp': NOW, 'id': 1, 'txt_type': 0,
        })]

    def test_sender_resolved_from_the_db_cache(self, device, db):
        db.upsert_contact(KEY, name='Kosu', type=2, flags=1, source='advert')
        device.receive(dm_msg('hi'))

        assert rows(db, 'direct_messages')[0]['contact_pubkey'] == KEY
        assert emits(device)[0][2]['sender'] == 'Kosu'
        c = rows(db, 'contacts')[0]
        assert (c['name'], c['source']) == ('Kosu', 'message')
        # Was pinned_bug new-dm-upsert-resets-type-flags (fixed on dev,
        # b870dc4): the DM upsert keeps the stored type and flags.
        assert (c['type'], c['flags']) == (2, 1)

    def test_device_source_survives_the_message_upsert(self, device, db):
        db.upsert_contact(KEY, name='Kosu', type=1, source='device')
        device.receive(dm_msg('hi'))
        assert rows(db, 'contacts')[0]['source'] == 'device'

    def test_unresolved_prefix_is_stored_without_a_contact(self, device, db):
        """Was pinned_bug new-dm-prefix-stored-as-key; fixed on dev (15f7f63):
        a bare 12-hex prefix no longer becomes a contact key."""
        before = counts(db)
        device.receive(dm_msg('who am i'))
        assert written(before, counts(db)) == {'direct_messages': 1}
        assert rows(db, 'direct_messages')[0]['contact_pubkey'] is None
        assert emits(device) == []

    def test_retry_with_same_sender_timestamp_is_dropped(self, device, db):
        device.mc.add(contact(KEY))
        device.receive(dm_msg('hi'))
        device.receive(dm_msg('hi', snr=1.0))          # firmware retry, same ts
        device.receive(dm_msg('hi', sender_timestamp=NOW - 5))  # a new message
        assert [r['sender_timestamp'] for r in rows(db, 'direct_messages')] \
            == [NOW - 10, NOW - 5]
        assert [e[0] for e in emits(device)] == ['new_message', 'new_message']

    def test_blocked_sender_is_stored_but_not_emitted(self, device, db):
        db.upsert_contact(KEY, name='Kosu')
        db.set_contact_blocked(KEY, True)
        before = counts(db)
        device.receive(dm_msg('spam'))
        assert written(before, counts(db)) == {'direct_messages': 1}
        assert emits(device) == []

    def test_awaited_cli_reply_is_consumed(self, device, db):
        waiter = {'prefix': PREFIX, 'event': threading.Event(), 'reply': None}
        device.dm._cli_waiter = waiter
        before = counts(db)
        device.receive(dm_msg('> clock: 12:00', txt_type=1))
        assert waiter['event'].is_set() and waiter['reply'] == '> clock: 12:00'
        assert written(before, counts(db)) == {}
        assert emits(device) == []

    @pytest.mark.parametrize('waiting_for', [None, 'ffffffffffff'])
    def test_unawaited_cli_reply_lands_as_a_dm(self, device, db, waiting_for):
        if waiting_for:
            device.dm._cli_waiter = {'prefix': waiting_for, 'event': threading.Event(),
                                     'reply': None}
        device.mc.add(contact(KEY))
        device.receive(dm_msg('OK', txt_type=1))
        assert rows(db, 'direct_messages')[0]['txt_type'] == 1
        assert emits(device)[0][2]['txt_type'] == 1
        if waiting_for:
            assert device.dm._cli_waiter['reply'] is None


# ----------------------------------------------------------------------------
# MSG_SENT
# ----------------------------------------------------------------------------

def test_msg_sent_is_not_subscribed(device, db):
    # Was pinned_bug audit-11-msg-sent-dead: _on_msg_sent was a no-op handler
    # (reading 'txt_type' where the library sends 'type'). R11 removed it;
    # MSG_SENT replies are read where a command awaits them.
    assert not hasattr(device.dm, '_on_msg_sent')
    before = counts(db)
    device.receive(msg_sent('a0000001'), msg_sent('a0000002', txt_type=1))
    assert written(before, counts(db)) == {}
    assert emits(device) == []
    assert device.dm._pending_acks == {}


# ----------------------------------------------------------------------------
# ACK (standalone; DM retry interplay is covered by the retry tests)
# ----------------------------------------------------------------------------

class TestAck:
    @pytest.mark.pinned_bug('new-ack-fields-empty')
    def test_ack_with_no_pending_dm(self, device, db):
        before = counts(db)
        device.receive(ack('a0000001'))
        assert written(before, counts(db)) == {'acks': 1}
        assert rows(db, 'acks') == [{
            'id': 1, 'expected_ack': 'a0000001', 'snr': None, 'rssi': None,
            'route_type': '', 'is_retry': 0, 'dm_id': None,
        }]
        # The ACK push has only code + trip_time; snr/rssi/route_type are
        # always empty, and trip_time is dropped.
        assert emits(device) == [('ack', '/chat', {
            'expected_ack': 'a0000001', 'dm_id': None, 'snr': None, 'rssi': None,
            'route_type': '',
        })]

    def test_duplicate_ack_is_ignored(self, device, db):
        device.receive(ack('a0000001'))
        device.receive(ack('a0000001'))
        assert len(rows(db, 'acks')) == 1
        assert [e[0] for e in emits(device)] == ['ack']

    def test_ack_for_a_pending_dm_without_retry_task(self, device, db):
        # Was pinned_bug D11 (delivery_status left NULL); R11: one confirmation.
        dm_id = outgoing_dm(db, expected_ack='a0000001')
        # a retry attempt registered its own code next to the original
        device.dm._pending_acks.update({'a0000001': dm_id, 'a0000002': dm_id})
        device.dm._retry_tasks[dm_id] = None
        device.dm._retry_context[dm_id] = {'attempt': 2, 'max_attempts': 4,
                                           'path': 'aabb', 'hash_size': 1}
        before = counts(db)
        device.receive(ack('a0000002'))

        assert written(before, counts(db)) == {'acks': 1}
        assert rows(db, 'acks')[0] == {
            'id': 1, 'expected_ack': 'a0000002', 'snr': None, 'rssi': None,
            'route_type': '', 'is_retry': 0, 'dm_id': dm_id,
        }
        dm = rows(db, 'direct_messages')[0]
        assert (dm['delivery_attempt'], dm['delivery_max_attempts'], dm['delivery_path'],
                dm['delivery_path_hash_size']) == (2, 4, 'aabb', 1)
        assert dm['delivery_status'] == 'delivered'
        assert emits(device) == [
            # the ORIGINAL expected_ack from the DM row, not the code that arrived
            ('ack', '/chat', {'expected_ack': 'a0000001', 'dm_id': dm_id, 'snr': None,
                              'rssi': None, 'route_type': ''}),
            ('dm_delivered_info', '/chat', {'dm_id': dm_id, 'attempt': 2,
                                            'max_attempts': 4, 'path': 'aabb',
                                            'hash_size': 1}),
        ]
        assert device.dm._pending_acks == {}
        assert device.dm._retry_tasks == {}
        assert device.dm._retry_context == {}

    def test_ack_without_retry_context_emits_ack_only(self, device, db):
        dm_id = outgoing_dm(db, expected_ack='a0000001')
        device.dm._pending_acks['a0000001'] = dm_id
        device.receive(ack('a0000001'))
        assert [e[0] for e in emits(device)] == ['ack']
        assert rows(db, 'direct_messages')[0]['delivery_attempt'] is None
        assert device.dm._pending_acks == {}

    def test_flood_delivery_schedules_a_path_backfill(self, device, db, monkeypatch):
        backfill = AsyncRecorder()
        monkeypatch.setattr(device.dm, '_delayed_path_backfill', backfill)
        dm_id = outgoing_dm(db, expected_ack='a0000001')
        device.dm._pending_acks['a0000001'] = dm_id
        device.dm._retry_context[dm_id] = {'attempt': 1, 'max_attempts': 3, 'path': ''}
        device.receive(ack('a0000001'))
        assert backfill.calls == [((dm_id, KEY), {})]
        assert emits(device)[1] == ('dm_delivered_info', '/chat', {
            'dm_id': dm_id, 'attempt': 1, 'max_attempts': 3, 'path': '', 'hash_size': 1})


# ----------------------------------------------------------------------------
# PATH_UPDATE (standalone; one DM-confirmation case)
# ----------------------------------------------------------------------------

@pytest.fixture
def cache_invalidations(monkeypatch):
    import app.routes.api as api
    recorder = Recorder()
    monkeypatch.setattr(api, 'invalidate_contacts_cache', recorder)
    return recorder


class TestPathUpdate:
    def test_golden_library_shape(self, device, db, cache_invalidations):
        before = counts(db)
        device.receive(path_push(KEY))

        assert written(before, counts(db)) == {'paths': 1}
        # Possible bug (not in the audit): meshcore 2.3.19 sends only the key,
        # so every paths row has an empty path and no path_len, and the
        # "discovered path" branches of the handler never fire in production.
        assert rows(db, 'paths') == [{
            'id': 1, 'contact_pubkey': KEY, 'pkt_payload': None, 'path': '',
            'snr': None, 'path_len': None,
        }]
        assert device.mc.ensure_contacts_calls == [{'follow': True}]
        assert len(cache_invalidations.calls) == 1
        assert emits(device) == [('path_changed', '/chat', {'public_key': KEY})]

    def test_payload_with_path_fields_is_stored(self, device, db, cache_invalidations):
        # What the handler does with the richer shape tests/fakes.path_update
        # builds (and older libraries may send).
        device.receive(path_update(KEY, path='aabbcc', path_len=3, path_hash_mode=0))
        row = rows(db, 'paths')[0]
        assert (row['path'], row['path_len']) == ('aabbcc', 3)

    def test_failed_contacts_refresh_does_not_stop_the_handler(
            self, device, db, cache_invalidations, monkeypatch):
        async def broken(follow=False):
            raise ConnectionError('gone')
        monkeypatch.setattr(device.mc, 'ensure_contacts', broken)
        device.receive(path_push(KEY))
        assert len(rows(db, 'paths')) == 1
        assert len(cache_invalidations.calls) == 1
        assert emits(device) == [('path_changed', '/chat', {'public_key': KEY})]

    def test_path_update_confirms_a_pending_dm(self, device, db, cache_invalidations):
        # Was pinned_bug D11 (no status; the 'ack' carried the retry code the
        # page cannot match); R11: one confirmation, the original code.
        dm_id = outgoing_dm(db, expected_ack='a0000001')
        device.dm._pending_acks['a0000002'] = dm_id   # a retry attempt's code
        device.dm._retry_context[dm_id] = {'attempt': 2, 'max_attempts': 4,
                                           'path': 'aabb', 'hash_size': 1}
        before = counts(db)
        device.receive(path_push(KEY))

        assert written(before, counts(db)) == {'paths': 1, 'acks': 1}
        assert rows(db, 'acks')[0] == {
            'id': 1, 'expected_ack': 'a0000002', 'snr': None, 'rssi': None,
            'route_type': 'PATH_FLOOD', 'is_retry': 0, 'dm_id': dm_id,
        }
        dm = rows(db, 'direct_messages')[0]
        # the PATH event's (empty) path replaces the one the attempt used
        assert (dm['delivery_attempt'], dm['delivery_path'], dm['delivery_path_hash_size'],
                dm['delivery_status']) == (2, '', 1, 'delivered')
        assert emits(device) == [
            ('path_changed', '/chat', {'public_key': KEY}),
            ('ack', '/chat', {'expected_ack': 'a0000001', 'dm_id': dm_id,
                              'route_type': 'PATH_FLOOD'}),
            ('dm_delivered_info', '/chat', {'dm_id': dm_id, 'attempt': 2,
                                            'max_attempts': 4, 'path': '',
                                            'hash_size': 1}),
        ]
        assert device.dm._pending_acks == {}


# ----------------------------------------------------------------------------
# RX_LOG_DATA (non-echo parts)
# ----------------------------------------------------------------------------

#: FLOOD (route 1) ADVERT (payload type 4), 2 hops of 1-byte hashes
ADVERT_FRAME = '1102aabb' + 'de' * 20


class FakeDiagnostics:
    def __init__(self, recording=True):
        self.recording = recording
        self.records = []

    def record(self, kind, **data):
        self.records.append((kind, data))


class TestRxLog:
    def test_non_grp_txt_frame(self, device, db):
        observer = type('Obs', (), {})()
        observer.handle_raw_packet = Recorder()
        device.dm.observer = observer
        device.dm.diagnostics = diag = FakeDiagnostics()
        before = counts(db)
        device.receive(rx_log(ADVERT_FRAME))

        assert device.dm._last_rx_at == NOW
        assert observer.handle_raw_packet.calls == [
            ((ADVERT_FRAME,), {'snr': 6.5, 'rssi': -90, 'payload_length': 24})]
        assert diag.records == [('rx_log', {'hex': ADVERT_FRAME, 'snr': 6.5,
                                            'rssi': -90, 'plen': 24})]
        assert written(before, counts(db)) == {}
        assert emits(device) == []

    def test_frame_without_payload(self, device, db):
        observer = type('Obs', (), {})()
        observer.handle_raw_packet = Recorder()
        device.dm.observer = observer
        device.dm.diagnostics = diag = FakeDiagnostics()
        device.clock.advance(42)
        device.receive(rx_log(''))

        assert device.dm._last_rx_at == NOW + 42
        # diagnostics counts every frame, degenerate ones too; the observer not
        assert diag.records == [('rx_log', {'hex': '', 'snr': 6.5, 'rssi': -90,
                                            'plen': None})]
        assert observer.handle_raw_packet.calls == []
        assert emits(device) == []

    def test_observer_failure_is_swallowed_and_idle_diagnostics_not_called(self, device, db):
        observer = type('Obs', (), {})()
        observer.handle_raw_packet = Recorder(raises=RuntimeError('mqtt down'))
        device.dm.observer = observer
        device.dm.diagnostics = diag = FakeDiagnostics(recording=False)
        device.receive(rx_log(ADVERT_FRAME))
        assert len(observer.handle_raw_packet.calls) == 1
        assert diag.records == []
        assert device.dm._last_rx_at == NOW


@pytest.mark.parametrize('event', [
    channel_msg('Kosu: hi'), dm_msg('hi'), ack('a0000001'),
    Event(EventType.ADVERTISEMENT, {'public_key': KEY}, {'public_key': KEY}),
], ids=['channel', 'dm', 'ack', 'advert'])
def test_any_device_event_moves_the_liveness_clock(device, db, cache_invalidations, event):
    # Was pinned_bug audit-10.1-liveness-rx-log-only: only RX_LOG_DATA moved
    # the clock, so a quiet mesh looked dead to the liveness watcher. Since R3
    # every subscribed push except DISCONNECTED counts.
    device.mc.contacts_dirty = False
    device.receive(event)
    assert device.dm._last_rx_at == NOW


def test_disconnected_does_not_move_the_liveness_clock(device, db, reconnect):
    device.receive(disconnected())
    assert device.dm._last_rx_at == 0.0


# ----------------------------------------------------------------------------
# DISCONNECTED
# ----------------------------------------------------------------------------

def disconnected(reason='connection_lost'):
    return Event(EventType.DISCONNECTED, {'reason': reason, 'reconnect_failed': False})


class FakeTask:
    def __init__(self):
        self.cancelled = False

    def done(self):
        return False

    def cancel(self):
        self.cancelled = True


@pytest.fixture
def reconnect(device, monkeypatch):
    """Replaces _connect (the reconnect entry point) with a scripted recorder."""
    class Connect:
        def __init__(self):
            self.calls = 0
            self.outcomes = []   # per call: True connects, False fails quietly, exc raises

        async def __call__(self):
            self.calls += 1
            outcome = self.outcomes.pop(0) if self.outcomes else False
            if isinstance(outcome, BaseException):
                raise outcome
            device.dm._connected = bool(outcome)
    connect = Connect()
    monkeypatch.setattr(device.dm, '_connect', connect)
    return connect


class TestDisconnected:
    def test_intentional_disconnect_only_clears_the_flag(self, device, db, reconnect):
        device.dm._intentional_disconnect = True
        device.dm._ble_keepalive_task = task = FakeTask()
        before = counts(db)
        device.receive(disconnected('manual_disconnect'))

        assert device.dm._connected is False
        assert reconnect.calls == 0
        assert device.clock.sleeps == []
        assert emits(device) == []
        assert task.cancelled is False
        assert written(before, counts(db)) == {}

    def test_reconnects_on_first_attempt(self, device, db, reconnect):
        # Was pinned_bug audit-10.1-reconnect-race: the backoff now checks
        # whether another path already reconnected and takes the reconnect
        # lock (R3); see the two tests below.
        reconnect.outcomes = [True]
        device.dm._ble_keepalive_task = task = FakeTask()
        device.receive(disconnected())

        assert task.cancelled is True and device.dm._ble_keepalive_task is None
        assert device.clock.sleeps == [5]
        assert reconnect.calls == 1
        assert device.dm._connected is True
        assert emits(device) == [
            ('device_status', '/chat', {'connected': False}),
            ('device_status', '/chat', {'connected': True}),
        ]

    def test_backoff_skips_connect_when_already_reconnected(self, device, db, reconnect):
        """The liveness watcher (or a force_reconnect) brought the radio back
        while the backoff slept: the backoff must not connect a second time."""
        async def back_during_sleep(n, delay):
            device.dm._connected = True
        device.clock.on_sleep = back_during_sleep
        device.receive(disconnected())

        assert device.clock.sleeps == [5]
        assert reconnect.calls == 0
        assert device.dm._connected is True
        assert emits(device) == [('device_status', '/chat', {'connected': False})]

    def test_backoff_waits_while_a_force_reconnect_runs(self, device, db, reconnect):
        """A force_reconnect holding the reconnect lock owns this attempt."""
        device.dm._reconnect_lock.acquire()
        try:
            reconnect.outcomes = [True]
            device.receive(disconnected())
        finally:
            device.dm._reconnect_lock.release()
        assert device.clock.sleeps == [5, 10, 15]
        assert reconnect.calls == 0

    def test_gives_up_after_three_attempts(self, device, db, reconnect):
        reconnect.outcomes = [False, ConnectionError('refused'), False]
        device.receive(disconnected())

        assert device.clock.sleeps == [5, 10, 15]
        assert reconnect.calls == 3
        assert device.dm._connected is False
        assert emits(device) == [('device_status', '/chat', {'connected': False})]

    def test_ble_is_marked_permanently_failed(self, device, db, reconnect, monkeypatch):
        from app.config import Config
        monkeypatch.setattr(device.dm, 'config',
                            Config({'MC_DEVICE_NAME': 'auto',
                                    'MC_BLE_ADDRESS': 'AC:A7:04:08:66:A1'}))
        device.receive(disconnected())

        assert device.dm._ble_permanently_failed is True
        assert device.dm._connected is False
        assert reconnect.calls == 0
        assert device.clock.sleeps == []
        assert emits(device) == [('device_status', '/chat', {'connected': False})]
