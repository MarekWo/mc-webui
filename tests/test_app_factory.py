"""
create_app() test mode and the import-time side effects removed for v3 stage 2
(audit T4, T5).

Test mode must build the same app without starting anything; the production
path must still start everything, in the same order. The second half is
the guard against the test mode drifting away from what actually runs.

Run: python -m pytest tests/test_app_factory.py -v
"""

import logging
import subprocess
import sys
import threading
from pathlib import Path

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

import app.main as main  # noqa: E402
from app.archiver import manager as archiver  # noqa: E402
from app.config import Config  # noqa: E402
from app.device_manager import DeviceManager  # noqa: E402
from app.log_handler import MemoryLogHandler  # noqa: E402
from app.observer import ObserverManager  # noqa: E402

REPO = Path(__file__).resolve().parent.parent


# ================================================================
# Test mode
# ================================================================

class TestTestingMode:
    def test_starts_no_thread_handler_or_scheduler(self, db, config_dir, clean_globals,
                                                   monkeypatch):
        started = []
        monkeypatch.setattr(DeviceManager, 'start', lambda self: started.append('device'))
        monkeypatch.setattr(ObserverManager, 'start_advert_scheduler',
                            lambda self: started.append('adverts'))
        threads_before = set(threading.enumerate())
        handlers_before = list(logging.getLogger().handlers)

        app = main.create_app(testing=True, database=db)

        assert started == []
        # The database's own writer thread (R6, started by the first write) is
        # storage, not an app service; anything else would be a leak.
        new = {t for t in set(threading.enumerate()) - threads_before if t.name != 'db-writer'}
        assert new == set()
        assert logging.getLogger().handlers == handlers_before
        assert archiver._scheduler is None
        assert app.config['TESTING'] is True

    def test_injects_database_and_builds_an_unstarted_device_manager(self, app, db):
        assert app.db is db
        assert isinstance(app.device_manager, DeviceManager)
        assert app.device_manager.is_connected is False
        assert app.device_manager._thread is None
        # cli._get_dm() falls back to these module globals outside a request
        assert main.db is db
        assert main.device_manager is app.device_manager
        assert app.observer_manager.device_manager is app.device_manager
        assert app.diagnostics.device_manager is app.device_manager

    def test_injected_manager_is_used(self, make_app):
        manager = object()
        app = make_app(manager=manager)
        assert app.device_manager is manager
        assert main.device_manager is manager

    def test_needs_a_database(self, clean_globals):
        with pytest.raises(ValueError):
            main.create_app(testing=True)

    def test_blueprints_are_registered(self, app):
        assert {'views', 'api', 'i18n'} <= set(app.blueprints)

    def test_health_page_and_status_answer_without_a_device(self, client):
        assert client.get('/health').status_code == 200
        assert client.get('/').status_code == 200
        status = client.get('/api/status')
        assert status.status_code == 200
        assert status.get_json()['connected'] is False


# ================================================================
# Production path: unchanged wiring and order
# ================================================================

class TestProductionWiring:
    def test_starts_everything_in_order(self, tmp_path, config_dir, clean_globals,
                                        monkeypatch):
        record = []
        monkeypatch.setattr(main, 'configure_logging', lambda: record.append('logging'))
        monkeypatch.setattr(main, '_resolve_db_path', lambda: tmp_path / 'mc-webui.db')
        monkeypatch.setattr(main, '_migrate_legacy_settings_files',
                            lambda db: record.append('legacy_files'))
        monkeypatch.setattr(ObserverManager, 'start_advert_scheduler',
                            lambda self: record.append('advert_scheduler'))
        monkeypatch.setattr(
            DeviceManager, 'start',
            lambda self: record.append(('device_start', callable(self.on_device_identity))))
        monkeypatch.setattr(main, '_start_device_name_watch',
                            lambda: record.append('device_name_watch'))
        monkeypatch.setattr(archiver, 'set_flask_app', lambda a: record.append('archiver_app'))
        monkeypatch.setattr(archiver, 'schedule_daily_archiving',
                            lambda: record.append('daily_archiving'))
        monkeypatch.setattr(archiver, 'init_retention_schedule',
                            lambda db=None: record.append('retention'))

        app = main.create_app()

        assert record == [
            'logging',
            'legacy_files',
            'advert_scheduler',
            ('device_start', True),
            'device_name_watch',
            'archiver_app',
            'daily_archiving',
            'retention',
        ]
        assert app.config['TESTING'] is False
        assert app.db.db_path == tmp_path / 'mc-webui.db'
        assert any(isinstance(h, MemoryLogHandler) for h in logging.getLogger().handlers)

    def test_configure_logging(self, monkeypatch):
        dm_logger = logging.getLogger('app.device_manager')
        radio_logger = logging.getLogger('app.radio')
        werkzeug = logging.getLogger('werkzeug')
        monkeypatch.setattr(dm_logger, 'level', logging.NOTSET)
        monkeypatch.setattr(radio_logger, 'level', logging.NOTSET)
        monkeypatch.setattr(werkzeug, 'filters', list(werkzeug.filters))

        main.configure_logging()

        assert dm_logger.level == logging.DEBUG
        assert radio_logger.level == logging.DEBUG     # R3: gateway logs moved there
        assert any(isinstance(f, main.WerkzeugWebSocketFilter) for f in werkzeug.filters)


