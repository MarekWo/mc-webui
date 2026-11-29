"""app/storage/server_db: the server-level database and radio registry (R5)."""
import contextlib
import sqlite3

import pytest

from app.config import Config
from app.storage.migrations.runner import SchemaTooNewError
from app.storage.server_db import SERVER_MIGRATIONS, ServerDatabase

KEY_A = '9cebbd27' + 'aa' * 28
KEY_B = '1f2e3d4c' + 'bb' * 28


def test_default_path_is_outside_the_radio_db_directory():
    cfg = Config({'MC_CONFIG_DIR': '/data'})
    assert cfg.server_db_path.as_posix() == '/data/server/mc-server.db'
    assert Config({'MC_CONFIG_DIR': '/data', 'MC_SERVER_DB_PATH': '/x/s.db'}).server_db_path.as_posix() == '/x/s.db'


def test_fresh_server_db_is_at_the_latest_version_with_no_backup(tmp_path):
    sdb = ServerDatabase(tmp_path / 'server' / 'mc-server.db')
    assert sdb.schema_version == SERVER_MIGRATIONS[-1].version == 2
    assert not (tmp_path / 'server' / 'backups').exists()
    ServerDatabase(sdb.path)                       # reopening is a no-op
    assert not (tmp_path / 'server' / 'backups').exists()


def test_a_newer_server_db_is_refused(tmp_path):
    path = tmp_path / 's.db'
    ServerDatabase(path)
    with contextlib.closing(sqlite3.connect(path)) as conn:
        conn.execute('PRAGMA user_version = 7')
        conn.commit()
    with pytest.raises(SchemaTooNewError):
        ServerDatabase(path)


def test_registry_records_and_follows_the_file(tmp_path):
    reg = ServerDatabase(tmp_path / 's.db').radios
    reg.record_connected(KEY_A.upper(), 'mc-webui.db', 'Old', at=100)
    reg.record_connected(KEY_A, 'mc_9cebbd27.db', None, at=200)
    row = reg.get(KEY_A)
    assert (row['db_file'], row['name'], row['first_seen_at'], row['last_connected_at']) == \
        ('mc_9cebbd27.db', 'Old', 100, 200)


def test_a_file_name_belongs_to_one_radio(tmp_path):
    reg = ServerDatabase(tmp_path / 's.db').radios
    reg.record_connected(KEY_A, 'mc-webui.db', at=1)
    reg.record_connected(KEY_B, 'mc-webui.db', at=2)
    assert [r['public_key'] for r in reg.list()] == [KEY_B]


def test_register_seen_never_overwrites(tmp_path):
    reg = ServerDatabase(tmp_path / 's.db').radios
    reg.record_connected(KEY_A, 'mc_9cebbd27.db', 'Live', at=500)
    reg.register_seen(KEY_A, 'other.db', 'Disk', seen_at=1)
    assert reg.get(KEY_A)['db_file'] == 'mc_9cebbd27.db'


def test_full_key_is_required(tmp_path):
    reg = ServerDatabase(tmp_path / 's.db').radios
    with pytest.raises(sqlite3.IntegrityError):
        reg.record_connected('9cebbd27', 'x.db')


def test_current_is_the_last_recorded_even_within_one_second(tmp_path):
    reg = ServerDatabase(tmp_path / 's.db').radios
    assert reg.current() is None
    reg.record_connected(KEY_A, 'a.db', at=5)
    reg.record_connected(KEY_B, 'b.db', at=5)
    assert reg.current()['public_key'] == KEY_B
    reg.register_seen(KEY_A, 'a.db', seen_at=9)     # backfill never moves it
    assert reg.current()['public_key'] == KEY_B
