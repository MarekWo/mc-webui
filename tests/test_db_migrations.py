"""
Migration tests from real old database files (v3 stage 2, audit T12).

Each fixture under tests/fixtures/db/ is the schema a given mc-webui revision
left in a freshly created file: that revision's app/schema.sql verbatim plus
the ALTERs its own Database._run_migrations applied (see the file headers; when
generated, each replay was checked against the old Database class itself).
Seed rows are written into the OLD schema with plain sqlite3, then the current
Database opens the file. That is exactly what happens when a user upgrades.

Revisions covered (two pre-tag commits, four releases):

    2026-03-01_e98acf6   first v2 schema (no _run_migrations yet)
    2026-03-28_bd59826   main at v2 launch (no_auto_flood, 4 delivery columns)
    v2.1.0               first SemVer release
    v2.14.0              contact_paths dedupe + unique index
    v2.16.0              read_status.notify_profile
    v2.19.0              latest release (= current schema)

Characterization: freezes what the upgrade does today, oddities included.
"""

import contextlib
import json
import re
import sqlite3
from pathlib import Path

import pytest

from app.database import Database, RADIO_MIGRATIONS, SCHEMA_FILE
from app.domain.ids import channel_id

pytestmark = pytest.mark.characterization

FIXTURES = Path(__file__).parent / 'fixtures' / 'db'

KOSU = '4563b1621b58000102030405060708090a0b0c0d0e0f101112131415161718ff'
REPEATER = 'df2027d3f2ef000102030405060708090a0b0c0d0e0f101112131415161718ee'
SELF_KEY = '9cebbd27aa0011223344556677889900aabbccddeeff00112233445566778899'

SEED_CORE = 'seed_01_core.sql'
SEED_0328 = 'seed_02_since_2026-03-28.sql'
SEED_DUP = 'seed_02b_pre_v2.14_duplicate_path.sql'
SEED_210 = 'seed_03_since_v2.1.0.sql'
SEED_216 = 'seed_04_since_v2.16.0.sql'
SEED_218 = 'seed_05_since_v2.18.0.sql'

#: fixture label -> seed files that fit its schema, in order
ERAS = {
    '2026-03-01_e98acf6': [SEED_CORE],
    '2026-03-28_bd59826': [SEED_CORE, SEED_0328, SEED_DUP],
    'v2.1.0': [SEED_CORE, SEED_0328, SEED_DUP, SEED_210],
    'v2.14.0': [SEED_CORE, SEED_0328, SEED_210],
    'v2.16.0': [SEED_CORE, SEED_0328, SEED_210, SEED_216],
    'v2.19.0': [SEED_CORE, SEED_0328, SEED_210, SEED_216, SEED_218],
    # v3 development schema (R11 added dm_retries, dm_ack_codes); becomes 3.0.0's
    'v3.0-dev': [SEED_CORE, SEED_0328, SEED_210, SEED_216, SEED_218],
}
LABELS = list(ERAS)
OLDEST, LATEST = LABELS[0], LABELS[-1]

#: what the versioned migrations after the baseline add (0002 rooms, R18; 0003 send_requests; 0004 device_info; 0005 observer broker preset; 0006 echo_state, T25; 0007 DM echoes, T23)
POST_BASELINE_TABLES = {'rooms', 'send_requests'}
POST_BASELINE_COLUMNS = {('direct_messages', 'author_prefix'), ('device', 'device_info'),
                         ('observer_brokers', 'preset'),
                         ('channel_messages', 'echo_state'), ('channel_messages', 'auto_resent'),
                         ('echoes', 'dm_id'), ('echoes', 'rssi')}
POST_BASELINE_INDEXES = {'idx_echoes_dm_id'}


def has_seed(label, seed):
    return seed in ERAS[label]


# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------

def _sql(name):
    return (FIXTURES / name).read_text(encoding='utf-8')


def build_old_file(path: Path, label: str, seed: bool = True) -> Path:
    """An old release's database file at ``path``: its schema, then its rows."""
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.executescript(_sql(f'schema_{label}.sql'))
        if seed:
            for name in ERAS[label]:
                conn.executescript(_sql(name))
        conn.commit()
    return path


def _norm(sql):
    return re.sub(r'\s+', ' ', sql or '').strip()


