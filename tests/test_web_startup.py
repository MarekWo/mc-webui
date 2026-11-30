"""/health while create_app() upgrades a database (app/web/startup.py)."""

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app.storage import progress
from app.storage.migrations.runner import Migration, migrate
from app.web import startup

ROOT = Path(__file__).resolve().parents[1]


def req(port, path='/health', timeout=3):
    with socket.create_connection(('127.0.0.1', port), timeout) as s:
        s.settimeout(timeout)
        s.sendall(f'GET {path} HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n'.encode())
        data = b''
        while chunk := s.recv(4096):
            data += chunk
    return data


@pytest.fixture
def listener():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    s.listen(64)
    s.setblocking(False)
    yield s
    s.close()


@pytest.fixture
def port(listener):
    return listener.getsockname()[1]


def test_health_is_ok_and_the_rest_says_upgrading(listener, port):
    with startup.StartupResponder([listener]), progress.working('database upgrade'):
        for path in ('/health', '/health?x=1', '/health/strict'):
            assert req(port, path).startswith(b'HTTP/1.1 200 ')
        for path in ('/', '/api/version', '/healthy', '/socket.io/?EIO=4'):
            answer = req(port, path)
            assert answer.startswith(b'HTTP/1.1 503 ') and b'Retry-After' in answer
        assert b'upgrading its database' in req(port, '/')
        assert b'"error": "upgrading"' in req(port, '/api/status')


def test_silent_connections_do_not_hold_it(listener, port, monkeypatch):
    monkeypatch.setattr(startup, 'MAX_CONNS', 4)
    with startup.StartupResponder([listener]), progress.working('x'):
        silent = [socket.create_connection(('127.0.0.1', port), 3) for _ in range(20)]
        assert req(port).startswith(b'HTTP/1.1 200 ')
        for s in silent:
            s.close()


def test_without_database_work_nothing_is_answered(listener, port):
    """A start that hangs elsewhere must still look unhealthy."""
    with startup.StartupResponder([listener]):
        with pytest.raises(OSError):
            req(port, timeout=1)


def test_an_upgrade_without_end_stops_being_healthy(listener, port, monkeypatch):
    monkeypatch.setattr(progress, 'MAX_SECONDS', 0)
    with startup.StartupResponder([listener]), progress.working('x'):
        with pytest.raises(OSError):
            req(port, timeout=1)


def test_a_connection_left_over_goes_to_the_app(listener, port):
    """After the load the listener is the worker's again, still open."""
    with startup.StartupResponder([listener]), progress.working('x'):
        req(port)
    with socket.create_connection(('127.0.0.1', port), 3):
        listener.setblocking(True)
        listener.accept()[0].close()


def test_only_pending_migrations_count_as_work(tmp_path):
    seen = []
    migs = [Migration(1, 'm', lambda c: seen.append(progress.current()), True)]
    migrate(tmp_path / 'x.db', migs)
    migrate(tmp_path / 'x.db', migs)
    assert seen == ['database upgrade', None] and progress.current() is None


def test_progress_ends_with_an_exception():
    with pytest.raises(ValueError):
        with progress.working('x'):
            raise ValueError()
    assert progress.current() is None


# ---------------------------------------------------------------- real gunicorn

CONF = """
import sys
sys.path.insert(0, {root!r})
worker_class = 'app.web.worker.Worker'
bind = '127.0.0.1:{port}'
workers, threads, graceful_timeout = 1, 2, 2
"""

# create_app() upgrading for a while, then the app (or a failure)
APP = """
import os, sys, time
from app.storage import progress
with progress.working('database upgrade'):
    until = time.monotonic() + 30
    while not os.path.exists('go') and time.monotonic() < until:
        time.sleep(0.05)
if os.path.exists('fail'):
    raise RuntimeError('migration failed')

def app(environ, start_response):
    start_response('200 OK', [('Content-Length', '3')])
    return [b'app']
"""


@pytest.fixture
def server(tmp_path, listener, port):
    pytest.importorskip('fcntl', reason='gunicorn needs a Unix system')
    pytest.importorskip('gunicorn')
    listener.close()
    (tmp_path / 'conf.py').write_text(CONF.format(root=str(ROOT), port=port))
    (tmp_path / 'slow.py').write_text(APP)
    proc = subprocess.Popen([sys.executable, '-m', 'gunicorn', '-c', 'conf.py', 'slow:app'],
                            cwd=tmp_path, env=dict(os.environ, PYTHONPATH=str(ROOT)),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 15
    while True:
        try:
            assert b'200 OK' in req(port)
            break
        except OSError:
            assert time.monotonic() < deadline and proc.poll() is None
            time.sleep(0.05)
    yield proc, port, tmp_path
    if proc.poll() is None:
        proc.kill()
        proc.wait(10)


def test_gunicorn_answers_during_the_load_and_then_serves(server):
    proc, port, where = server
    assert b'OK (database upgrade)' in req(port)
    assert b'503' in req(port, '/api/version').split(b'\r\n')[0]
    (where / 'go').touch()
    deadline = time.monotonic() + 10
    while not req(port, '/').endswith(b'app'):       # 503 until then, never a reset
        assert time.monotonic() < deadline
        time.sleep(0.05)


def test_a_failed_start_still_halts_the_server(server):
    proc, port, where = server
    (where / 'fail').touch()
    (where / 'go').touch()
    assert proc.wait(15) == 3


def test_sigterm_during_the_upgrade_ends_it(server):
    proc, port, where = server
    proc.send_signal(signal.SIGTERM)
    assert proc.wait(10) == 0
