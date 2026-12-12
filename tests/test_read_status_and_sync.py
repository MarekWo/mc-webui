"""
Read markers, unread counts and device -> DB contact sync (v3 stage 2, audit T13).

Characterization: these freeze what the code does today. The future sync feed
replaces the timestamp markers and the client-supplied ``last_seen`` with a
shared, cursor-based marker, so most of this is expected to change on purpose.

Notes:
- ``mark_read`` is monotonic (``MAX``), so unread state is staged by writing
  rows directly, never by trying to rewind a marker through the API.
- ``/api/messages/updates`` filters on the real clock (last 7 days), so message
  timestamps here are relative to ``time.time()``.
"""

import json
import time

import pytest

pytestmark = pytest.mark.characterization

KOSU = '4563b1621b58000102030405060708090a0b0c0d0e0f101112131415161718ff'
ANNA = 'a0a0a0a0a0a0000102030405060708090a0b0c0d0e0f101112131415161718aa'
REPEATER = 'df2027d3f2ef000102030405060708090a0b0c0d0e0f101112131415161718ee'


def markers(db):
    return {k: v['last_seen_ts'] for k, v in db.get_read_status().items()}


def post(client, url, body):
    return client.post(url, json=body)


def updates(client, last_seen=None, raw=None):
    url = '/api/messages/updates'
    if raw is not None:
        url += '?last_seen=' + raw
    elif last_seen is not None:
        url += '?last_seen=' + json.dumps(last_seen)
    resp = client.get(url)
    assert resp.status_code == 200
    body = resp.get_json()
    return body, {c['index']: c for c in body['channels']}


def dm_updates(client, last_seen=None):
    url = '/api/dm/updates'
    if last_seen is not None:
        url += '?last_seen=' + json.dumps(last_seen)
    resp = client.get(url)
    assert resp.status_code == 200
    body = resp.get_json()
    return body, {c['conversation_id']: c for c in body['conversations']}


# ============================================================================
# Read markers: Database
# ============================================================================

class TestMarkReadDatabase:
    def test_new_row_has_neutral_preferences(self, db):
        db.mark_read('chan_3', 1000)
        row = db.get_read_status()['chan_3']
        assert (row['last_seen_ts'], row['is_muted'], row['is_favorite'], row['notify_profile']) == (
            1000, 0, 0, None)

    def test_mark_read_keeps_mute_favourite_and_profile(self, db):
        db.set_channel_notify(2, False, 'p1')
        db.set_channel_favorite(2, True)
        db.mark_read('chan_2', 500)
        row = db.get_read_status()['chan_2']
        assert (row['last_seen_ts'], row['is_favorite'], row['notify_profile']) == (500, 1, 'p1')

    def test_mute_on_never_read_channel_creates_a_zero_marker(self, db):
        db.set_channel_muted(4, True)
        assert db.get_read_status()['chan_4']['last_seen_ts'] == 0

    def test_keys_are_free_text(self, db):
        """Nothing validates the key: any string becomes a marker row."""
        db.mark_read('dm_pk_' + KOSU, 10)
        db.mark_read('dm_name_Old User', 20)
        db.mark_read('whatever', 30)
        assert markers(db) == {'dm_pk_' + KOSU: 10, 'dm_name_Old User': 20, 'whatever': 30}

    # read markers are keyed by device slot: a deleted channel's marker, mute and
    # favourite stay and are inherited by whatever channel takes the slot next
    def test_marker_and_mute_do_not_pass_to_the_next_channel_in_the_slot(self, db):
        # Was pinned_bug audit-8-channel-slot-identity (the next channel in the
        # slot inherited marker, mute and favourite). R12: they go with the
        # channel (Marek, 2026-11-28).
        db.upsert_channel(3, '#old', 'aa' * 16)
        db.mark_read('chan_3', 1764000000)
        db.set_channel_muted(3, True)
        db.set_channel_favorite(3, True)
        db.delete_channel(3)
        db.delete_channel_messages(3)
        db.upsert_channel(3, '#brand-new', 'bb' * 16)
        assert 'chan_3' not in db.get_read_status()
        assert db.get_muted_channels() == []

    def test_a_key_learned_later_keeps_the_channel(self, db):
        db.upsert_channel(3, '#later', None)              # name only (no key read yet)
        db.insert_channel_message(3, 'a', 'b', 1)
        db.set_channel_muted(3, True)
        db.upsert_channel(3, '#later', 'cc' * 16)         # the key arrives
        assert db.get_muted_channels() == [3]
        [row] = [c for c in db.get_channels() if c['idx'] == 3]
        assert row['channel_id'].startswith('k')
        with db._connect() as conn:
            assert conn.execute("SELECT channel_id FROM channel_messages").fetchone()[0] == row['channel_id']

    def test_a_different_channel_upserted_into_a_slot_starts_clean(self, db):
        db.upsert_channel(3, '#old', 'aa' * 16)
        db.mark_read('chan_3', 1764000000)
        db.set_channel_muted(3, True)
        db.upsert_channel(3, '#old', 'aa' * 16)          # same channel again: kept
        assert db.get_muted_channels() == [3]
        db.upsert_channel(3, '#other', 'bb' * 16)        # another key in the slot
        assert 'chan_3' not in db.get_read_status()

    @pytest.mark.pinned_bug('new-read-marker-outlives-contact')
    def test_marker_survives_hard_contact_delete(self, db):
        db.upsert_contact(KOSU, 'Kosu', source='device')
        db.mark_read(f'dm_pk_{KOSU}', 100)
        db.hard_delete_contact(KOSU)
        assert markers(db) == {f'dm_pk_{KOSU}': 100}