def shape(path: Path) -> dict:
    """Everything about a file's schema that a migration can get wrong.

    Table SQL text is left out on purpose: ALTER TABLE rewrites it, so an
    upgraded file never matches a fresh one textually.
    """
    with contextlib.closing(sqlite3.connect(path)) as conn:
        objects = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master "
            "WHERE name NOT LIKE 'sqlite_%'").fetchall()
        tables = sorted(n for t, n, _, _ in objects if t == 'table')
        columns = {
            t: {r[1]: (r[2], r[3], r[4], r[5])  # type, notnull, default, pk
                for r in conn.execute(f"PRAGMA table_info('{t}')")}
            for t in tables
        }
        order = {t: [r[1] for r in conn.execute(f"PRAGMA table_info('{t}')")]
                 for t in tables}
        fks = {t: sorted(tuple(r[2:]) for r in conn.execute(f"PRAGMA foreign_key_list('{t}')"))
               for t in tables}
        indexes = {}
        for t in tables:
            for r in conn.execute(f"PRAGMA index_list('{t}')"):
                name, unique, origin, partial = r[1], r[2], r[3], r[4]
                cols = [c[2] for c in conn.execute(f"PRAGMA index_info('{name}')")]
                indexes[name] = (t, unique, origin, partial, tuple(cols))
        index_sql = {n: _norm(s) for t, n, _, s in objects if t == 'index' and s}
        triggers = {n: (tbl, _norm(s)) for t, n, tbl, s in objects if t == 'trigger'}
        views = sorted(n for t, n, _, _ in objects if t == 'view')
    return {'tables': tables, 'columns': columns, 'order': order, 'fks': fks,
            'indexes': indexes, 'index_sql': index_sql, 'triggers': triggers,
            'views': views}


def counts(path: Path) -> dict:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' AND name NOT LIKE '%_fts%'")]
        return {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}


def query(path: Path, sql, params=()):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql, params)]


@pytest.fixture(scope='module')
def fresh_shape(tmp_path_factory):
    """The schema today's code creates in an empty file."""
    path = tmp_path_factory.mktemp('fresh') / 'fresh.db'
    Database(path)
    return shape(path)


@pytest.fixture(params=LABELS)
def label(request):
    return request.param


@pytest.fixture
def upgraded(tmp_path, label):
    """(label, path, row counts before) after the current Database opened an old file."""
    path = build_old_file(tmp_path / 'mc_9cebbd27.db', label)
    before = counts(path)
    db = Database(path)
    return label, db, before


# ----------------------------------------------------------------------------
# Upgraded schema = fresh schema
# ----------------------------------------------------------------------------

