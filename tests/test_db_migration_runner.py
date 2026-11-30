"""app/storage/migrations/runner.py: versioned migrations (R4)."""
import contextlib
import sqlite3
import types

import pytest

from app.database import Database, RADIO_MIGRATIONS
from app.storage.migrations import runner
from app.storage.migrations.runner import (
    Migration, MigrationError, SchemaTooNewError, discover, migrate, run_script, user_version,
)


def version_of(path):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return conn.execute('PRAGMA user_version').fetchone()[0]


def test_radio_migrations_start_with_the_reapplied_baseline():
    assert [m.version for m in RADIO_MIGRATIONS][0] == 1
    assert RADIO_MIGRATIONS[0].name == 'baseline' and RADIO_MIGRATIONS[0].reapply


def test_fresh_file_reaches_the_latest_version(tmp_path):
    db = Database(tmp_path / 'fresh.db')
    assert version_of(db.db_path) == RADIO_MIGRATIONS[-1].version == db.schema_version


def test_file_newer_than_this_build_is_refused_untouched(tmp_path):
    path = tmp_path / 'future.db'
    Database(path)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute('PRAGMA user_version = 99')
        conn.execute("INSERT INTO app_settings (key, value) VALUES ('marker', 'x')")
        conn.commit()
    before = path.read_bytes()
    with pytest.raises(SchemaTooNewError, match='schema version 99'):
        Database(path)
    assert version_of(path) == 99
    assert path.read_bytes() == before


def _mig(version, fn, name='t', reapply=False):
    return Migration(version, name, fn, reapply)


def test_each_migration_runs_once_in_order(tmp_path):
    path = tmp_path / 'x.db'
    calls = []
    migs = [_mig(1, lambda c: (calls.append(1), c.execute('CREATE TABLE IF NOT EXISTS t (a)'))),
            _mig(2, lambda c: (calls.append(2), c.execute('ALTER TABLE t ADD COLUMN b')))]
    assert migrate(path, migs).applied == [1, 2]
    assert migrate(path, migs).applied == []
    assert calls == [1, 2] and user_version(path) == 2


def test_reapply_runs_on_every_open_without_counting_as_pending(tmp_path):
    path = tmp_path / 'x.db'
    calls = []
    migs = [_mig(1, lambda c: calls.append(1), reapply=True)]
    migrate(path, migs)
    result = migrate(path, migs)
    assert calls == [1, 1] and result.applied == [] and user_version(path) == 1


def test_failed_migration_rolls_back_and_keeps_the_previous_version(tmp_path):
    path = tmp_path / 'x.db'
    good = _mig(1, lambda c: c.execute('CREATE TABLE t (a)'))
    migrate(path, [good])

    def bad(conn):
        conn.execute('ALTER TABLE t ADD COLUMN b')
        raise RuntimeError('boom')
    with pytest.raises(MigrationError, match='boom'):
        migrate(path, [good, _mig(2, bad)])
    assert user_version(path) == 1
    with contextlib.closing(sqlite3.connect(path)) as conn:
        assert [r[1] for r in conn.execute('PRAGMA table_info(t)')] == ['a']


def test_run_script_keeps_trigger_bodies_and_stays_in_the_transaction(tmp_path):
    conn = sqlite3.connect(tmp_path / 'x.db', isolation_level=None)
    conn.execute('BEGIN')
    run_script(conn, '''
        -- a comment
        CREATE TABLE t (a);
        CREATE TABLE log (a);
        CREATE TRIGGER t_ins AFTER INSERT ON t BEGIN
            INSERT INTO log VALUES (new.a);
        END;
        INSERT INTO t VALUES (1);
    ''')
    assert conn.in_transaction
    conn.execute('ROLLBACK')
    assert conn.execute("SELECT count(*) FROM sqlite_master WHERE name='t'").fetchone()[0] == 0


def _package(monkeypatch, *versions):
    mods = {}
    for v in versions:
        mods[f'm{v:04d}_x'] = types.SimpleNamespace(VERSION=v, NAME='x', upgrade=lambda c: None)
    pkg = types.SimpleNamespace(__path__=['nowhere'])
    monkeypatch.setattr(runner.pkgutil, 'iter_modules',
                        lambda path: [types.SimpleNamespace(name=n) for n in mods])
    monkeypatch.setattr(runner.importlib, 'import_module',
                        lambda name: pkg if name == 'fake' else mods[name.split('.')[-1]])


def test_discover_rejects_a_gap(monkeypatch):
    _package(monkeypatch, 1, 3)
    with pytest.raises(MigrationError, match='without gaps'):
        discover('fake')


def test_discover_sorts(monkeypatch):
    _package(monkeypatch, 2, 1)
    assert [m.version for m in discover('fake')] == [1, 2]


# ----------------------------------------------------------------------------
# Backup before a pending migration (app/storage/backup.py)
# ----------------------------------------------------------------------------

from app.storage import backup as backup_mod  # noqa: E402


