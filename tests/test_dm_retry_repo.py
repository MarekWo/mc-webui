"""R11: persisted DM retry state (app/storage/radio_db/dm_retries.py)."""
import pytest

PUB = 'ab' * 32
NOW = 1_800_000_000


@pytest.fixture
def dm_id(db):
    db.upsert_contact(PUB, 'Kosu', source='device')
    return db.insert_dm_with_retry(
        dict(contact_pubkey=PUB, direction='out', content='hi', timestamp=NOW, expected_ack='a1'),
        dict(boot_id='boot1', code='a1', now=NOW, max_attempts=4))


def test_start_opens_the_retry_and_its_first_code(db, dm_id):
    row = db.get_dm_retry(dm_id)
    assert (row['state'], row['attempt'], row['max_attempts'], row['boot_id']) == ('active', 1, 4, 'boot1')
    assert db.dm_retry_open_codes(NOW) == {'a1': dm_id}
    assert db.dm_retry_lookup_code('a1', NOW)['dm_id'] == dm_id


def test_confirm_is_idempotent_and_sets_the_dm_row(db, dm_id):
    db.dm_retry_add_code(dm_id, 'a2', 2, 'abcd', 2, NOW + 5)
    assert db.dm_retry_confirm(dm_id, 'a2', 'ack', NOW + 6, ack={'snr': 5.5}, attempt=2,
                               max_attempts=4, path='abcd', hash_size=2) is True
    assert db.dm_retry_confirm(dm_id, 'a2', 'ack', NOW + 7, ack={'snr': 5.5}) is False
    dm = db.get_dm_by_id(dm_id)
    assert (dm['delivery_status'], dm['delivery_attempt'], dm['delivery_path']) == ('delivered', 2, 'abcd')
    assert db.get_ack_for_dm('a2')['snr'] == 5.5
    assert db.get_dm_retry(dm_id)['confirmed_by'] == 'ack'
    assert db.dm_retry_open_codes(NOW + 8) == {}


def test_failed_reopens_only_inside_the_accept_window(db, dm_id):
    assert db.dm_retry_finish(dm_id, 'failed', NOW + 10, accept_until=NOW + 70) is True
    assert db.get_dm_by_id(dm_id)['delivery_status'] == 'failed'
    assert db.dm_retry_lookup_code('a1', NOW + 80) is None
    assert db.dm_retry_confirm(dm_id, 'a1', 'ack', NOW + 80, ack={}) is False
    assert db.dm_retry_confirm(dm_id, 'a1', 'ack', NOW + 60, ack={}) is True
    assert db.get_dm_by_id(dm_id)['delivery_status'] == 'delivered'


def test_finish_only_closes_an_active_retry(db, dm_id):
    db.dm_retry_confirm(dm_id, 'a1', 'ack', NOW, ack={})
    assert db.dm_retry_finish(dm_id, 'cancelled', NOW, accept_until=None) is False
    assert db.get_dm_by_id(dm_id)['delivery_status'] == 'delivered'


def test_left_over_skips_the_live_boot(db, dm_id):
    assert db.dm_retry_left_over('boot1') == []
    [row] = db.dm_retry_left_over('boot2')
    assert (row['dm_id'], row['contact_pubkey'], row['expected_ack']) == (dm_id, PUB, 'a1')


def test_oldest_open_for_contact(db, dm_id):
    assert db.dm_retry_oldest_open_for_contact(PUB.upper(), NOW)['dm_id'] == dm_id


def test_rows_go_with_the_dm(db, dm_id):
    with db._connect() as conn:
        conn.execute('PRAGMA foreign_keys = ON')
        conn.execute('DELETE FROM direct_messages WHERE id = ?', (dm_id,))
    assert db.get_dm_retry(dm_id) is None
    assert db.dm_retry_open_codes(NOW) == {}


def test_retention_prunes_finished_retries(db, dm_id):
    import time
    old = int(time.time()) - 40 * 86400   # retention cutoffs use the real clock
    db.dm_retry_finish(dm_id, 'failed', old, accept_until=old + 60)
    db.cleanup_old_messages(days=90, include_diagnostics=True, days_diagnostics=30)
    assert db.get_dm_retry(dm_id) is None
