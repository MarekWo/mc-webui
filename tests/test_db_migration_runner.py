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