class TestUpgradedSchema:
    def test_tables_match_fresh(self, upgraded, fresh_shape):
        _, db, _ = upgraded
        assert shape(db.db_path)['tables'] == fresh_shape['tables']

    def test_columns_match_fresh(self, upgraded, fresh_shape):
        """Name, type, NOT NULL, default and pk of every column, per table."""
        _, db, _ = upgraded
        assert shape(db.db_path)['columns'] == fresh_shape['columns']

    @pytest.mark.pinned_bug('new-stale-list-fks-no-cascade')
    def test_foreign_keys_match_fresh_except_pre_april_lists(self, upgraded, fresh_shape):
        """Files that got ignored_contacts/blocked_contacts before 8ccb310 (2026-04-15)
        keep their FKs without ON DELETE CASCADE: CREATE TABLE IF NOT EXISTS never
        rebuilds a table, and no migration does either."""
        label, db, _ = upgraded
        got = shape(db.db_path)['fks']
        stale = {'ignored_contacts', 'blocked_contacts'} if label == '2026-03-28_bd59826' else set()
        differs = {t for t in fresh_shape['fks'] if got[t] != fresh_shape['fks'][t]}
        assert differs == stale
        for table in stale:
            # (table, from, to, on_update, on_delete, match)
            assert got[table] == [('contacts', 'public_key', 'public_key', 'NO ACTION', 'NO ACTION', 'NONE')]
            assert fresh_shape['fks'][table][0][4] == 'CASCADE'

    def test_hard_delete_of_ignored_contact_works_despite_stale_fk(self, upgraded):
        """hard_delete_contact deletes the list rows first, so the old FK never fires."""
        label, db, _ = upgraded
        db.set_contact_ignored(REPEATER, True)
        db.set_contact_blocked(REPEATER, True)
        assert db.hard_delete_contact(REPEATER) is True
        assert db.get_contact(REPEATER) is None
        assert REPEATER not in db.get_ignored_keys() | db.get_blocked_keys()

    @pytest.mark.pinned_bug('new-stale-list-fks-no-cascade')
    def test_raw_contact_delete_fails_on_stale_fk(self, upgraded):
        """Any future delete path that skips the manual clean-up breaks only on old files."""
        label, db, _ = upgraded
        db.set_contact_ignored(REPEATER, True)
        if label == '2026-03-28_bd59826':
            with pytest.raises(sqlite3.IntegrityError):
                with db._connect() as conn:
                    conn.execute("DELETE FROM contacts WHERE public_key = ?", (REPEATER,))
        else:
            with db._connect() as conn:
                conn.execute("DELETE FROM contacts WHERE public_key = ?", (REPEATER,))
            assert REPEATER not in db.get_ignored_keys()

    def test_indexes_match_fresh(self, upgraded, fresh_shape):
        """Names, uniqueness, partial flag, columns - and the CREATE INDEX text."""
        _, db, _ = upgraded
        got = shape(db.db_path)
        assert got['indexes'] == fresh_shape['indexes']
        assert got['index_sql'] == fresh_shape['index_sql']
        assert 'idx_cp_unique' in got['indexes']
        assert got['indexes']['idx_cp_unique'][1] == 1  # unique

    def test_triggers_match_fresh(self, upgraded, fresh_shape):
        _, db, _ = upgraded
        got = shape(db.db_path)['triggers']
        assert got == fresh_shape['triggers']
        assert set(got) == {'cm_fts_insert', 'cm_fts_delete', 'cm_fts_update',
                            'dm_fts_insert', 'dm_fts_delete', 'dm_fts_update'}

    def test_column_order_differs_where_alter_appended(self, upgraded, fresh_shape):
        """ALTER TABLE appends, so old files keep a different column order.

        Harmless today (every read is by name, ``SELECT *`` into dicts), but
        anything positional (a bulk copy, ``INSERT ... SELECT *``) would break.
        """
        label, db, _ = upgraded
        got = shape(db.db_path)['order']
        expected_diff = {
            '2026-03-01_e98acf6': {'channel_messages', 'read_status'},
            '2026-03-28_bd59826': {'channel_messages', 'read_status'},
            'v2.1.0': {'read_status'},
            'v2.14.0': {'read_status'},
            'v2.16.0': set(),
            'v2.19.0': set(),
            'v3.0-dev': set(),
        }[label]
        differs = {t for t in fresh_shape['order'] if got[t] != fresh_shape['order'][t]}
        assert differs == expected_diff
        if 'read_status' in differs:
            assert got['read_status'][-1] == 'notify_profile'
        if 'channel_messages' in differs:
            # raw_packet (2.x) then channel_id (R12) were appended, then
            # echo_state and auto_resent (0006, T25)
            assert got['channel_messages'][-4:] == ['raw_packet', 'channel_id',
                                                    'echo_state', 'auto_resent']

    def test_latest_release_open_adds_only_the_versioned_migrations(self, tmp_path):
        """Opening a file of the newest fixture (the baseline shape) adds what the
        migrations after the baseline create, and nothing else."""
        path = build_old_file(tmp_path / 'mc_9cebbd27.db', LATEST)
        before = shape(path)
        Database(path)
        after = shape(path)
        assert set(after['tables']) - set(before['tables']) == POST_BASELINE_TABLES
        added = {(t, c) for t, cols in after['columns'].items() if t in before['columns']
                 for c in cols if c not in before['columns'][t]}
        assert added == POST_BASELINE_COLUMNS
        assert {n: i for n, i in after['indexes'].items()
                if i[0] not in POST_BASELINE_TABLES and n not in POST_BASELINE_INDEXES} \
            == before['indexes']
        assert {n: q for n, q in after['index_sql'].items()
                if n not in POST_BASELINE_INDEXES} == before['index_sql']
        for key in ('triggers', 'views'):
            assert after[key] == before[key]

    def test_second_open_changes_nothing(self, upgraded):
        _, db, before = upgraded
        first = shape(db.db_path)
        rows = counts(db.db_path)
        Database(db.db_path)
        assert shape(db.db_path) == first
        assert counts(db.db_path) == rows

    def test_empty_old_file_upgrades_too(self, tmp_path, label, fresh_shape):
        path = build_old_file(tmp_path / 'mc_9cebbd27.db', label, seed=False)
        Database(path)
        got = shape(path)
        assert got['columns'] == fresh_shape['columns']
        assert got['indexes'] == fresh_shape['indexes']


# ----------------------------------------------------------------------------
# Data survives
# ----------------------------------------------------------------------------

