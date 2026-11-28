"""
Tests for choosing the database file when a radio connects.

Each radio has its own file, mc_<first 8 hex of its public key>.db. At startup
the app opens the newest file on disk, before it knows which radio is
attached. A different radio used to get that file renamed to its own name,
inheriting the previous radio's history.

Run: python -m pytest tests/test_db_radio_swap.py -v
"""

import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip('meshcore', reason='app.device_manager needs the meshcore lib')

from app.database import Database  # noqa: E402
from app.device_manager import DeviceManager  # noqa: E402
from app.main import _migrate_db_to_pubkey, _read_pubkey_from_db  # noqa: E402

OLD_RADIO = '9cebbd27' + 'aa' * 28
NEW_RADIO = '1f2e3d4c' + 'bb' * 28


@pytest.fixture
def data_dir():
    with tempfile.TemporaryDirectory() as tmp:
        yield Path(tmp)


def history(db_file):
    return [m['content'] for m in Database(db_file).get_channel_messages(channel_idx=0)]


def test_another_radio_does_not_inherit_the_database(data_dir):
    """Regression: mc_9cebbd27.db was renamed to mc_1f2e3d4c.db."""
    old_file = data_dir / 'mc_9cebbd27.db'
    db = Database(old_file)
    db.set_device_info(OLD_RADIO, 'MarWoj')
    db.insert_channel_message(channel_idx=0, sender='Kosu', content='old radio history', timestamp=1)

    _migrate_db_to_pubkey(db, NEW_RADIO)

    assert db.db_path == data_dir / 'mc_1f2e3d4c.db'
    assert db.get_channel_messages(channel_idx=0) == []
    assert db.get_device_info() is None
    assert old_file.exists()
    assert _read_pubkey_from_db(old_file) == OLD_RADIO
    assert history(old_file) == ['old radio history']


def test_same_radio_keeps_its_legacy_file_by_renaming_it(data_dir):
    db = Database(data_dir / 'mc-webui.db')
    db.set_device_info(OLD_RADIO, 'MarWoj')
    db.insert_channel_message(channel_idx=0, sender='Kosu', content='mine', timestamp=1)

    _migrate_db_to_pubkey(db, OLD_RADIO)

    assert db.db_path == data_dir / 'mc_9cebbd27.db'
    assert not (data_dir / 'mc-webui.db').exists()
    assert [m['content'] for m in db.get_channel_messages(channel_idx=0)] == ['mine']


def test_new_install_file_is_renamed_on_first_connect(data_dir):
    """No stored key yet: the file belongs to whichever radio connects first."""
    db = Database(data_dir / 'mc-webui.db')
    db.insert_channel_message(channel_idx=0, sender='Kosu', content='early', timestamp=1)

    _migrate_db_to_pubkey(db, NEW_RADIO)

    assert db.db_path == data_dir / 'mc_1f2e3d4c.db'
    assert not (data_dir / 'mc-webui.db').exists()
    assert [m['content'] for m in db.get_channel_messages(channel_idx=0)] == ['early']


def test_existing_file_of_the_connected_radio_is_used(data_dir):
    mine = Database(data_dir / 'mc_1f2e3d4c.db')
    mine.set_device_info(NEW_RADIO, 'Tester')
    mine.insert_channel_message(channel_idx=0, sender='Kosu', content='tester history', timestamp=1)
    db = Database(data_dir / 'mc_9cebbd27.db')
    db.set_device_info(OLD_RADIO, 'MarWoj')

    _migrate_db_to_pubkey(db, NEW_RADIO)

    assert db.db_path == data_dir / 'mc_1f2e3d4c.db'
    assert [m['content'] for m in db.get_channel_messages(channel_idx=0)] == ['tester history']
    assert _read_pubkey_from_db(data_dir / 'mc_9cebbd27.db') == OLD_RADIO


def test_connect_selects_the_file_before_writing_the_device_row(data_dir):
    """The connect sequence stamps the radio's key into the database. Done
    before the file is chosen, it overwrote the old radio's key, and the check
    above could no longer tell the file was someone else's."""
    old_file = data_dir / 'mc_9cebbd27.db'
    db = Database(old_file)
    db.set_device_info(OLD_RADIO, 'MarWoj')
    manager = DeviceManager(config=SimpleNamespace(MC_DEVICE_NAME='auto'), db=db)
    manager.on_device_identity = lambda public_key: _migrate_db_to_pubkey(db, public_key)
    manager._self_info = {'public_key': NEW_RADIO, 'name': 'Tester'}
    manager._device_name = 'Tester'

    manager._store_device_identity()

    assert _read_pubkey_from_db(old_file) == OLD_RADIO
    assert db.db_path == data_dir / 'mc_1f2e3d4c.db'
    assert db.get_device_info()['public_key'] == NEW_RADIO
    assert db.get_device_info()['name'] == 'Tester'


# ----------------------------------------------------------------------------
# R5: the server database's radio registry, and the prefix-collision guard
# ----------------------------------------------------------------------------

from app.main import _backfill_radio_registry, _resolve_db_path  # noqa: E402
from app.storage.server_db import ServerDatabase  # noqa: E402

TWIN_RADIO = '9cebbd27' + 'cc' * 28        # same 8-hex prefix as OLD_RADIO