# ============================================================================
# Read markers: app/read_status.py (the layer the routes use)
# ============================================================================

class TestReadStatusModule:
    def test_load_reshapes_rows(self, app, db):
        from app import read_status as rs
        db.mark_read('chan_0', 100)
        db.mark_read('chan_2', 200)
        db.set_channel_muted(2, True)
        db.set_channel_favorite(0, True)
        db.set_channel_notify(5, False, 'p1')
        db.mark_read(f'dm_pk_{KOSU}', 300)
        db.mark_read('dm_name_OldUser', 400)
        db.mark_read('unrelated', 500)
        with app.app_context():
            status = rs.load_read_status()
        assert status == {
            'channels': {'0': 100, '2': 200, '5': 0},
            'dm': {f'pk_{KOSU}': 300, 'name_OldUser': 400},
            'muted_channels': [2],
            'favorite_channels': [0],
            'channel_notify_profiles': {'5': 'p1'},
        }

    def test_non_numeric_channel_key_is_kept_as_a_string(self, app, db):
        from app import read_status as rs
        db.mark_read('chan_abc', 7)
        db.set_channel_favorite(1, True)
        with app.app_context():
            status = rs.load_read_status()
        assert status['channels'] == {'abc': 7, '1': 0}
        assert status['favorite_channels'] == [1]

    @pytest.mark.pinned_bug('new-read-status-swallows-db-errors')
    def test_db_failure_reads_as_no_markers(self, app, db, monkeypatch):
        """Errors are swallowed: a broken DB looks like 'nothing read, nothing muted'."""
        from app import read_status as rs

        def boom(*a, **k):
            raise RuntimeError('disk gone')
        monkeypatch.setattr(db, 'get_read_status', boom)
        monkeypatch.setattr(db, 'mark_read', boom)
        with app.app_context():
            assert rs.load_read_status() == {
                'channels': {}, 'dm': {}, 'muted_channels': [], 'favorite_channels': [],
                'channel_notify_profiles': {}}
            assert rs.get_channel_last_seen(0) == 0
            assert rs.mark_channel_read(0, 10) is False
            assert rs.mark_dm_read('pk_x', 10) is False

    def test_last_seen_lookups(self, app, db):
        from app import read_status as rs
        db.mark_read('chan_1', 11)
        db.mark_read(f'dm_pk_{KOSU}', 22)
        with app.app_context():
            assert rs.get_channel_last_seen(1) == 11
            assert rs.get_channel_last_seen('1') == 11
            assert rs.get_channel_last_seen(9) == 0
            assert rs.get_dm_last_seen(f'pk_{KOSU}') == 22
            assert rs.get_dm_last_seen(KOSU) == 0  # needs the pk_ prefix

    def test_mark_all_channels_read(self, app, db):
        from app import read_status as rs
        db.mark_read('chan_1', 5000)
        with app.app_context():
            assert rs.mark_all_channels_read({'0': 1000, '1': 2000, 7: 3000.7}) is True
        assert markers(db) == {'chan_0': 1000, 'chan_1': 5000, 'chan_7': 3000}

    def test_save_read_status_is_a_no_op(self, app, db):
        from app import read_status as rs
        with app.app_context():
            assert rs.save_read_status({'channels': {'0': 1}}) is True
        assert db.get_read_status() == {}


# ============================================================================
# Read markers: routes
# ============================================================================