def _v1_file(path):
    migrate(path, [_mig(1, lambda c: c.execute('CREATE TABLE IF NOT EXISTS t (a)'))])
    return path


def test_fresh_file_gets_no_backup(tmp_path):
    result = migrate(tmp_path / 'x.db', [_mig(1, lambda c: c.execute('CREATE TABLE t (a)'))],
                     backup_dir=tmp_path / 'b')
    assert result.backup is None and not (tmp_path / 'b').exists()


def test_backup_includes_rows_still_in_the_wal(tmp_path):
    path = _v1_file(tmp_path / 'x.db')
    writer = sqlite3.connect(path)
    writer.execute('PRAGMA wal_autocheckpoint = 0')
    writer.execute('INSERT INTO t VALUES (42)')
    writer.commit()                              # in the WAL, not checkpointed
    result = migrate(path, [_mig(1, lambda c: None), _mig(2, lambda c: None)],
                     backup_dir=tmp_path / 'b')
    writer.close()
    with contextlib.closing(sqlite3.connect(result.backup)) as conn:
        assert conn.execute('SELECT a FROM t').fetchall() == [(42,)]
        assert conn.execute('PRAGMA user_version').fetchone()[0] == 1


def test_not_enough_space_refuses_the_upgrade(tmp_path, monkeypatch):
    path = _v1_file(tmp_path / 'x.db')
    monkeypatch.setattr(backup_mod.shutil, 'disk_usage',
                        lambda p: types.SimpleNamespace(free=0, total=1, used=1))
    with pytest.raises(MigrationError, match='Not enough free space'):
        migrate(path, [_mig(1, lambda c: None), _mig(2, lambda c: None)],
                backup_dir=tmp_path / 'b')
    assert user_version(path) == 1


def _sqlite_file(path, version=0):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute('CREATE TABLE t (a)')
        conn.execute(f'PRAGMA user_version = {version}')
        conn.commit()


def test_keeps_the_newest_three_pre_migrate_backups(tmp_path):
    bdir = tmp_path / 'b'
    bdir.mkdir()
    for stamp in ('2026-01-01_000000', '2026-01-02_000000', '2026-01-03_000000'):
        _sqlite_file(bdir / f'x.{stamp}.pre-v0001.db')
    (bdir / 'other.2026-01-01_000000.pre-v0001.db').write_bytes(b'')
    (bdir / 'x.2026-01-01.db').write_bytes(b'')          # a nightly backup
    path = _v1_file(tmp_path / 'x.db')
    new = backup_mod.pre_migrate_backup(path, bdir, 2)
    names = sorted(p.name for p in bdir.iterdir())
    assert new.name in names
    assert 'x.2026-01-01_000000.pre-v0001.db' not in names
    assert 'other.2026-01-01_000000.pre-v0001.db' in names
    assert 'x.2026-01-01.db' in names


def test_nightly_cleanup_leaves_pre_migrate_backups(tmp_path):
    import os
    db = Database(tmp_path / 'x.db')
    bdir = tmp_path / 'b'
    bdir.mkdir()
    old = [bdir / 'x.2020-01-01.db', bdir / 'x.2020-01-01_000000.pre-v0001.db']
    for p in old:
        p.write_bytes(b'')
        os.utime(p, (0, 0))
    assert db.cleanup_old_backups(bdir, 7) == 1
    assert [p.exists() for p in old] == [False, True]


# ----------------------------------------------------------------------------
# Interrupted upgrades
# ----------------------------------------------------------------------------

class Killed(BaseException):
    """As a killed process: no migration code gets to react."""


def _killed(conn):
    conn.execute('ALTER TABLE t ADD COLUMN b')
    raise Killed()


def _2x_file(path, rows=3):
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute('PRAGMA journal_mode = WAL')
        conn.execute('CREATE TABLE t (a)')
        conn.executemany('INSERT INTO t VALUES (?)', [(i,) for i in range(rows)])
        conn.commit()
    return path


BASE = _mig(1, lambda c: c.execute('CREATE TABLE IF NOT EXISTS t (a)'), reapply=True)
ADD_B = _mig(2, lambda c: c.execute('ALTER TABLE t ADD COLUMN b'))


def _interrupted(path, bdir):
    with pytest.raises(Killed):
        migrate(path, [BASE, _mig(2, _killed)], backup_dir=bdir)


def _names(bdir):
    return sorted(p.name for p in bdir.iterdir() if not p.name.endswith(('-wal', '-shm')))


def test_an_interrupted_upgrade_leaves_the_old_version(tmp_path):
    """Not half upgraded: 0001 is undone together with 0002."""
    path = _2x_file(tmp_path / 'x.db')
    _interrupted(path, tmp_path / 'b')
    assert version_of(path) == 0
    assert migrate(path, [BASE, ADD_B]).applied == [1, 2] and version_of(path) == 2


