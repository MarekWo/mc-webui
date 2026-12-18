"""
Shared fixtures. See tests/README.md for the overview and tests/fakes.py for
the doubles (fake firmware, fake Socket.IO, fake clock).

Fixtures that need the meshcore library skip cleanly where it is missing.
"""

import logging
import os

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


class EchoTimers:
    """The echo-check timers of channel sends (T25), held instead of started.
    ``run()`` fires the due ones in order; nothing fires by itself."""

    def __init__(self):
        self.pending = []           # [(seconds, fn)]

    def start(self, seconds, fn):
        self.pending.append((seconds, fn))

    def run(self):
        """Fire the timers armed so far (not those they arm); their delays."""
        due, self.pending = self.pending, []
        for _, fn in due:
            fn()
        return [s for s, _ in due]


@pytest.fixture(autouse=True)
def echo_timers(monkeypatch):
    from app.services import messaging
    timers = EchoTimers()
    monkeypatch.setattr(messaging.ChannelMessagingService, '_start_timer',
                        staticmethod(timers.start))
    return timers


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
    from app.web.connections import limiter
    limiter._open.clear()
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
    monkeypatch.setattr(main, 'auth_guard', None)
    monkeypatch.setattr(main, 'ws_hub', None)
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

# MC_TEST_AUTH=on runs the whole suite with auth on and every test client
# signed in as the owner in a browser session (cookie + CSRF header): the
# proof that "the web UI logs in and then everything works as before" (R13).
AUTH_ON = os.environ.get('MC_TEST_AUTH', '').lower() == 'on'


@pytest.fixture(autouse=True)
def _cheap_password_hashing():
    """Argon2 at its cheapest: the suite hashes hundreds of passwords."""
    from app.auth import passwords
    passwords.set_parameters(time_cost=1, memory_cost=8, parallelism=1)
    yield
    passwords.reset_parameters()


def sign_in_owner(app, test_client):
    """Give ``test_client`` an owner browser session (cookie + CSRF header).
    Returns the session id."""
    session_id = app.auth.create_session('127.0.0.1', 'pytest')
    test_client.set_cookie(app.auth_guard.cookie_name, session_id)
    test_client.environ_base['HTTP_X_CSRF_TOKEN'] = app.auth.csrf_token(session_id)
    return session_id


@pytest.fixture
def make_app(db, config_dir, clean_globals):
    """Factory: make_app(manager=None, auth=None) -> Flask app from
    create_app(testing=True).

    Without a manager the app gets a real, never-started DeviceManager, i.e.
    the "device not connected" state. Auth is off unless asked for (or the
    suite runs with MC_TEST_AUTH=on).
    """
    pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')
    from app.main import create_app

    def factory(manager=None, auth=None):
        if auth is None and AUTH_ON:
            auth = 'on'
        return create_app(testing=True, database=db, manager=manager, auth=auth)
    return factory


@pytest.fixture
def app(make_app):
    return make_app()


def signed_in_client(app):
    """app.test_client(), signed in as the owner when MC_TEST_AUTH=on."""
    test_client = app.test_client()
    if AUTH_ON and app.auth_guard.enabled:
        if not app.auth.has_password():
            app.auth.reset_password('pytest-owner-password', source='cli')
        sign_in_owner(app, test_client)
    return test_client


@pytest.fixture
def client(app):
    with signed_in_client(app) as test_client:
        yield test_client


@pytest.fixture
def device_app(make_app, device):
    """App whose device manager is the connected fake radio of ``device``."""
    return make_app(manager=device.dm)


@pytest.fixture
def device_client(device_app):
    with signed_in_client(device_app) as test_client:
        yield test_client


def pytest_addoption(parser):
    parser.addoption('--loop-guard-report', action='store_true', default=False,
                     help='write database waits on asyncio loop threads to $LOOP_GUARD_FILE')