class TestReadStatusRoutes:
    def test_get_read_status(self, client, db):
        db.mark_read('chan_0', 100)
        db.mark_read(f'dm_pk_{KOSU}', 200)
        db.set_channel_muted(1, True)
        body = client.get('/api/read_status').get_json()
        assert body == {
            'success': True,
            'channels': {'0': 100, '1': 0},
            'dm': {f'pk_{KOSU}': 200},
            'muted_channels': [1],
            'favorite_channels': [],
            'channel_notify_profiles': {},
        }

    def test_mark_channel_read(self, client, db):
        resp = post(client, '/api/read_status/mark_read',
                    {'type': 'channel', 'channel_idx': 2, 'timestamp': 1764000000})
        assert resp.status_code == 200
        assert resp.get_json() == {'success': True, 'message': 'Channel 2 marked as read'}
        assert markers(db) == {'chan_2': 1764000000}

    def test_mark_dm_read(self, client, db):
        resp = post(client, '/api/read_status/mark_read',
                    {'type': 'dm', 'conversation_id': f'pk_{KOSU}', 'timestamp': 1764000000})
        assert resp.status_code == 200
        assert markers(db) == {f'dm_pk_{KOSU}': 1764000000}

    def test_older_timestamp_succeeds_but_never_rewinds(self, client, db):
        db.mark_read('chan_0', 2000)
        resp = post(client, '/api/read_status/mark_read',
                    {'type': 'channel', 'channel_idx': 0, 'timestamp': 1000})
        assert resp.status_code == 200 and resp.get_json()['success'] is True
        assert markers(db) == {'chan_0': 2000}

    def test_float_timestamp_is_truncated(self, client, db):
        post(client, '/api/read_status/mark_read',
             {'type': 'channel', 'channel_idx': 0, 'timestamp': 1764000000.99})
        assert markers(db) == {'chan_0': 1764000000}

    @pytest.mark.parametrize('body, error', [
        # timestamp 0 is falsy, so a valid "never read" marker is refused
        pytest.param({'type': 'channel', 'channel_idx': 0, 'timestamp': 0},
                     'Missing required fields: type and timestamp',
                     marks=pytest.mark.pinned_bug('new-mark-read-zero-timestamp')),
        ({'type': 'channel', 'channel_idx': 0}, 'Missing required fields: type and timestamp'),
        ({'channel_idx': 0, 'timestamp': 5}, 'Missing required fields: type and timestamp'),
        ({'type': 'channel', 'timestamp': 5}, 'Missing required field: channel_idx'),
        ({'type': 'dm', 'timestamp': 5}, 'Missing required field: conversation_id'),
        ({'type': 'dm', 'conversation_id': '', 'timestamp': 5}, 'Missing required field: conversation_id'),
        ({'type': 'room', 'timestamp': 5}, 'Invalid type: room. Must be "channel" or "dm"'),
    ])
    def test_rejected_bodies(self, client, db, body, error):
        resp = post(client, '/api/read_status/mark_read', body)
        assert resp.status_code == 400
        assert resp.get_json() == {'success': False, 'error': error}
        assert db.get_read_status() == {}

    def test_empty_body_is_400(self, client):
        resp = post(client, '/api/read_status/mark_read', {})
        assert resp.status_code == 400
        assert resp.get_json()['error'] == 'Missing JSON body'

    @pytest.mark.pinned_bug('new-bad-input-500')
    def test_non_numeric_timestamp_is_500(self, client, db):
        resp = post(client, '/api/read_status/mark_read',
                    {'type': 'channel', 'channel_idx': 0, 'timestamp': 'now'})
        assert resp.status_code == 500
        assert resp.get_json() == {'success': False, 'error': 'Failed to save read status'}
        assert db.get_read_status() == {}

    def test_channel_idx_is_validated(self, client, db):
        """Was pinned_bug new-mark-read-ids-unvalidated (a string index was
        stored as is); flipped in R16 (security review M2)."""
        for bad in ('abc', -1, 256, True, 1.5):
            resp = post(client, '/api/read_status/mark_read',
                        {'type': 'channel', 'channel_idx': bad, 'timestamp': 9})
            assert resp.status_code == 400, bad
            assert resp.get_json() == {'success': False, 'error': 'Invalid channel_idx'}
        assert markers(db) == {}
        assert post(client, '/api/read_status/mark_read',
                    {'type': 'channel', 'channel_idx': '3', 'timestamp': 9}).status_code == 200
        assert markers(db) == {'chan_3': 9}

    def test_dm_conversation_id_is_validated(self, client, db):
        """Was pinned_bug new-mark-read-ids-unvalidated (any id was stored;
        'pk_0' .. 'pk_f' marked every conversation read); flipped in R16."""
        for bad in (KOSU, 'pk_0', 'pk_' + KOSU[:13], 'x', 5):
            resp = post(client, '/api/read_status/mark_read',
                        {'type': 'dm', 'conversation_id': bad, 'timestamp': 9})
            assert resp.status_code == 400, bad
        assert markers(db) == {}
        for good in (f'pk_{KOSU.upper()}', f'pk_{ANNA[:12]}', 'name_Kosu'):
            assert post(client, '/api/read_status/mark_read',
                        {'type': 'dm', 'conversation_id': good, 'timestamp': 9}).status_code == 200
        assert markers(db) == {f'dm_pk_{KOSU}': 9, f'dm_pk_{ANNA[:12]}': 9, 'dm_name_Kosu': 9}

    def test_timestamps_are_clamped_to_now(self, client, db):
        import time
        post(client, '/api/read_status/mark_read',
             {'type': 'dm', 'conversation_id': f'pk_{KOSU}', 'timestamp': 9999999999})
        post(client, '/api/read_status/mark_all_read', {'channels': {'0': 9999999999}})
        assert all(v <= time.time() + 61 for v in markers(db).values())

    def test_mark_all_read(self, client, db):
        db.mark_read('chan_0', 5000)
        resp = post(client, '/api/read_status/mark_all_read',
                    {'channels': {'0': 1000, '3': 2000}})
        assert resp.status_code == 200
        assert markers(db) == {'chan_0': 5000, 'chan_3': 2000}

    def test_mark_all_read_needs_channels(self, client):
        resp = post(client, '/api/read_status/mark_all_read', {'dm': {}})
        assert resp.status_code == 400
        assert resp.get_json()['error'] == 'Missing channels timestamps'

    @pytest.mark.pinned_bug('new-bad-input-500')
    def test_mark_all_read_with_a_list_is_500(self, client, db):
        """A list (no .items()) fails inside read_status and reports 'Failed to save'."""
        resp = post(client, '/api/read_status/mark_all_read', {'channels': [0, 3]})
        assert resp.status_code == 500
        assert resp.get_json() == {'success': False, 'error': 'Failed to save'}
        assert db.get_read_status() == {}

    @pytest.mark.pinned_bug('new-read-markers-partial-write')
    def test_mark_all_read_stops_at_a_bad_value(self, client, db):
        """Rows before the bad entry are kept (one connection per channel, no transaction)."""
        resp = post(client, '/api/read_status/mark_all_read',
                    {'channels': {'0': 1000, '1': 'x', '2': 3000}})
        assert resp.status_code == 500
        assert markers(db) == {'chan_0': 1000}

    def test_mute_and_unmute(self, client, db):
        db.mark_read('chan_2', 77)
        db.set_channel_notify(2, False, 'p1')
        assert post(client, '/api/channels/2/mute', {'muted': True}).status_code == 200
        assert client.get('/api/channels/muted').get_json() == {'success': True, 'muted_channels': [2]}
        row = db.get_read_status()['chan_2']
        assert (row['last_seen_ts'], row['is_muted'], row['notify_profile']) == (77, 1, None)
        assert post(client, '/api/channels/2/mute', {'muted': False}).status_code == 200
        assert db.get_muted_channels() == []

    def test_mute_needs_muted_field(self, client):
        resp = post(client, '/api/channels/2/mute', {})
        assert resp.status_code == 400

    def test_mute_is_truthy_not_boolean(self, client, db):
        post(client, '/api/channels/2/mute', {'muted': 'no'})
        assert db.get_muted_channels() == [2]

    def test_favourite(self, client, db):
        assert post(client, '/api/channels/4/favorite', {'favorite': True}).status_code == 200
        assert client.get('/api/channels/favorites').get_json()['favorite_channels'] == [4]
        assert db.get_read_status()['chan_4']['last_seen_ts'] == 0

    def test_notifications_route(self, client, db):
        resp = client.put('/api/channels/1/notifications', json={'mode': 'muted'})
        assert resp.status_code == 200
        assert db.get_muted_channels() == [1]
        resp = client.put('/api/channels/1/notifications', json={'mode': 'profile', 'profile_id': 'nope'})
        assert resp.status_code == 404
        assert db.get_muted_channels() == [1]  # unchanged on refusal
        resp = client.put('/api/channels/1/notifications', json={'mode': 'all'})
        assert resp.status_code == 200
        assert db.get_muted_channels() == []
        assert client.put('/api/channels/1/notifications', json={'mode': 'loud'}).status_code == 400