@pytest.fixture
def registry(data_dir):
    return ServerDatabase(data_dir / 'server' / 'mc-server.db').radios


def test_each_connect_is_recorded_with_the_file_used(data_dir, registry):
    db = Database(data_dir / 'mc-webui.db')
    _migrate_db_to_pubkey(db, OLD_RADIO, registry=registry)
    _migrate_db_to_pubkey(db, NEW_RADIO, registry=registry)
    assert {r['public_key']: r['db_file'] for r in registry.list()} == {
        OLD_RADIO: 'mc_9cebbd27.db', NEW_RADIO: 'mc_1f2e3d4c.db'}


def test_a_radio_change_is_logged(data_dir, registry, caplog):
    db = Database(data_dir / 'mc-webui.db')
    _migrate_db_to_pubkey(db, OLD_RADIO, registry=registry)
    db.set_device_info(OLD_RADIO, 'MarWoj')
    _migrate_db_to_pubkey(db, NEW_RADIO, registry=registry)
    assert 'Radio changed' in caplog.text
    caplog.clear()
    _migrate_db_to_pubkey(db, NEW_RADIO, registry=registry)     # same radio again
    assert 'Radio changed' not in caplog.text


def test_the_server_database_survives_a_swap(data_dir, registry):
    db = Database(data_dir / 'mc_9cebbd27.db')
    db.set_device_info(OLD_RADIO, 'MarWoj')
    _migrate_db_to_pubkey(db, NEW_RADIO, registry=registry)
    assert (data_dir / 'server' / 'mc-server.db').exists()
    assert len(registry.list()) == 1


def test_prefix_twin_does_not_adopt_the_other_radios_file(data_dir, registry):
    """Same 8-hex prefix, different radio: the 16-hex file is used instead."""
    theirs = Database(data_dir / 'mc_9cebbd27.db')
    theirs.set_device_info(OLD_RADIO, 'MarWoj')
    theirs.insert_channel_message(channel_idx=0, sender='Kosu', content='not yours', timestamp=1)

    _migrate_db_to_pubkey(theirs, TWIN_RADIO, registry=registry)

    assert theirs.db_path == data_dir / 'mc_9cebbd27cccccccc.db'
    assert theirs.get_channel_messages(channel_idx=0) == []
    assert history(data_dir / 'mc_9cebbd27.db') == ['not yours']
    assert registry.get(TWIN_RADIO)['db_file'] == 'mc_9cebbd27cccccccc.db'


def test_prefix_twin_switches_to_its_existing_long_file(data_dir):
    mine = Database(data_dir / 'mc_9cebbd27cccccccc.db')
    mine.set_device_info(TWIN_RADIO, 'Twin')
    mine.insert_channel_message(channel_idx=0, sender='Kosu', content='twin history', timestamp=1)
    other = Database(data_dir / 'mc_9cebbd27.db')
    other.set_device_info(OLD_RADIO, 'MarWoj')

    _migrate_db_to_pubkey(other, TWIN_RADIO)

    assert other.db_path == data_dir / 'mc_9cebbd27cccccccc.db'
    assert [m['content'] for m in other.get_channel_messages(channel_idx=0)] == ['twin history']


def test_startup_counts_long_names_as_radio_files(data_dir, monkeypatch):
    import app.main as main
    monkeypatch.setattr(main.config, 'MC_DB_PATH', '')
    monkeypatch.setattr(main.config, 'MC_CONFIG_DIR', str(data_dir))
    long_file = data_dir / 'mc_9cebbd27cccccccc.db'
    Database(long_file).set_device_info(TWIN_RADIO, 'Twin')
    assert _resolve_db_path() == long_file
    assert long_file.exists()                     # never renamed as a "legacy" file


def test_backfill_registers_radio_files_once(data_dir, registry):
    Database(data_dir / 'mc_9cebbd27.db').set_device_info(OLD_RADIO, 'MarWoj')
    Database(data_dir / 'mc_1f2e3d4c.db').set_device_info(NEW_RADIO, 'Tester')
    Database(data_dir / 'mc-webui.db')            # no device row: skipped
    _backfill_radio_registry(registry, data_dir)
    assert sorted(r['db_file'] for r in registry.list()) == ['mc_1f2e3d4c.db', 'mc_9cebbd27.db']
    registry.record_connected(NEW_RADIO, 'moved.db')
    _backfill_radio_registry(registry, data_dir)  # not empty any more: no-op
    assert registry.get(NEW_RADIO)['db_file'] == 'moved.db'


def test_rename_runs_on_the_writer_and_writes_follow_the_new_file(data_dir):
    """R6: the writer's connection to the old name is closed before the rename."""
    db = Database(data_dir / 'mc-webui.db')
    db.set_device_info(OLD_RADIO, 'MarWoj')            # opens the writer's connection
    _migrate_db_to_pubkey(db, OLD_RADIO)
    db.insert_channel_message(channel_idx=0, sender='Kosu', content='after', timestamp=2)
    assert db.db_path == data_dir / 'mc_9cebbd27.db'
    assert not (data_dir / 'mc-webui.db').exists()
    assert history(data_dir / 'mc_9cebbd27.db') == ['after']