# ================================================================
# Import-time side effects (T4)
# ================================================================

def test_importing_the_app_runs_no_git_and_sets_no_log_level():
    code = (
        "import logging, app.main, app.version\n"
        "print(app.version._resolved is None)\n"
        "print(logging.getLogger('app.device_manager').level)\n"
    )
    out = subprocess.run([sys.executable, '-c', code], cwd=REPO, capture_output=True,
                         text=True, check=True).stdout.split()
    assert out == ['True', '0']


def test_version_fields_resolve_on_first_use():
    from app import version
    info = version.get_version_info()
    assert set(info) == {'RELEASE_VERSION', 'VERSION_STRING', 'DOCKER_TAG', 'GIT_BRANCH'}
    assert version.VERSION_STRING == info['VERSION_STRING']
    with pytest.raises(AttributeError):
        version.NOT_A_FIELD  # noqa: B018


def test_config_reads_the_environment_it_is_given():
    cfg = Config({'MC_TCP_HOST': '10.0.0.5', 'MC_TCP_PORT': '5000', 'MC_DEMO': 'TRUE'})
    assert cfg.transport_type == 'tcp'
    assert cfg.MC_TCP_PORT == 5000
    assert cfg.MC_DEMO is True
    defaults = Config({})
    assert defaults.transport_type == 'serial'
    assert defaults.MC_SERIAL_PORT == '/dev/ttyUSB0'
    assert defaults.FLASK_PORT == 5000


@pytest.mark.parametrize('frozen_release', ['2.19.0', None])
def test_frozen_version_file_wins_over_git(monkeypatch, frozen_release):
    """Published images carry app/version_frozen.py (CI runs 'freeze' before
    the build); its fields win, RELEASE_VERSION only when the file has one."""
    import types
    from app import version
    frozen = types.ModuleType('app.version_frozen')
    frozen.VERSION_STRING = '2026.11.28+abc1234'
    frozen.DOCKER_TAG = '2026.11.28-abc1234'
    frozen.GIT_BRANCH = 'main'
    if frozen_release:
        frozen.RELEASE_VERSION = frozen_release
    monkeypatch.setitem(sys.modules, 'app.version_frozen', frozen)
    monkeypatch.setattr(version, '_resolved', None)
    monkeypatch.setattr(version, 'get_git_version',
                        lambda: pytest.fail('git must not run when a frozen file exists'))

    info = version.get_version_info()

    assert info['VERSION_STRING'] == '2026.11.28+abc1234'
    assert info['DOCKER_TAG'] == '2026.11.28-abc1234'
    assert info['GIT_BRANCH'] == 'main'
    assert info['RELEASE_VERSION'] == (frozen_release or version.get_release_version())


# ================================================================
# Server-level database (R5)
# ================================================================

class TestServerDatabaseWiring:
    def test_test_mode_builds_it_next_to_the_injected_database(self, app, db):
        assert app.server_db.path == db.db_path.parent / 'server' / 'mc-server.db'
        assert main.server_db is app.server_db

    def test_an_injected_one_is_used(self, db, config_dir, clean_globals, tmp_path):
        from app.storage.server_db import ServerDatabase
        sdb = ServerDatabase(tmp_path / 'elsewhere' / 's.db')
        app = main.create_app(testing=True, database=db, server_database=sdb)
        assert app.server_db is sdb

    def test_production_opens_it_from_the_config(self, tmp_path, config_dir, clean_globals,
                                                 monkeypatch):
        for name in ('configure_logging', '_migrate_legacy_settings_files',
                     '_start_device_name_watch'):
            monkeypatch.setattr(main, name, lambda *a, **k: None)
        monkeypatch.setattr(main, '_resolve_db_path', lambda: tmp_path / 'mc-webui.db')
        monkeypatch.setattr(ObserverManager, 'start_advert_scheduler', lambda self: None)
        monkeypatch.setattr(DeviceManager, 'start', lambda self: None)
        monkeypatch.setattr(archiver, 'set_flask_app', lambda a: None)
        monkeypatch.setattr(archiver, 'schedule_daily_archiving', lambda: None)
        monkeypatch.setattr(archiver, 'init_retention_schedule', lambda db=None: None)
        app = main.create_app()
        assert app.server_db.path == main.config.server_db_path
        assert app.server_db.path.is_relative_to(config_dir)