def test_the_next_start_reuses_an_unchanged_backup(tmp_path):
    path, bdir = _2x_file(tmp_path / 'x.db'), tmp_path / 'b'
    for _ in range(5):
        _interrupted(path, bdir)
    first = _names(bdir)
    assert len(first) == 1
    result = migrate(path, [BASE, ADD_B], backup_dir=bdir)
    assert _names(bdir) == first and result.backup.name == first[0]
    with contextlib.closing(sqlite3.connect(result.backup)) as conn:
        assert conn.execute('SELECT count(*) FROM t').fetchone()[0] == 3


@pytest.mark.parametrize('change', ['INSERT INTO t VALUES (99)', 'UPDATE t SET a = 99 WHERE a = 1'])
def test_a_database_used_since_gets_a_new_backup(tmp_path, change, monkeypatch):
    """Back on 2.x for a while, then upgraded again: the old backup is stale."""
    path, bdir = _2x_file(tmp_path / 'x.db'), tmp_path / 'b'
    _interrupted(path, bdir)
    old = bdir / _names(bdir)[0]
    old = old.rename(bdir / 'x.2026-01-01_000000.pre-v0002.db')
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute(change)
        conn.commit()
    result = migrate(path, [BASE, ADD_B], backup_dir=bdir)
    assert result.backup != old and len(_names(bdir)) == 2
    with contextlib.closing(sqlite3.connect(result.backup)) as conn:
        assert conn.execute('SELECT 1 FROM t WHERE a = 99').fetchone()


def test_a_backup_for_another_upgrade_is_not_reused(tmp_path):
    path, bdir = _2x_file(tmp_path / 'x.db'), tmp_path / 'b'
    _interrupted(path, bdir)
    backup_mod.pre_migrate_backup(path, bdir, 3)
    assert len(_names(bdir)) == 2


def test_a_killed_backup_leaves_no_backup(tmp_path, monkeypatch):
    path, bdir = _2x_file(tmp_path / 'x.db'), tmp_path / 'b'
    seen = []

    def half(src, dest):
        seen.append(dest.name)
        dest.write_bytes(b'half')
        raise OSError('No space left on device')
    with monkeypatch.context() as m:
        m.setattr(backup_mod, 'backup_to', half)
        with pytest.raises(MigrationError, match='No space left'):
            migrate(path, [BASE, ADD_B], backup_dir=bdir)
    assert seen[0].endswith('.pre-v0002.db.part') and _names(bdir) == []
    # A process killed there cannot tidy up: the next start does.
    (bdir / 'x.2026-01-01_000000.pre-v0002.db.part').write_bytes(b'half')
    (bdir / 'x.2026-01-01_000000.pre-v0002.db.part-journal').write_bytes(b'')
    (bdir / 'other.2026-01-01_000000.pre-v0002.db.part').write_bytes(b'')
    migrate(path, [BASE, ADD_B], backup_dir=bdir)
    left = _names(bdir)
    assert len(left) == 2 and left[0].startswith('other.') and left[1].endswith('.pre-v0002.db')


def test_an_empty_leftover_is_neither_reused_nor_counted(tmp_path):
    path, bdir = _2x_file(tmp_path / 'x.db'), tmp_path / 'b'
    bdir.mkdir()
    for day in (1, 2, 3, 4):
        (bdir / f'x.2099-01-0{day}_000000.pre-v0002.db').write_bytes(b'')
    result = migrate(path, [BASE, ADD_B], backup_dir=bdir)
    assert result.backup.exists() and result.backup.stat().st_size > 0


def test_rotation_never_drops_the_way_back_of_this_upgrade(tmp_path):
    """Half upgraded copies (3.0 pre-release builds) must not push out the 2.x one."""
    path, bdir = _2x_file(tmp_path / 'x.db'), tmp_path / 'b'
    bdir.mkdir()
    _sqlite_file(bdir / 'x.2026-01-01_000000.pre-v0002.db', 0)
    for day in (2, 3, 4):
        _sqlite_file(bdir / f'x.2026-01-0{day}_000000.pre-v0002.db', 1)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute('PRAGMA user_version = 1')
    new = backup_mod.pre_migrate_backup(path, bdir, 2, from_version=1)
    assert _names(bdir) == ['x.2026-01-01_000000.pre-v0002.db',
                            'x.2026-01-04_000000.pre-v0002.db', new.name]


def test_a_full_disk_is_the_error_that_is_reported(tmp_path):
    """SQLite rolls back by itself then; ROLLBACK would fail and hide it."""
    path = _2x_file(tmp_path / 'x.db')

    def fill(conn):
        conn.execute('PRAGMA max_page_count = 3')
        conn.execute('CREATE TABLE big (a)')
        conn.executemany('INSERT INTO big VALUES (?)', [('x' * 4000,)] * 50)
    with pytest.raises(MigrationError, match='0002.*database or disk is full'):
        migrate(path, [BASE, _mig(2, fill)])

    def lost(conn):
        conn.execute('ROLLBACK')         # as SQLite does when the disk is full
        raise sqlite3.OperationalError('database or disk is full')
    with pytest.raises(MigrationError, match='database or disk is full'):
        migrate(path, [BASE, _mig(2, lost)])
    assert version_of(path) == 0