# ============================================================================
# Channel unread counts: GET /api/messages/updates
# ============================================================================

@pytest.fixture
def channels(db):
    db.upsert_channel(0, 'Public', '8b3387e9c5cdea6ac9e5edbaa115cd72')
    db.upsert_channel(1, '#mcwebui', '01' * 16)
    db.upsert_channel(2, '#quiet', '02' * 16)
    return db


@pytest.fixture
def now():
    return int(time.time())


class TestChannelUnreadCounts:
    def test_counts_messages_newer_than_the_clients_last_seen(self, client, channels, now):
        db = channels
        for i, ts in enumerate([now - 300, now - 200, now - 100]):
            db.insert_channel_message(0, 'Kosu', f'msg {i}', ts)
        db.insert_channel_message(1, 'Anna', 'on webui', now - 50)
        body, ch = updates(client, {'0': now - 200, '1': now - 50})
        # strict '>': the message AT last_seen is read
        assert (ch[0]['unread_count'], ch[0]['has_updates']) == (1, True)
        assert (ch[1]['unread_count'], ch[1]['has_updates']) == (0, False)
        assert (ch[2]['unread_count'], ch[2]['has_updates'], ch[2]['latest_timestamp']) == (0, False, 0)
        assert body['total_unread'] == 1
        assert ch[0]['latest_timestamp'] == now - 100
        assert ch[0]['last_message_preview'] == 'msg 2'
        assert ch[0]['last_message_time'] == now - 100

    def test_no_last_seen_means_everything_is_unread(self, client, channels, now):
        channels.insert_channel_message(0, 'Kosu', 'a', now - 10)
        channels.insert_channel_message(0, 'Kosu', 'b', now - 5)
        body, ch = updates(client)
        assert ch[0]['unread_count'] == 2 and body['total_unread'] == 2

    # unread counts come from the last_seen the client sends, not from the
    # server-side marker (audit section 7: should be computed from the shared marker)
    @pytest.mark.pinned_bug('audit-7-client-last-seen')
    def test_server_marker_is_ignored(self, client, channels, now):
        channels.insert_channel_message(0, 'Kosu', 'a', now - 10)
        channels.mark_read('chan_0', now)
        body, ch = updates(client)
        assert ch[0]['unread_count'] == 1 and body['total_unread'] == 1
        body, ch = updates(client, {'0': 0})
        assert ch[0]['unread_count'] == 1

    def test_muted_channel_keeps_its_count_but_not_in_total(self, client, channels, now):
        channels.insert_channel_message(1, 'Kosu', 'a', now - 10)
        channels.insert_channel_message(0, 'Kosu', 'b', now - 10)
        channels.set_channel_muted(1, True)
        body, ch = updates(client)
        assert ch[1]['unread_count'] == 1 and ch[1]['has_updates'] is True
        assert body['total_unread'] == 1
        assert body['muted_channels'] == [1]

    @pytest.mark.pinned_bug('new-own-messages-unread')
    def test_own_messages_count_as_unread(self, client, channels, now):
        channels.insert_channel_message(0, 'MarWoj', 'sent by me', now - 10, is_own=True)
        body, ch = updates(client)
        assert ch[0]['unread_count'] == 1

    def test_blocked_senders_do_not_count(self, client, channels, now):
        channels.insert_channel_message(0, 'SpamBot', 'buy now', now - 5)
        channels.insert_channel_message(0, 'Kosu', 'hi', now - 20)
        channels.set_name_blocked('SpamBot', True)
        body, ch = updates(client)
        assert ch[0]['unread_count'] == 1
        # the blocked message is not the preview either
        assert ch[0]['last_message_preview'] == 'hi'

    def test_only_the_last_seven_days(self, client, channels, now):
        channels.insert_channel_message(0, 'Kosu', 'old', now - 8 * 86400)
        channels.insert_channel_message(0, 'Kosu', 'new', now - 6 * 86400)
        body, ch = updates(client)
        assert ch[0]['unread_count'] == 1

    @pytest.mark.pinned_bug('new-updates-unknown-slot-dropped')
    def test_messages_in_an_unknown_slot_are_dropped(self, client, channels, now):
        channels.insert_channel_message(5, 'Kosu', 'ghost slot', now - 10)
        body, ch = updates(client)
        assert set(ch) == {0, 1, 2}
        assert body['total_unread'] == 0

    def test_no_channels_falls_back_to_public(self, client, db, now):
        db.insert_channel_message(0, 'Kosu', 'a', now - 10)
        db.insert_channel_message(1, 'Kosu', 'b', now - 10)
        body, ch = updates(client)
        assert [(c['index'], c['name']) for c in body['channels']] == [(0, 'Public')]
        assert body['total_unread'] == 1

    @pytest.mark.parametrize('raw', ['not-json', '{"0":"abc"}', '{"x":1}'])
    def test_malformed_last_seen_counts_everything(self, client, channels, now, raw):
        channels.insert_channel_message(0, 'Kosu', 'a', now - 10)
        body, ch = updates(client, raw=raw)
        assert ch[0]['unread_count'] == 1

    @pytest.mark.pinned_bug('new-bad-input-500')
    def test_last_seen_list_is_a_500(self, client, channels, now):
        """A JSON list has no .items(): AttributeError escapes the parse guard."""
        resp = client.get('/api/messages/updates?last_seen=[1,2]')
        assert resp.status_code == 500
        assert resp.get_json()['success'] is False

    def test_profile_channel_counts_only_matching_messages(self, client, channels, now):
        from app import notify_profiles
        profile_id = 'p-kosu'
        channels.set_setting_json(notify_profiles.SETTING_KEY, [{
            'id': profile_id, 'name': 'Kosu', 'match': 'any',
            'rules': [{'type': 'text', 'value': 'kosu'}]}])
        channels.set_channel_notify(1, False, profile_id)
        channels.insert_channel_message(1, 'Anna', 'hello kosu', now - 10)
        channels.insert_channel_message(1, 'Anna', 'hello all', now - 9)
        body, ch = updates(client)
        assert ch[1]['unread_count'] == 1
        assert body['channel_notify_profiles'] == {'1': profile_id}

    def test_profile_that_no_longer_exists_counts_everything(self, client, channels, now):
        channels.set_channel_notify(1, False, 'deleted-profile')
        channels.insert_channel_message(1, 'Anna', 'a', now - 10)
        channels.insert_channel_message(1, 'Anna', 'b', now - 9)
        body, ch = updates(client)
        assert ch[1]['unread_count'] == 2


