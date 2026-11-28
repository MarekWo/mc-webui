"""Graceful shutdown of the `python -m app.main` process (R3)."""
import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

import app.main as main  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


class StopRecorder:
    def __init__(self):
        self.stops = 0

    def stop(self):
        self.stops += 1
        return True


@pytest.fixture
def fresh_shutdown(monkeypatch):
    monkeypatch.setattr(main, '_shut_down', False)
    monkeypatch.setattr(main, 'db', None)
    monkeypatch.setattr(main, 'server_db', None)
    monkeypatch.setattr('app.archiver.manager.stop_scheduler', lambda: None)


def test_shutdown_stops_the_radio_once(monkeypatch, fresh_shutdown):
    dm = StopRecorder()
    monkeypatch.setattr(main, 'device_manager', dm)
    main.shutdown()
    main.shutdown()
    assert dm.stops == 1


def test_shutdown_closes_the_databases_after_the_radio(monkeypatch, fresh_shutdown):
    order = []

    class Rec:
        def __init__(self, name):
            self.name = name

        def stop(self):
            order.append(self.name)

        def close(self, timeout=2.0):
            order.append(self.name)
    monkeypatch.setattr(main, 'device_manager', Rec('radio'))
    monkeypatch.setattr(main, 'db', Rec('db'))
    monkeypatch.setattr(main, 'server_db', Rec('server_db'))
    main.shutdown()
    assert order == ['radio', 'db', 'server_db']


def test_shutdown_before_create_app_is_harmless(monkeypatch, fresh_shutdown):
    monkeypatch.setattr(main, 'device_manager', None)
    main.shutdown()


def test_install_registers_sigterm_and_atexit(monkeypatch):
    registered, handlers = [], {}
    monkeypatch.setattr('atexit.register', registered.append)
    monkeypatch.setattr('signal.signal', lambda sig, h: handlers.__setitem__(sig, h))
    main.install_shutdown_handlers()
    assert registered == [main.shutdown]
    assert signal.SIGTERM in handlers


def test_create_app_installs_no_process_handlers(monkeypatch, make_app):
    calls = []
    monkeypatch.setattr('atexit.register', lambda *a: calls.append('atexit'))
    monkeypatch.setattr('signal.signal', lambda *a: calls.append('signal'))
    make_app()
    assert calls == []


SCRIPT = textwrap.dedent('''
    import asyncio, sys, threading, time
    sys.path.insert(0, {root!r})
    import app.main as main
    from app.device_manager import DeviceManager
    from types import SimpleNamespace

    class MC:
        async def disconnect(self):
            print('DISCONNECTED', flush=True)

    dm = DeviceManager(config=SimpleNamespace(MC_DEVICE_NAME='auto', use_ble=False), db=None)
    up = threading.Event()
    async def connect():
        dm.mc = MC(); dm._connected = True; up.set()
    dm._connect = connect
    dm.start()
    up.wait(5)
    main.device_manager = dm
    main.install_shutdown_handlers()
    print('READY', flush=True)
    while True:
        time.sleep(0.1)
''')


@pytest.mark.skipif(os.name != 'posix', reason='SIGTERM delivery to a child is POSIX-only')
def test_sigterm_disconnects_the_radio_and_exits_0(tmp_path):
    script = tmp_path / 'run.py'
    script.write_text(SCRIPT.format(root=str(ROOT)))
    env = dict(os.environ, MC_CONFIG_DIR=str(tmp_path))
    proc = subprocess.Popen([sys.executable, str(script)], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True, env=env, cwd=tmp_path)
    try:
        lines = []
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            line = proc.stdout.readline()
            lines.append(line)
            if line.startswith('READY') or not line:
                break
        assert any(l.startswith('READY') for l in lines), ''.join(lines)
        t0 = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=10)
        assert proc.returncode == 0, out
        assert time.monotonic() - t0 < 7.5
        assert 'DISCONNECTED' in out
    finally:
        if proc.poll() is None:
            proc.kill()
