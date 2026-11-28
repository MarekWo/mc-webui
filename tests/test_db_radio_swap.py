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