# ============================================================================
# DM unread counts: GET /api/dm/updates
# ============================================================================

@pytest.fixture
def dms(db, now):
    db.upsert_contact(KOSU, 'Kosu', type=1, source='device')
    db.upsert_contact(ANNA, 'Anna', type=1, source='device')
    db.insert_direct_message(KOSU, 'in', 'k1', now - 300)
    db.insert_direct_message(KOSU, 'out', 'k2', now - 200)
    db.insert_direct_message(KOSU, 'in', 'k3', now - 100)
    db.insert_direct_message(ANNA, 'in', 'a1', now - 50)
    return db


class TestDmUnreadCounts:
    @pytest.mark.pinned_bug('new-own-messages-unread')
    def test_counts_per_conversation(self, client, dms, now):
        body, conv = dm_updates(client, {f'pk_{KOSU}': now - 300})
        # outgoing k2 counts as unread too
        assert conv[f'pk_{KOSU}'] == {'conversation_id': f'pk_{KOSU}', 'display_name': 'Kosu',
                                      'unread_count': 2, 'latest_timestamp': now - 100}
        assert conv[f'pk_{ANNA}']['unread_count'] == 1
        assert body['total_unread'] == 3

    def test_read_conversations_are_omitted(self, client, dms, now):
        body, conv = dm_updates(client, {f'pk_{KOSU}': now - 100, f'pk_{ANNA}': now})
        assert conv == {} and body['total_unread'] == 0

    @pytest.mark.pinned_bug('new-own-messages-unread')
    def test_outgoing_messages_count_as_unread(self, client, db, now):
        db.upsert_contact(KOSU, 'Kosu', source='device')
        db.insert_direct_message(KOSU, 'out', 'only mine', now - 10)
        body, conv = dm_updates(client)
        assert conv[f'pk_{KOSU}']['unread_count'] == 1

    @pytest.mark.pinned_bug('audit-7-client-last-seen')
    def test_server_marker_is_ignored(self, client, dms, now):
        dms.mark_read(f'dm_pk_{KOSU}', now)
        body, conv = dm_updates(client)
        assert conv[f'pk_{KOSU}']['unread_count'] == 3

    def test_legacy_name_key_does_not_apply(self, client, dms, now):
        body, conv = dm_updates(client, {'name_Kosu': now})
        assert conv[f'pk_{KOSU}']['unread_count'] == 3

    @pytest.mark.pinned_bug('new-dm-unread-cap-200')
    def test_unread_count_caps_at_200(self, client, db, now):
        """Counted over get_dm_messages(limit=200): a 250-message backlog reads as 200."""
        db.upsert_contact(KOSU, 'Kosu', source='device')
        for i in range(250):
            db.insert_direct_message(KOSU, 'in', f'm{i}', now - 1000 + i)
        body, conv = dm_updates(client)
        assert conv[f'pk_{KOSU}']['unread_count'] == 200
        assert body['total_unread'] == 200

    def test_blocked_contact_and_blocked_name_are_skipped(self, client, dms, now):
        dms.set_contact_blocked(KOSU, True)
        dms.set_name_blocked('Anna', True)
        body, conv = dm_updates(client)
        assert conv == {} and body['total_unread'] == 0

    def test_orphans_are_not_conversations(self, client, db, now):
        db.insert_direct_message(None, 'in', 'from nowhere', now - 10)
        body, conv = dm_updates(client)
        assert conv == {} and body['total_unread'] == 0

    def test_nameless_contact_shows_an_empty_name(self, client, db, now):
        """COALESCE(name, key) only covers a missing row (impossible under the FK); '' stays ''."""
        db.upsert_contact(REPEATER, '', type=2, source='device')
        db.insert_direct_message(REPEATER, 'in', 'x', now - 10)
        body, conv = dm_updates(client)
        assert conv[f'pk_{REPEATER}']['display_name'] == ''

    def test_no_seven_day_window_for_dms(self, client, db, now):
        db.upsert_contact(KOSU, 'Kosu', source='device')
        db.insert_direct_message(KOSU, 'in', 'ancient', now - 400 * 86400)
        body, conv = dm_updates(client)
        assert conv[f'pk_{KOSU}']['unread_count'] == 1

    def test_malformed_last_seen_counts_everything(self, client, dms):
        resp = client.get('/api/dm/updates?last_seen=garbage')
        assert resp.get_json()['total_unread'] == 4