class TestDataSurvives:
    def test_row_counts_unchanged(self, upgraded):
        label, db, before = upgraded
        after = counts(db.db_path)
        expected = dict(before)
        # tables the old schema did not have come in empty
        for table in set(after) - set(before):
            expected[table] = 0
        # R12: the log id and the two channel-id backfill markers
        expected['sync_state'] = 3
        if has_seed(label, SEED_DUP):
            expected['contact_paths'] -= 1  # the duplicate route is collapsed
        assert after == expected

    def test_device_row(self, upgraded):
        _, db, _ = upgraded
        info = db.get_device_info()
        assert info['public_key'] == SELF_KEY
        assert info['name'] == 'MarWoj Test'
        assert json.loads(info['self_info'])['tx_power'] == 22

    def test_contacts(self, upgraded):
        _, db, _ = upgraded
        kosu = db.get_contact(KOSU)
        assert kosu['name'] == 'Kosu'
        assert kosu['source'] == 'device'
        assert kosu['is_protected'] == 1
        assert kosu['out_path'] == '5e34' and kosu['out_path_len'] == 2
        assert kosu['last_advert'] == '1764000000'
        assert kosu['adv_lat'] == pytest.approx(50.866005)
        assert db.get_contact_by_prefix('df2027d3')['name'] == 'TK Zalesie'
        assert db.get_contact_by_name('TK Zalesie')['source'] == 'advert'
        assert {c['public_key'] for c in db.get_contacts()} == {KOSU, REPEATER}
        assert db.get_protected_keys() == {KOSU}

    def test_channels(self, upgraded):
        _, db, _ = upgraded
        channels = {c['idx']: c for c in db.get_channels()}
        assert channels[0]['name'] == 'Public'
        assert channels[1]['secret'] == '0123456789abcdef0123456789abcdef'

    def test_channel_messages(self, upgraded):
        _, db, _ = upgraded
        public = db.get_channel_messages(channel_idx=0)
        assert [m['content'] for m in public] == ['hello public mesh', 'own reply on public']
        assert public[1]['is_own'] == 1
        assert db.get_channel_message_by_id(3)['raw_json'].startswith('{"type": "CHAN"')
        assert len(db.get_channel_messages(limit=None)) == 3

    def test_direct_messages(self, upgraded):
        _, db, _ = upgraded
        dms = db.get_dm_messages(KOSU)
        assert [(m['direction'], m['content']) for m in dms] == [
            ('in', 'hi there direct'), ('out', 'reply direct')]
        assert db.get_dm_messages(KOSU[:12])[0]['id'] == 1  # prefix lookup
        convos = db.get_dm_conversations()
        # the orphan (contact_pubkey NULL) is not a conversation
        assert [(c['contact_pubkey'], c['display_name'], c['message_count'],
                 c['last_message_timestamp'], c['last_direction']) for c in convos] == [
            (KOSU, 'Kosu', 2, 1764000500, 'out')]
        assert db.get_dm_by_id(3)['contact_pubkey'] is None

    def test_acks_echoes_paths_adverts(self, upgraded):
        _, db, _ = upgraded
        ack = db.get_ack_for_dm('a1b2c3d4')
        assert ack['dm_id'] == 2 and ack['route_type'] == 'direct'
        echoes = db.get_echoes_for_message('aabbcc02')
        assert [(e['path'], e['direction'], e['cm_id']) for e in echoes] == [('5e', 'sent', 2)]
        payloads = db.get_echoes_for_payloads(['aabbcc01', 'aabbcc02'])
        assert set(payloads) == {'aabbcc01', 'aabbcc02'}
        adverts = db.get_advertisements(public_key=REPEATER)
        assert [(a['name'], a['timestamp']) for a in adverts] == [('TK Zalesie', 1764000050)]
        assert query(db.db_path, "SELECT path FROM paths") == [{'path': '5e'}]

    def test_read_markers_carried_over_unchanged(self, upgraded):
        """Including the legacy dm_name_<name> key from the JSON era."""
        _, db, _ = upgraded
        status = db.get_read_status()
        assert {k: v['last_seen_ts'] for k, v in status.items()} == {
            'chan_0': 1764000150,
            'chan_1': 1764000300,
            f'dm_pk_{KOSU}': 1764000400,
            'dm_name_OldUser': 1700000000,
        }
        assert db.get_muted_channels() == [1]

    def test_fts_index_carried_over(self, upgraded):
        """Rows the old triggers indexed are still found; new rows are indexed too."""
        _, db, _ = upgraded
        assert [r['content'] for r in db.search_messages('public')] == [
            'own reply on public', 'hello public mesh']
        assert [(r['msg_source'], r['id']) for r in db.search_messages('direct')] == [
            ('dm', 3), ('dm', 2), ('dm', 1)]
        db.insert_channel_message(0, 'Kosu', 'brand new public', 1764100000)
        assert db.search_messages('brand')[0]['content'] == 'brand new public'

    def test_columns_added_by_the_upgrade_take_their_defaults(self, upgraded):
        """Old rows read the ALTER default (or NULL) in columns the upgrade added."""
        label, db, _ = upgraded
        kosu = db.get_contact(KOSU)
        repeater = db.get_contact(REPEATER)
        dm_out = db.get_dm_by_id(2)
        dm_in = db.get_dm_by_id(1)
        echo_in = db.get_echoes_for_message('aabbcc01')[0]
        echo_sent = db.get_echoes_for_message('aabbcc02')[0]
        status = db.get_read_status()

        assert repeater['no_auto_flood'] == 0
        assert kosu['no_auto_flood'] == (1 if has_seed(label, SEED_0328) else 0)
        assert dm_in['delivery_status'] is None and dm_in['delivery_attempt'] is None
        assert dm_in['delivery_path_hash_size'] == 1
        assert echo_sent['hash_size'] == 1
        assert echo_sent['transport_codes'] is None
        assert db.get_channel_message_by_id(1)['raw_packet'] is None
        assert status['chan_0']['is_favorite'] == 0
        assert status['chan_1']['notify_profile'] is None

        if has_seed(label, SEED_0328):
            assert (dm_out['delivery_status'], dm_out['delivery_attempt'],
                    dm_out['delivery_max_attempts'], dm_out['delivery_path']) == (
                'delivered', 1, 3, '5e34')
        else:
            assert dm_out['delivery_status'] is None
        if has_seed(label, SEED_210):
            assert dm_out['delivery_path_hash_size'] == 2
            assert echo_in['hash_size'] == 2
            assert db.get_channel_message_by_id(2)['raw_packet'] == '1500aabbcc02'
            assert db.get_favorite_channels() == [1]
        else:
            assert dm_out['delivery_path_hash_size'] == 1
            assert db.get_favorite_channels() == []
        if has_seed(label, SEED_216):
            assert db.get_channel_notify_profiles() == {0: 'p-mentions'}
        else:
            assert db.get_channel_notify_profiles() == {}
        assert echo_in['transport_codes'] == ('0a0b0c0d' if has_seed(label, SEED_218) else None)

    def test_settings_and_lists_since_v2_launch(self, upgraded):
        label, db, _ = upgraded
        if not has_seed(label, SEED_0328):
            assert db.get_setting('manual_add_contacts') is None
            assert db.get_ignored_keys() == set()
            return
        assert db.get_setting('manual_add_contacts') == 'true'
        assert db.get_setting_json('retention') == {'enabled': True, 'days': 90}
        assert db.get_ignored_keys() == {REPEATER}
        assert db.is_contact_ignored(REPEATER)
        assert db.get_blocked_contact_names() == {'SpamBot'}
        assert db.get_contact_no_auto_flood(KOSU) is True

    def test_configured_paths(self, upgraded):
        """Pre-2.14 files: the mixed-case duplicate collapses, its primary flag moves."""
        label, db, _ = upgraded
        paths = db.get_contact_paths(KOSU)
        if not has_seed(label, SEED_0328):
            assert paths == []
            return
        assert [(p['id'], p['path_hex'], p['is_primary']) for p in paths] == (
            [(1, '5e34', 1), (2, 'a1b2c3', 0)] if has_seed(label, SEED_DUP)
            else [(1, '5e34', 0), (2, 'a1b2c3', 0)])

    def test_v2_1_tables(self, upgraded):
        label, db, _ = upgraded
        if not has_seed(label, SEED_210):
            assert db.list_regions() == [] and db.get_repeaters() == []
            return
        assert [(r['name'], r['is_default']) for r in db.list_regions()] == [('pl-ma', 1)]
        assert db.get_default_region()['name'] == 'pl-ma'
        assert db.get_channel_scope(1)['name'] == 'pl-ma'
        assert set(db.get_all_channel_scopes()) == {1}
        repeaters = db.get_repeaters()
        assert [(r['public_key'], r['password'], r['last_login_role']) for r in repeaters] == [
            (REPEATER, 'secret', 'admin')]
        assert [a['name'] for a in db.list_analyzers()] == ['Custom analyzer']
        assert [b['host'] for b in db.list_observer_brokers()] == ['mqtt.example']


