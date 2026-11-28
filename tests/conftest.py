"""
Shared fixtures. See tests/README.md for the overview and tests/fakes.py for
the doubles (fake firmware, fake Socket.IO, fake clock).

Fixtures that need the meshcore library skip cleanly where it is missing.
"""

import logging

import pytest

from app.config import RuntimeConfig, config
from app.database import Database


def pytest_report_header(config):
    try:
        import meshcore
        from importlib.metadata import version
        return f"meshcore {version('meshcore')} ({meshcore.__file__})"
    except Exception as exc:  # pragma: no cover - only without the lib
        return f"meshcore not importable: {exc}"


# ----------------------------------------------------------------------------
# Database and data directory
# ----------------------------------------------------------------------------

class _FastSqlite:
    """app.storage.connection's view of sqlite3: connections skip fsync (synchronous=OFF).

    Durability is irrelevant for temp test files and fsync dominated the
    suite's run time. Only the name inside app.database is replaced; behaviour
    (transactions, constraints, WAL) is unchanged.
    """

    def __init__(self, real):
        self._real = real

    def connect(self, *args, **kwargs):
        conn = self._real.connect(*args, **kwargs)
        conn.execute('PRAGMA synchronous=OFF')
        return conn

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture(autouse=True)
def _fast_sqlite(monkeypatch):
    import sqlite3
    import app.storage.connection as connection
    # The one module that calls sqlite3.connect() (tests/test_layering.py
    # keeps it that way, or this patch would silently stop applying).
    monkeypatch.setattr(connection, 'sqlite3', _FastSqlite(sqlite3))


@pytest.fixture(autouse=True)
def _db_off_the_loop(request):
    """R6: the radio loop never waits on the database. Any wait on a thread
    running an asyncio loop raises, unless the test is marked db_on_loop_ok."""
    from app.storage import connection
    start = len(connection.LOOP_GUARD_HITS)
    strict = request.node.get_closest_marker('db_on_loop_ok') is None
    old, connection.STRICT_LOOP_GUARD = connection.STRICT_LOOP_GUARD, strict
    old_rec, connection.RECORD_LOOP_GUARD = connection.RECORD_LOOP_GUARD, True
    yield
    connection.STRICT_LOOP_GUARD = old
    connection.RECORD_LOOP_GUARD = old_rec
    hits = connection.LOOP_GUARD_HITS[start:]
    # Checked here too: a handler's broad `except Exception` may have
    # swallowed the DatabaseOnLoopError raised at the call site.
    if strict and hits:
        pytest.fail('database wait on the radio loop:\n' + hits[0][1])

    if hits and request.config.getoption('--loop-guard-report', default=False):
        import os
        with open(os.environ.get('LOOP_GUARD_FILE', '/tmp/loop_guard.txt'), 'a') as f:
            for what, where in hits:
                f.write(f'== {request.node.nodeid} :: {what}\n{where}\n')


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_runtest_teardown(item, nextitem):
    """Each Database has a writer thread holding its file open (R6): end them
    before any fixture tears down, so temp directories can be removed on
    Windows too."""
    from app.storage.writer import stop_all
    stop_all()
    yield


@pytest.fixture
def db(tmp_path):
    """A real Database on a temp file (schema and migrations applied)."""
    return Database(tmp_path / 'test.db')


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    """Points MC_CONFIG_DIR (console history files, backups, ...) at a temp dir."""
    path = tmp_path / 'config'
    path.mkdir()
    monkeypatch.setattr(config, 'MC_CONFIG_DIR', str(path))
    return path


# ----------------------------------------------------------------------------
# Process-wide state the app keeps in module globals
# ----------------------------------------------------------------------------

def _reset_route_state():
    from app.routes import api
    api.invalidate_channels_cache()
    api.invalidate_contacts_cache()
    api._vacuum_state.update(
        running=False, started_at=None, finished_at=None, result=None, error=None)


@pytest.fixture
def clean_globals(monkeypatch):
    """Resets the module-level state that create_app() and the routes keep."""
    import app.main as main
    from app.archiver import manager as archiver

    monkeypatch.setattr(RuntimeConfig, '_device_name', None)
    monkeypatch.setattr(RuntimeConfig, '_device_name_source', 'config')
    monkeypatch.setattr(main, 'db', None)
    monkeypatch.setattr(main, 'device_manager', None)
    monkeypatch.setattr(main, 'server_db', None)
    monkeypatch.setattr(archiver, '_app', None)
    _reset_route_state()
    root_handlers = list(logging.getLogger().handlers)
    yield
    _reset_route_state()
    for handler in logging.getLogger().handlers:
        if handler not in root_handlers:
            logging.getLogger().removeHandler(handler)


# ----------------------------------------------------------------------------
# Fake radio
# ----------------------------------------------------------------------------

@pytest.fixture
def device(db, monkeypatch):
    """DeviceHarness: a real, connected DeviceManager on a fake radio (tests/fakes.py)."""
    pytest.importorskip('meshcore', reason='the fake radio is built on meshcore events')
    from tests.fakes import DeviceHarness
    harness = DeviceHarness(db, monkeypatch)
    yield harness
    harness.close()


# ----------------------------------------------------------------------------
# Flask app in test mode
# ----------------------------------------------------------------------------

@pytest.fixture
def make_app(db, config_dir, clean_globals):
    """Factory: make_app(manager=None) -> Flask app from create_app(testing=True).

    Without a manager the app gets a real, never-started DeviceManager, i.e.
    the "device not connected" state.
    """
    pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')
    from app.main import create_app

    def factory(manager=None):
        return create_app(testing=True, database=db, manager=manager)
    return factory


@pytest.fixture
def app(make_app):
    return make_app()


@pytest.fixture
def client(app):
    with app.test_client() as test_client:
        yield test_client


@pytest.fixture
def device_app(make_app, device):
    """App whose device manager is the connected fake radio of ``device``."""
    return make_app(manager=device.dm)


@pytest.fixture
def device_client(device_app):
    with device_app.test_client() as test_client:
        yield test_client


def pytest_addoption(parser):
    parser.addoption('--loop-guard-report', action='store_true', default=False,
                     help='write database waits on asyncio loop threads to $LOOP_GUARD_FILE')
