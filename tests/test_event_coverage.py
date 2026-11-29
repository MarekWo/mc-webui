"""R12: every Database write appends its event in the same transaction.

The first test is the guard against forgetting: a new write method of the
facade must be listed in app/storage/radio_db/event_map.py (EVENTS,
IN_REPOSITORY or EXEMPT). The rest pin the vocabulary and the cursor rules.
"""
import ast
import sqlite3
from pathlib import Path

import pytest

from app.storage.radio_db.event_map import EVENTS, EXEMPT, IN_REPOSITORY

DATABASE_PY = Path(__file__).resolve().parents[1] / 'app' / 'database.py'
PUB = 'ab' * 32


def facade_writes():
    """Public Database methods that write: their body goes through the writer."""
    tree = ast.parse(DATABASE_PY.read_text(encoding='utf-8'))
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'Database')
    writes = set()
    for fn in cls.body:
        if not isinstance(fn, ast.FunctionDef) or fn.name.startswith('_'):
            continue
        src = ast.unparse(fn)
        if '_writer.call' in src or '_evwrite(' in src or 'sqlite3.connect' in src \
                or '_connect()' in src and ('INSERT' in src or 'UPDATE' in src):
            writes.add(fn.name)
    return writes


def test_every_write_has_its_event_or_a_reason():
    listed = set(EVENTS) | set(IN_REPOSITORY) | set(EXEMPT)
    missing = sorted(facade_writes() - listed)
    assert not missing, f'writes with no event in event_map.py: {missing}'
    assert not set(EVENTS) & set(IN_REPOSITORY) and not set(EVENTS) & set(EXEMPT)


def test_events_map_entries_go_through_evwrite():
    src = DATABASE_PY.read_text(encoding='utf-8')
    assert [n for n in EVENTS if f"_evwrite('{n}'" not in src] == []


@pytest.fixture
def log(db):
    published = []
    db.attach_event_sink(published.append)
    db.published = published
    return db


def types(db, since=None):
    return [(e['type'], e['id']) for e in db.read_events(since).events]


class TestVocabulary:
    def test_channel_message_carries_its_conversation(self, log):
        log.upsert_channel(1, '#test', 'aa' * 16)
        mid = log.insert_channel_message(1, 'Kosu', 'hi', 1)
        page = log.read_events(log.event_cursor().split('.')[0] + '.0')
        msg = [e for e in page.events if e['type'] == 'message.added'][0]
        assert msg['id'] == str(mid) and msg['conversation'].startswith('c:k')

    def test_an_identical_advert_is_not_news(self, log):
        log.upsert_contact(PUB, 'Kosu', source='advert', last_advert='100')
        start = log.event_cursor()
        log.upsert_contact(PUB, 'Kosu', source='advert', last_advert='200')
        assert log.read_events(start).events == []
        log.upsert_contact(PUB, 'Kosu 2', source='advert')
        assert types(log, start) == [('contact.changed', PUB)]

    def test_a_read_marker_moves_only_forward(self, log):
        log.mark_read('chan_0', 100)
        start = log.event_cursor()
        log.mark_read('chan_0', 50)          # monotonic: no change, no event
        assert log.read_events(start).events == []
        log.mark_read('chan_0', 150)
        assert types(log, start) == [('read_marker.moved', 'chan_0')]

    def test_echoes_coalesce_per_message(self, log):
        mid = log.insert_channel_message(0, 'me', 'x', 1, pkt_payload='p1', is_own=True)
        start = log.event_cursor()
        for path in ('aa', 'bb', 'cc'):
            log.insert_echo(pkt_payload='p1', path=path)
        assert types(log, start) == [('message.echoes_changed', str(mid))]
        assert [e['type'] for e in log.published[-3:]] == ['message.echoes_changed'] * 3

    def test_dm_with_retry_and_delivery(self, log):
        log.upsert_contact(PUB, 'Kosu', source='device')
        start = log.event_cursor()
        dm_id = log.insert_dm_with_retry(
            dict(contact_pubkey=PUB, direction='out', content='hi', timestamp=1, expected_ack='a1'),
            dict(boot_id='b', code='a1', now=1))
        log.dm_retry_confirm(dm_id, 'a1', 'ack', 2, ack={})
        assert types(log, start) == [('message.added', str(dm_id)), ('message.updated', str(dm_id))]
        assert log.read_events(start).events[0]['conversation'] == f'd:{PUB}'

    def test_secrets_never_reach_the_log(self, log):
        log.add_repeater(PUB)
        log.set_repeater_password(PUB, 'hunter2')
        log.set_setting('analyzer_letsmesh_seeded', '1')
        page = log.read_events(log.event_cursor().split('.')[0] + '.0')
        assert 'hunter2' not in str(page.events)
        assert not [e for e in page.events if e['id'] == 'analyzer_letsmesh_seeded']