# ----------------------------------------------------------------------------
# Today's code writes into an upgraded file
# ----------------------------------------------------------------------------

class TestWritesAfterUpgrade:
    def test_current_write_paths_work(self, upgraded):
        _, db, _ = upgraded
        msg_id = db.insert_channel_message(1, 'Kosu', 'after upgrade', 1764200000,
                                           pkt_payload='ff00')
        db.update_message_raw_packet(msg_id, '15ff00')
        db.insert_echo('ff00', path='5e', direction='incoming', hash_size=2,
                       transport_codes='01020304')
        dm_id = db.insert_direct_message(KOSU, 'out', 'dm after upgrade', 1764200001,
                                         expected_ack='0badf00d')
        db.update_dm_delivery_info(dm_id, 2, 3, '5e34')
        db.mark_read('chan_1', 1764200000)
        db.set_channel_notify(0, False, 'p-new')
        db.set_channel_favorite(0, True)
        db.set_contact_no_auto_flood(KOSU, True)
        path_id = db.add_contact_path(KOSU, 'C0FFEE', hash_size=1, label='new')
        db.upsert_contact(REPEATER, 'TK Zalesie 2', type=2, source='device')

        assert db.get_channel_message_by_id(msg_id)['raw_packet'] == '15ff00'
        echo = db.get_echoes_for_message('ff00')[0]
        assert (echo['hash_size'], echo['transport_codes']) == (2, '01020304')
        dm = db.get_dm_by_id(dm_id)
        assert (dm['delivery_attempt'], dm['delivery_max_attempts'], dm['delivery_path']) == (
            2, 3, '5e34')
        status = db.get_read_status()
        assert status['chan_1']['last_seen_ts'] == 1764200000
        assert (status['chan_0']['notify_profile'], status['chan_0']['is_favorite']) == ('p-new', 1)
        assert db.get_contact_paths(KOSU)[-1]['id'] == path_id
        assert db.get_contact_paths(KOSU)[-1]['path_hex'] == 'c0ffee'
        assert db.get_contact(REPEATER)['source'] == 'device'

    def test_unique_path_index_enforced_after_upgrade(self, upgraded):
        _, db, _ = upgraded
        db.add_contact_path(KOSU, 'beef', hash_size=1)
        with pytest.raises(sqlite3.IntegrityError):
            db.add_contact_path(KOSU, 'BEEF', hash_size=1)

    def test_stats_and_maintenance_on_upgraded_file(self, upgraded, tmp_path):
        _, db, _ = upgraded
        stats = db.get_stats()
        assert stats['channel_messages'] == 3
        assert stats['direct_messages'] == 3
        assert db.get_status_summary() == {
            'message_count': 6, 'latest_message_timestamp': 1764000300}
        backup = db.create_backup(tmp_path / 'backups')
        assert backup.exists()