class TestUpdatesByPost:
    """The markers in a JSON body; the GET query stays for older pages."""

    def test_channels_answer_as_with_get(self, client, channels, now):
        channels.insert_channel_message(0, 'Kosu', 'a', now - 100)
        channels.insert_channel_message(0, 'Kosu', 'b', now - 10)
        seen = {'0': now - 50}
        body = post(client, '/api/messages/updates', {'last_seen': seen}).get_json()
        assert body == updates(client, seen)[0] and body['total_unread'] == 1

    def test_dms_answer_as_with_get(self, client, dms, now):
        seen = {f'pk_{KOSU}': now - 300}
        body = post(client, '/api/dm/updates', {'last_seen': seen}).get_json()
        assert body == dm_updates(client, seen)[0] and body['total_unread'] == 3

    def test_more_markers_than_a_url_can_carry(self, client, dms, now):
        seen = {f'pk_{i:064x}': now for i in range(500)}
        seen[f'pk_{ANNA}'] = now
        body = post(client, '/api/dm/updates', {'last_seen': seen}).get_json()
        assert [c['conversation_id'] for c in body['conversations']] == [f'pk_{KOSU}']

    @pytest.mark.parametrize('url', ['/api/messages/updates', '/api/dm/updates'])
    @pytest.mark.parametrize('body', [None, [], {}, {'last_seen': [1, 2]}, {'last_seen': None},
                                      {'last_seen': {'0': None, 'pk_' + '1' * 64: 'x'}}])
    def test_malformed_markers_count_everything(self, client, url, body):
        assert post(client, url, body).status_code == 200
        assert client.post(url, data='{"last_seen": ').status_code == 200

    def test_a_marker_that_is_no_number(self, client, dms):
        for marker in (None, 'x', {}):
            body = post(client, '/api/dm/updates', {'last_seen': {f'pk_{ANNA}': marker}}).get_json()
            assert body['total_unread'] == 4