class TestCursor:
    def test_resync_cases(self, log):
        log.mark_read('chan_0', 1)
        head = log.event_cursor()
        log_id, seq = head.split('.')
        assert log.read_events(None).resync_required
        assert log.read_events('garbage').resync_required
        assert log.read_events(f'other.{seq}').resync_required
        assert log.read_events(f'{log_id}.{int(seq) + 5}').resync_required
        page = log.read_events(head)
        assert (page.events, page.cursor, page.resync_required) == ([], head, False)

    def test_paging(self, log):
        start = log.event_cursor()
        for i in range(5):
            log.mark_read(f'chan_{i}', 10)
        page = log.read_events(start, limit=2)
        assert len(page.events) == 2 and page.more
        rest = log.read_events(page.cursor, limit=10)
        assert len(rest.events) == 3 and not rest.more

    def test_a_pruned_cursor_asks_for_a_resync(self, log):
        start = log.event_cursor()
        log.mark_read('chan_0', 10)
        log.cleanup_old_messages(days=90, days_events=-1)     # everything is "old"
        assert log.read_events(start).resync_required
        assert not log.read_events(log.event_cursor()).resync_required

    def test_a_rolled_back_write_publishes_nothing(self, log):
        log.create_region('#waw', 'aa' * 16)
        before = len(log.published)
        with pytest.raises(sqlite3.IntegrityError):
            log.create_region('#waw', 'aa' * 16)
        assert len(log.published) == before

    def test_append_off_the_writer_is_refused(self, log):
        from app.storage.radio_db.events import EventOffWriter
        with pytest.raises(EventOffWriter):
            with log._provider.transaction() as conn:
                log.events.append(conn, 'x', 'y', 1)


class TestR16:
    """Live events carry their log id; read markers name their conversation;
    retention says up to when it pruned."""

    def test_live_and_read_events_carry_the_log_id(self, log):
        from app.storage.radio_db.events import cursor_of
        start = log.event_cursor()
        log.mark_read('chan_0', 10)
        live = log.published[-1]
        assert live['log'] == start.split('.')[0]
        assert cursor_of(live) == log.event_cursor()
        read = log.read_events(start).events[0]
        assert cursor_of(read) == cursor_of(live)
        assert log.read_events(cursor_of(read)).events == []

    def test_the_log_id_cache_follows_a_repointed_file(self, log, tmp_path):
        from app.database import Database
        other = Database(tmp_path / 'other' / 'mc.db')
        other_log = other.event_cursor().split('.')[0]
        other.close()
        log.mark_read('chan_0', 10)
        first = log.published[-1]['log']
        log.db_path = tmp_path / 'other' / 'mc.db'
        log.mark_read('chan_0', 20)
        assert log.published[-1]['log'] == other_log != first

    def test_channel_read_marker_names_the_channel(self, log):
        log.upsert_channel(1, '#test', 'aa' * 16)
        start = log.event_cursor()
        log.mark_read('chan_1', 100)
        ev = log.read_events(start).events[0]
        assert ev['id'] == 'chan_1' and ev['conversation'].startswith('c:k')
        assert ev['data'] == {'ts': 100}
        log.mark_read('chan_1', 50)                 # never back: the event keeps 100
        assert log.read_events(start).events[0]['data'] == {'ts': 100}

    def test_dm_read_markers(self, log):
        log.upsert_contact(PUB, 'Kosu', source='device')
        log.upsert_contact('ac' * 32, 'Other', source='device')
        start = log.event_cursor()
        log.mark_read(f'dm_pk_{PUB}', 1)
        log.mark_read(f'dm_pk_{PUB[:12]}', 2)       # a unique prefix
        log.mark_read('dm_pk_a', 3)                 # ambiguous: two contacts
        log.mark_read('dm_pk_zz%', 4)               # not hex
        log.mark_read('chan_9', 5)                  # empty slot
        log.mark_read('dm_name_Kosu', 6)            # legacy key
        convs = {e['id']: e['conversation'] for e in log.read_events(start).events}
        assert convs == {f'dm_pk_{PUB}': f'd:{PUB}', f'dm_pk_{PUB[:12]}': f'd:{PUB}',
                         'dm_pk_a': None, 'dm_pk_zz%': None, 'chan_9': None,
                         'dm_name_Kosu': None}

    def test_pruned_carries_its_cutoffs(self, log):
        from datetime import datetime, timedelta

        def cutoff(days):     # as maintenance.py computes it (local time, DST included)
            return int((datetime.now() - timedelta(days=days)).timestamp())
        log.upsert_contact(PUB, 'Kosu', source='device')
        log.insert_channel_message(0, 'old', 'x', 1)
        log.insert_direct_message(PUB, 'in', 'y', 1)
        start = log.event_cursor()
        log.cleanup_old_messages(days=7, include_dms=True, days_dms=30)
        ev = [e for e in log.read_events(start).events if e['type'] == 'messages.pruned'][0]
        assert ev['data']['channel_messages'] == 1 and ev['data']['direct_messages'] == 1
        assert abs(ev['data']['channel_before'] - cutoff(7)) <= 5
        assert abs(ev['data']['dm_before'] - cutoff(30)) <= 5