# ----------------------------------------------------------------------------
# What the migration mechanism does not do (audit section 8 and 10.6)
# ----------------------------------------------------------------------------

class TestMigrationMechanism:
    # Was pinned_bug audit-8-schema-version-unused: the version now lives in
    # PRAGMA user_version, set by app/storage/migrations (R4). The legacy
    # schema_version table is left as it was.
    def test_upgrade_sets_user_version(self, upgraded):
        _, db, _ = upgraded
        latest = RADIO_MIGRATIONS[-1].version
        assert [r['version'] for r in query(db.db_path, "SELECT version FROM schema_version")] == [1]
        with contextlib.closing(sqlite3.connect(db.db_path)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == latest
        assert db.schema_version == latest == 7

    # Was pinned_bug audit-10.6-no-backup-before-migrate: the first open by a
    # versioned build backs the old file up first (R4, app/storage/backup.py)
    def test_backup_made_before_upgrade(self, tmp_path, label):
        path = build_old_file(tmp_path / 'mc_9cebbd27.db', label)
        before = query(path, "SELECT count(*) AS n FROM contacts")[0]['n']
        Database(path)
        leftovers = {p.name for p in tmp_path.iterdir()} - {
            'mc_9cebbd27.db', 'mc_9cebbd27.db-wal', 'mc_9cebbd27.db-shm'}
        assert leftovers == {'backups'}
        [backup] = list((tmp_path / 'backups').iterdir())
        assert backup.name.startswith('mc_9cebbd27.') and backup.name.endswith('.pre-v0007.db')
        with contextlib.closing(sqlite3.connect(backup)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
            assert conn.execute("SELECT count(*) FROM contacts").fetchone()[0] == before
        Database(path)                     # already current: no second backup
        assert len(list((tmp_path / 'backups').iterdir())) == 1

    # Was pinned_bug audit-8-columns-only-in-code: six columns existed only as
    # ALTERs in code. Since R4 the baseline SQL alone describes the schema
    # (idx_cp_unique stays a Python step: it needs the path dedupe first).
    def test_baseline_sql_alone_has_every_column(self, tmp_path, fresh_shape):
        path = tmp_path / 'schema_only.db'
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.executescript(SCHEMA_FILE.read_text(encoding='utf-8'))
        got = shape(path)['columns']
        missing = {(t, c) for t, cols in fresh_shape['columns'].items()
                   if t not in POST_BASELINE_TABLES
                   for c in cols if c not in got.get(t, {})}
        assert missing == POST_BASELINE_COLUMNS
        assert 'idx_cp_unique' not in shape(path)['indexes']

    def test_journal_mode_becomes_wal(self, tmp_path):
        """Old files from the rollback-journal default are switched to WAL on open."""
        path = build_old_file(tmp_path / 'mc_9cebbd27.db', OLDEST)
        with contextlib.closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == 'delete'
        Database(path)
        with contextlib.closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == 'wal'

    def test_fixtures_cover_every_schema_shape(self, tmp_path):
        """A guard: the baseline SQL alone builds the latest release's shape,
        and no versioned migration exists yet beyond the baseline."""
        base = tmp_path / 'baseline.db'
        with contextlib.closing(sqlite3.connect(base)) as conn:
            conn.executescript(SCHEMA_FILE.read_text(encoding='utf-8'))
        latest = build_old_file(tmp_path / 'latest.db', LATEST, seed=False)
        b, l = shape(base), shape(latest)
        assert b['columns'] == l['columns'], (
            'the baseline schema changed since the newest fixture: update or add a fixture')
        made_by_code = {'idx_cp_unique', 'idx_cm_channel_id'}   # m0001, after its ALTERs
        assert set(b['indexes']) - made_by_code == set(l['indexes']) - made_by_code
        # 0002 (rooms, R18) is unreleased v3 work on top of the baseline, which
        # is still the last released shape; TestRoomsMigration covers it.
        assert RADIO_MIGRATIONS[-1].version == 7, (
            'a migration was added after 0002: add a fixture for the last released shape')


# ----------------------------------------------------------------------------
# 0002 rooms (R18)
# ----------------------------------------------------------------------------

class TestRoomsMigration:
    ROOM = 'e448c6c57203' + '00' * 26

    def at_baseline(self, tmp_path):
        """A file at schema version 1 (the previous version) with room posts in it."""
        from app.storage.migrations.runner import migrate
        path = build_old_file(tmp_path / 'mc_9cebbd27.db', LATEST)
        migrate(path, RADIO_MIGRATIONS[:1])
        rows = [
            (2, json.dumps({'txt_type': 2, 'signature': 'A1B2C3D4', 'text': 'post'})),
            (2, None),                                    # no raw_json kept
            (2, '{not json'),
            (2, json.dumps({'txt_type': 2})),             # no signature
            (0, json.dumps({'txt_type': 0, 'signature': 'deadbeef'})),
        ]
        with contextlib.closing(sqlite3.connect(path)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
            for i, (txt_type, raw) in enumerate(rows):
                conn.execute(
                    "INSERT INTO direct_messages (id, contact_pubkey, direction, content, "
                    "timestamp, txt_type, raw_json) VALUES (?, NULL, 'in', ?, ?, ?, ?)",
                    (100 + i, f'room {i}', 1764000000 + i, txt_type, raw))
            conn.commit()
        return path

    def test_author_prefix_is_backfilled_from_raw_json(self, tmp_path):
        path = self.at_baseline(tmp_path)
        db = Database(path)
        assert db.schema_version == 7
        got = {r['id']: r['author_prefix'] for r in query(
            path, "SELECT id, author_prefix FROM direct_messages WHERE id >= 100")}
        assert got == {100: 'a1b2c3d4', 101: None, 102: None, 103: None, 104: None}
        # seeded 2.x rows are untouched
        assert query(path, "SELECT count(*) AS n FROM direct_messages "
                           "WHERE id < 100 AND author_prefix IS NOT NULL")[0]['n'] == 0

    def test_rooms_table_defaults_and_checks(self, tmp_path):
        path = self.at_baseline(tmp_path)
        Database(path)
        with contextlib.closing(sqlite3.connect(path)) as conn:
            conn.execute("INSERT INTO rooms (public_key) VALUES (?)", (self.ROOM,))
            row = conn.execute("SELECT auto_login, viewers, muted, password, created_at "
                               "FROM rooms").fetchone()
            assert row[:4] == (0, 'hidden', 0, None) and isinstance(row[4], int)
            for bad in [("INSERT INTO rooms (public_key) VALUES (?)", (self.ROOM.upper(),)),
                        ("INSERT INTO rooms (public_key) VALUES (?)", ('ab' * 6,)),
                        ("UPDATE rooms SET viewers = 'all'", ()),
                        ("UPDATE rooms SET auto_login = 2", ())]:
                with pytest.raises(sqlite3.IntegrityError):
                    conn.execute(*bad)

    def test_reopen_is_a_no_op(self, tmp_path):
        path = self.at_baseline(tmp_path)
        Database(path)
        first = shape(path)
        Database(path)
        assert shape(path) == first

    def test_posts_2x_stored_later_get_their_author(self, tmp_path):
        """A rollback in place: 2.x keeps the signature in raw_json only."""
        path = self.at_baseline(tmp_path)
        db = Database(path)
        cursor = db.event_cursor()
        db.close()
        with contextlib.closing(sqlite3.connect(path)) as conn:
            for i, sig in ((200, 'DEADBEEF'), (201, '')):
                conn.execute(
                    "INSERT INTO direct_messages (id, contact_pubkey, direction, content, "
                    "timestamp, txt_type, raw_json) VALUES (?, NULL, 'in', 'on 2.x', 1, 2, ?)",
                    (i, json.dumps({'txt_type': 2, 'signature': sig})))
            conn.commit()
        db = Database(path)
        got = {r['id']: r['author_prefix'] for r in query(
            path, "SELECT id, author_prefix FROM direct_messages WHERE id >= 100")}
        assert got == {100: 'a1b2c3d4', 101: None, 102: None, 103: None, 104: None,
                       200: 'deadbeef', 201: None}
        assert db.read_events(cursor).resync_required
        cursor = db.event_cursor()
        db.close()
        db = Database(path)                      # nothing new: the cursor stays good
        assert not db.read_events(cursor).resync_required
        db.close()


class TestChannelIdsAfterA2xDetour:
    """A file 3.0 has had, written to by 2.x again (no channel_id), reopened."""

    KEY_A, KEY_B = 'a1' * 16, 'b2' * 16

    @pytest.fixture
    def path(self, tmp_path):
        db = Database(tmp_path / 'x.db')
        db.upsert_channel(1, 'one', self.KEY_A)
        db.insert_channel_message(1, 'Kosu', 'on 3.0', 1000)
        db.insert_channel_message(5, 'Kosu', 'slot 5 is empty', 1001)
        self.cursor = db.event_cursor()
        db.close()
        return tmp_path / 'x.db'

    @staticmethod
    def two_x(path, *statements):
        with contextlib.closing(sqlite3.connect(path)) as conn:
            for s in statements:
                conn.execute(s)
            conn.commit()

    @staticmethod
    def ids(path):
        with contextlib.closing(sqlite3.connect(path)) as conn:
            return dict(conn.execute('SELECT content, channel_id FROM channel_messages'))

    MSG = ("INSERT INTO channel_messages (channel_idx, sender, content, timestamp) "
           "VALUES ({}, 'Anna', '{}', 2000)")

    def test_messages_of_2x_get_their_channel(self, path):
        self.two_x(path, self.MSG.format(1, 'on 2.x'))
        db = Database(path)
        assert self.ids(path)['on 2.x'] == channel_id(self.KEY_A, 'one')
        assert db.channel_summaries(channel_id(self.KEY_A, 'one'))[0]['unread_count'] == 2
        db.close()

    def test_clients_with_a_cursor_resync(self, path):
        self.two_x(path, self.MSG.format(1, 'on 2.x'))
        db = Database(path)
        assert db.read_events(self.cursor).resync_required
        cursor = db.event_cursor()
        db.close()
        db = Database(path)                      # nothing new: the cursor stays good
        assert not db.read_events(cursor).resync_required
        db.close()

    def test_a_plain_reopen_keeps_cursors(self, path):
        db = Database(path)
        assert not db.read_events(self.cursor).resync_required
        db.close()

    def test_a_slot_2x_gave_to_another_channel(self, path):
        """2.x leaves the old channel_id in channels; the id comes from the key."""
        self.two_x(path, f"UPDATE channels SET name = 'two', secret = '{self.KEY_B}' WHERE idx = 1",
                   self.MSG.format(1, 'in two'))
        Database(path).close()
        got = self.ids(path)
        assert got['in two'] == channel_id(self.KEY_B, 'two')
        assert got['on 3.0'] == channel_id(self.KEY_A, 'one')

    def test_a_channel_2x_added(self, path):
        self.two_x(path, "INSERT INTO channels (idx, name, secret) VALUES "
                         f"(2, 'two', '{self.KEY_B}')", self.MSG.format(2, 'in two'))
        db = Database(path)
        assert self.ids(path)['in two'] == channel_id(self.KEY_B, 'two')
        assert db.channel_summaries(channel_id(self.KEY_B, 'two'))
        db.close()

    def test_a_message_of_an_empty_slot_does_not_join_a_later_channel(self, path):
        Database(path).close()
        self.two_x(path, "INSERT INTO channels (idx, name, secret) VALUES "
                         f"(5, 'five', '{self.KEY_B}')")
        Database(path).close()
        assert self.ids(path)['slot 5 is empty'] is None

    def test_a_file_of_an_earlier_3_0_build(self, path):
        """Only the once-per-file marker: everything is tried once more."""
        self.two_x(path, "DELETE FROM sync_state WHERE key = 'channel_ids_backfilled_to'",
                   self.MSG.format(1, 'on 2.x'))
        Database(path).close()
        assert self.ids(path)['on 2.x'] == channel_id(self.KEY_A, 'one')


# ----------------------------------------------------------------------------
# Indexes behind foreign keys
# ----------------------------------------------------------------------------

def test_every_foreign_key_has_an_index(tmp_path):
    """A DELETE on the parent looks the child rows up by the key: without an
    index it scans the child table once per deleted row."""
    db = Database(tmp_path / 'fk.db')
    missing = []
    with contextlib.closing(sqlite3.connect(db.db_path)) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            leading = {r[1] for r in conn.execute(f"PRAGMA table_info('{table}')") if r[5] == 1}
            for index in conn.execute(f"PRAGMA index_list('{table}')").fetchall():
                if not index[4]:             # a partial index does not serve the lookup
                    leading.add(conn.execute(f"PRAGMA index_info('{index[1]}')").fetchone()[2])
            missing += [f'{table}.{fk[3]}' for fk in conn.execute(
                f"PRAGMA foreign_key_list('{table}')") if fk[1] == 0 and fk[3] not in leading]
    assert missing == ['channel_scopes.region_id']      # one row per channel, 40 at most


def test_a_file_without_the_indexes_gets_them_at_the_next_open(tmp_path):
    path = tmp_path / 'old.db'
    Database(path)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute('DROP INDEX idx_echoes_cm')
        conn.execute('DROP INDEX idx_acks_dm')
        conn.commit()
    Database(path)
    assert {'idx_echoes_cm', 'idx_acks_dm'} <= set(shape(path)['indexes'])