# ============================================================================
# Contact sync: DeviceManager._sync_contacts_to_db and its callers
# ============================================================================

class TestContactSync:
    @pytest.mark.pinned_bug('new-last-advert-digit-string')
    def test_device_contacts_are_upserted_as_device(self, device, db):
        from tests.fakes import contact
        device.mc.add(contact(KOSU, 'Kosu', out_path='5e34', out_path_len=2,
                              adv_lat=50.5, adv_lon=20.5, flags=1))
        device.mc.add(contact(REPEATER, 'TK Zalesie', type=2))
        device.dm._sync_contacts_to_db()
        kosu = db.get_contact(KOSU)
        assert (kosu['name'], kosu['type'], kosu['flags'], kosu['source']) == ('Kosu', 1, 1, 'device')
        assert (kosu['out_path'], kosu['out_path_len']) == ('5e34', 2)
        assert (kosu['adv_lat'], kosu['adv_lon']) == (50.5, 20.5)
        # last_advert: the device's unix time stored as a digit string (schema says ISO 8601)
        assert kosu['last_advert'] == '1764000000'
        assert db.get_contact(REPEATER)['type'] == 2

    def test_zero_or_missing_last_advert_is_null(self, device, db):
        from tests.fakes import contact
        device.mc.add(contact(KOSU, last_advert=0))
        device.mc.add(contact(ANNA, 'Anna', last_advert=None))
        device.dm._sync_contacts_to_db()
        assert db.get_contact(KOSU)['last_advert'] is None
        assert db.get_contact(ANNA)['last_advert'] is None

    def test_uppercase_device_key_is_stored_lowercase(self, device, db):
        from tests.fakes import contact
        device.mc.add(contact(KOSU.upper()))
        device.dm._sync_contacts_to_db()
        assert db.get_contact(KOSU)['source'] == 'device'
        assert [c['public_key'] for c in db.get_contacts()] == [KOSU]

    def test_stale_device_contacts_are_downgraded_to_advert(self, device, db):
        from tests.fakes import contact
        db.upsert_contact(ANNA, 'Anna', source='device')
        db.upsert_contact(REPEATER, 'TK Zalesie', source='advert')
        with db._connect() as conn:
            conn.execute("INSERT INTO contacts (public_key, name, source) VALUES ('ab' || hex(randomblob(31)), 'Manual', 'manual')")
        device.mc.add(contact(KOSU))
        device.dm._sync_contacts_to_db()
        sources = {c['name']: c['source'] for c in db.get_contacts()}
        assert sources == {'Kosu': 'device', 'Anna': 'advert', 'TK Zalesie': 'advert', 'Manual': 'manual'}

    def test_cached_contact_back_on_device_is_promoted(self, device, db):
        from tests.fakes import contact
        db.upsert_contact(KOSU, 'Kosu', source='advert')
        device.mc.add(contact(KOSU))
        device.dm._sync_contacts_to_db()
        assert db.get_contact(KOSU)['source'] == 'device'

    @pytest.mark.pinned_bug('new-sync-empty-list-no-downgrade')
    def test_empty_device_list_skips_the_downgrade(self, device, db):
        """No contacts on the device -> early return: stale 'device' rows stay 'device'."""
        db.upsert_contact(ANNA, 'Anna', source='device')
        device.dm._sync_contacts_to_db()
        assert db.get_contact(ANNA)['source'] == 'device'

    def test_empty_name_keeps_the_stored_one(self, device, db):
        from tests.fakes import contact
        db.upsert_contact(KOSU, 'Kosu', source='device')
        device.mc.add(contact(KOSU, name=''))
        device.dm._sync_contacts_to_db()
        assert db.get_contact(KOSU)['name'] == 'Kosu'

    def test_flood_on_device_clears_the_stored_path(self, device, db):
        """Was pinned_bug new-sync-flood-keeps-stale-path (J5): the device's path,
        flood included, replaces the stored one."""
        from tests.fakes import contact
        db.upsert_contact(KOSU, 'Kosu', out_path='5e34', out_path_len=2, source='device')
        device.mc.add(contact(KOSU, out_path='', out_path_len=-1))
        device.dm._sync_contacts_to_db()
        kosu = db.get_contact(KOSU)
        assert (kosu['out_path'], kosu['out_path_len']) == ('', -1)
        db.upsert_contact(KOSU, 'Kosu', source='advert')        # says nothing about the path
        db.upsert_contact(ANNA, 'Anna', out_path='5e34', out_path_len=2, source='device')
        db.upsert_contact(ANNA, 'Anna', source='advert')
        assert db.get_contact(KOSU)['out_path_len'] == -1
        assert (db.get_contact(ANNA)['out_path'], db.get_contact(ANNA)['out_path_len']) == ('5e34', 2)

    @pytest.mark.pinned_bug('new-sync-zero-position-overwrites')
    def test_zero_position_overwrites_a_stored_one(self, device, db):
        """(0.0, 0.0) is a valid coordinate, so it replaces a real position; None would not."""
        from tests.fakes import contact
        db.upsert_contact(KOSU, 'Kosu', adv_lat=50.5, adv_lon=20.5, source='device')
        db.upsert_contact(ANNA, 'Anna', adv_lat=51.0, adv_lon=21.0, source='device')
        device.mc.add(contact(KOSU))  # fakes default: 0.0, 0.0
        device.mc.add(contact(ANNA, 'Anna', adv_lat=None, adv_lon=None))
        device.dm._sync_contacts_to_db()
        assert (db.get_contact(KOSU)['adv_lat'], db.get_contact(KOSU)['adv_lon']) == (0.0, 0.0)
        assert (db.get_contact(ANNA)['adv_lat'], db.get_contact(ANNA)['adv_lon']) == (51.0, 21.0)

    def test_type_and_flags_always_follow_the_device(self, device, db):
        from tests.fakes import contact
        db.upsert_contact(KOSU, 'Kosu', type=2, flags=1, source='device')
        device.mc.add(contact(KOSU, type=1, flags=0))
        device.dm._sync_contacts_to_db()
        kosu = db.get_contact(KOSU)
        assert (kosu['type'], kosu['flags']) == (1, 0)

    def test_local_flags_survive(self, device, db):
        from tests.fakes import contact
        db.upsert_contact(KOSU, 'Kosu', source='device')
        db.set_contact_protected(KOSU, True)
        db.set_contact_no_auto_flood(KOSU, True)
        db.set_contact_ignored(KOSU, True)
        device.mc.add(contact(KOSU))
        device.dm._sync_contacts_to_db()
        kosu = db.get_contact(KOSU)
        assert (kosu['is_protected'], kosu['no_auto_flood']) == (1, 1)
        assert db.is_contact_ignored(KOSU)

    def test_sync_keeps_last_seen_and_bumps_lastmod(self, device, db):
        """T1: every reconnect re-synced all contacts and gave them one
        "last seen", which mc-app showed as "5 min ago" on each of them. A
        sync is not hearing a contact; the change feed's lastmod still moves."""
        from tests.fakes import contact
        db.upsert_contact(KOSU, 'Kosu', source='device')
        with db._connect() as conn:
            conn.execute("UPDATE contacts SET last_seen = '2000-01-01 00:00:00', "
                         "lastmod = '2000-01-01 00:00:00'")
        device.mc.add(contact(KOSU))
        device.dm._sync_contacts_to_db()
        kosu = db.get_contact(KOSU)
        assert kosu['last_seen'] == '2000-01-01 00:00:00'
        assert kosu['lastmod'] > '2000-01-01 00:00:00'

    def test_downgrade_bumps_lastmod_only(self, device, db):
        from tests.fakes import contact
        db.upsert_contact(ANNA, 'Anna', source='device')
        with db._connect() as conn:
            conn.execute("UPDATE contacts SET last_seen = '2000-01-01 00:00:00', "
                         "lastmod = '2000-01-01 00:00:00'")
        device.mc.add(contact(KOSU))
        device.dm._sync_contacts_to_db()
        anna = db.get_contact(ANNA)
        assert anna['last_seen'] == '2000-01-01 00:00:00'
        assert anna['lastmod'] > '2000-01-01 00:00:00'

    def test_get_contacts_from_device_refreshes_then_syncs(self, device, db):
        from tests.fakes import contact
        db.upsert_contact(ANNA, 'Anna', source='device')
        device.mc.add(contact(KOSU))
        result = device.dm.get_contacts_from_device()
        assert device.mc.ensure_contacts_calls == [{'follow': True}]
        assert {c['public_key']: c['source'] for c in result} == {KOSU: 'device', ANNA: 'advert'}

    def test_get_contacts_from_device_when_disconnected(self, device, db):
        from tests.fakes import contact
        device.mc.add(contact(KOSU))
        device.dm._connected = False
        assert device.dm.get_contacts_from_device() == []
        assert db.get_contacts() == []
        assert device.mc.ensure_contacts_calls == []

    def test_device_listing_syncs_only_when_dirty(self, device_app, device, db):
        from app.routes import api
        from tests.fakes import contact
        device.mc.add(contact(KOSU))
        device.mc.contacts_dirty = False
        with device_app.app_context():
            ok, listed, _ = api._device_contacts()
        assert ok and set(listed) == {KOSU}
        assert db.get_contacts() == [] and device.mc.ensure_contacts_calls == []

        device.mc.contacts_dirty = True
        with device_app.app_context():
            api._device_contacts()
        assert device.mc.ensure_contacts_calls == [{'follow': True}]
        assert db.get_contact(KOSU)['source'] == 'device'

    def test_contacts_detailed_refresh_route_syncs(self, device_client, device, db):
        from tests.fakes import contact
        db.upsert_contact(ANNA, 'Anna', source='device')
        device.mc.add(contact(KOSU))
        device.mc.contacts_dirty = True
        resp = device_client.get('/api/contacts/detailed?refresh=true')
        assert resp.status_code == 200
        assert [c['public_key'] for c in resp.get_json()['contacts']] == [KOSU]
        assert db.get_contact(KOSU)['source'] == 'device'
        assert db.get_contact(ANNA)['source'] == 'advert'
