"""R19: 3.0 refuses a data directory that only 2.x can import (app/storage/legacy_data.py)."""

import logging
import sqlite3

import pytest

from app.database import Database
from app.storage.legacy_data import (
    UPGRADE_VIA,
    LegacyDataDirError,
    check_data_dir,
    find_legacy_data,
)


def _db_with_message(path):
    db = Database(path)
    db.insert_channel_message(0, 'Kosu', 'hello', 1_700_000_000)
    db.close()


class TestDetection:
    def test_clean_dir_passes(self, tmp_path):
        assert find_legacy_data(tmp_path) == []
        check_data_dir(tmp_path)              # no raise

    def test_dir_with_a_used_database_passes(self, tmp_path):
        _db_with_message(tmp_path / 'mc_9cebbd27.db')
        (tmp_path / '.webui_settings.json.bak').write_text('{}')
        (tmp_path / '.read_status.json.bak').write_text('{}')
        assert find_legacy_data(tmp_path) == []

    def test_missing_dir_passes(self, tmp_path):
        assert find_legacy_data(tmp_path / 'nope') == []

    def test_msgs_without_a_database(self, tmp_path):
        (tmp_path / 'MarWoj.msgs').write_text('{}\n')
        reasons = find_legacy_data(tmp_path)
        assert len(reasons) == 1 and 'MarWoj.msgs' in reasons[0]

    def test_msgs_next_to_an_empty_database(self, tmp_path):
        Database(tmp_path / 'mc-webui.db').close()        # schema, no rows
        (tmp_path / 'MarWoj.msgs').write_text('{}\n')
        assert len(find_legacy_data(tmp_path)) == 1

    def test_msgs_next_to_a_database_without_tables(self, tmp_path):
        sqlite3.connect(tmp_path / 'mc-webui.db').close()
        (tmp_path / 'MarWoj.msgs').write_text('{}\n')
        assert len(find_legacy_data(tmp_path)) == 1

    def test_msgs_next_to_a_database_with_messages_passes(self, tmp_path):
        """The v1 file was imported by 2.x (it is never deleted): nothing to do."""
        _db_with_message(tmp_path / 'mc_9cebbd27.db')
        (tmp_path / 'MarWoj.msgs').write_text('{}\n')
        assert find_legacy_data(tmp_path) == []

    def test_a_dm_counts_as_used(self, tmp_path):
        db = Database(tmp_path / 'mc_9cebbd27.db')
        db.insert_direct_message(None, 'in', 'hi', 1_700_000_000)   # no contact row needed
        db.close()
        (tmp_path / 'MarWoj.msgs').write_text('{}\n')
        assert find_legacy_data(tmp_path) == []

    def test_explicit_db_path_elsewhere_is_consulted(self, tmp_path):
        data, elsewhere = tmp_path / 'data', tmp_path / 'db'
        data.mkdir(), elsewhere.mkdir()
        _db_with_message(elsewhere / 'radio.db')
        (data / 'MarWoj.msgs').write_text('{}\n')
        assert len(find_legacy_data(data)) == 1
        assert find_legacy_data(data, [elsewhere / 'radio.db']) == []

    def test_unreadable_database_does_not_refuse(self, tmp_path):
        (tmp_path / 'mc-webui.db').write_bytes(b'not a database' * 100)
        (tmp_path / 'MarWoj.msgs').write_text('{}\n')
        assert find_legacy_data(tmp_path) == []

    @pytest.mark.parametrize('name', ['.webui_settings.json', '.read_status.json'])
    def test_json_file_not_renamed(self, tmp_path, name):
        _db_with_message(tmp_path / 'mc_9cebbd27.db')     # even with a used database
        (tmp_path / name).write_text('{}')
        reasons = find_legacy_data(tmp_path)
        assert len(reasons) == 1 and name in reasons[0]

    def test_settings_file_next_to_imported_settings_only_warns(self, tmp_path, caplog):
        """2.x skips the file for good once manual_add_contacts is in the DB, so
        a healthy 2.x install can carry it (Marek, 2026-11-30)."""
        db = Database(tmp_path / 'mc_9cebbd27.db')
        db.set_setting_json('manual_add_contacts', False)      # a stored value, even False
        db.close()
        (tmp_path / '.webui_settings.json').write_text('{}')
        with caplog.at_level(logging.WARNING, logger='app.storage.legacy_data'):
            check_data_dir(tmp_path)          # no raise
        assert '.webui_settings.json' in caplog.text and 'ignored' in caplog.text

    def test_settings_in_an_explicit_db_elsewhere_count(self, tmp_path):
        data, elsewhere = tmp_path / 'data', tmp_path / 'db'
        data.mkdir(), elsewhere.mkdir()
        db = Database(elsewhere / 'radio.db')
        db.set_setting_json('manual_add_contacts', True)
        db.close()
        (data / '.webui_settings.json').write_text('{}')
        assert len(find_legacy_data(data)) == 1
        assert find_legacy_data(data, [elsewhere / 'radio.db']) == []

    def test_other_settings_do_not_count_as_imported(self, tmp_path):
        db = Database(tmp_path / 'mc_9cebbd27.db')
        db.set_setting_json('notification_profiles', [])
        db.close()
        (tmp_path / '.webui_settings.json').write_text('{}')
        assert len(find_legacy_data(tmp_path)) == 1

    def test_read_status_still_refuses_with_imported_settings(self, tmp_path):
        db = Database(tmp_path / 'mc_9cebbd27.db')
        db.set_setting_json('manual_add_contacts', True)
        db.close()
        (tmp_path / '.read_status.json').write_text('{}')
        assert len(find_legacy_data(tmp_path)) == 1

    def test_all_reasons_are_listed(self, tmp_path):
        for name in ('MarWoj.msgs', '.webui_settings.json', '.read_status.json'):
            (tmp_path / name).write_text('{}')
        assert len(find_legacy_data(tmp_path)) == 3

    def test_check_leaves_the_directory_untouched(self, tmp_path):
        """Read-only: no file created, renamed or changed. SQLite's own -wal/-shm
        sidecars of a WAL database are the one exception (any reader makes them)."""
        Database(tmp_path / 'mc-webui.db').close()
        (tmp_path / 'MarWoj.msgs').write_text('{}\n')

        def files():
            return sorted((p.name, p.read_bytes()) for p in tmp_path.iterdir()
                          if not p.name.endswith(('-wal', '-shm')))
        before = files()
        with pytest.raises(LegacyDataDirError):
            check_data_dir(tmp_path)
        assert files() == before

    def test_message_names_the_version_and_the_way_out(self, tmp_path):
        (tmp_path / '.read_status.json').write_text('{}')
        with pytest.raises(LegacyDataDirError) as e:
            check_data_dir(tmp_path)
        msg = str(e.value)
        assert str(tmp_path) in msg and '.read_status.json' in msg
        assert UPGRADE_VIA in msg and '2.19' in msg
        assert '.json.bak' in msg
        assert 'with the radio connected' in msg       # v1 messages are imported only then


class TestCreateApp:
    @pytest.fixture(autouse=True)
    def _needs_main(self):
        pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

    def test_refuses_to_start_when_asked(self, db, config_dir, clean_globals, caplog):
        from app import main
        (config_dir / '.webui_settings.json').write_text('{}')
        with caplog.at_level(logging.ERROR, logger='app.main'):
            with pytest.raises(LegacyDataDirError):
                main.create_app(testing=True, database=db, check_legacy_data=True)
        assert any('Refusing to start' in r.getMessage() for r in caplog.records)

    def test_starts_on_a_clean_dir_when_asked(self, db, config_dir, clean_globals):
        from app import main
        app = main.create_app(testing=True, database=db, check_legacy_data=True)
        assert app.db is db

    def test_testing_mode_does_not_check_by_default(self, db, config_dir, clean_globals):
        from app import main
        (config_dir / '.read_status.json').write_text('{}')
        assert main.create_app(testing=True, database=db).db is db
