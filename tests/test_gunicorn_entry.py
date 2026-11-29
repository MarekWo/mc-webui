"""The gunicorn entry point (ADR-006) and the long-lived connection guard."""
import importlib.util
from pathlib import Path

import pytest

from app.web.connections import ConnectionLimiter

ROOT = Path(__file__).resolve().parents[1]


def load_conf(monkeypatch, **env):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    spec = importlib.util.spec_from_file_location('gconf', ROOT / 'gunicorn.conf.py')
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_one_worker_gthread_128_threads_no_preload(monkeypatch):
    conf = load_conf(monkeypatch)
    assert conf.workers == 1 and conf.worker_class == 'gthread'
    assert conf.threads == 128 and conf.preload_app is False
    assert conf.graceful_timeout < 10
    assert callable(conf.post_worker_init)


def test_forwarded_headers_only_with_trust_proxy(monkeypatch):
    assert load_conf(monkeypatch).forwarded_allow_ips == '127.0.0.1'
    assert load_conf(monkeypatch, MC_TRUST_PROXY='true').forwarded_allow_ips == '*'


def test_sigterm_hook_stops_the_app(monkeypatch):
    import signal
    conf = load_conf(monkeypatch)
    installed = {}
    monkeypatch.setattr(signal, 'signal', lambda sig, fn: installed.setdefault(sig, fn))
    conf.post_worker_init(object())
    calls = []
    from app import main
    monkeypatch.setattr(main, 'shutdown', lambda: calls.append('shutdown'))
    import os
    monkeypatch.setattr(os, '_exit', lambda code: calls.append(('exit', code)))
    installed[signal.SIGTERM](signal.SIGTERM, None)
    assert calls == ['shutdown', ('exit', 0)]


def test_dockerfile_runs_gunicorn():
    text = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
    assert 'CMD ["gunicorn", "-c", "gunicorn.conf.py", "app.wsgi:app"]' in text
    assert 'COPY gunicorn.conf.py' in text


def test_limiter_keeps_http_threads_free():
    lim = ConnectionLimiter(limit=2)
    assert lim.acquire('a') and lim.acquire('b')
    assert not lim.acquire('c')
    assert lim.acquire('a')              # already counted
    lim.release('a')
    assert lim.acquire('c') and lim.open_count == 2


def test_default_limit_reserves_16(monkeypatch):
    from app.web import connections
    monkeypatch.delenv('MC_MAX_LONG_LIVED', raising=False)
    monkeypatch.setenv('MC_GUNICORN_THREADS', '64')
    assert connections.default_limit() == 48


def test_socket_refused_when_busy(make_app, monkeypatch):
    from app.main import socketio
    from app.web import connections
    monkeypatch.setattr(connections.limiter, 'limit', 0)
    app = make_app(auth='off')
    with app.test_client() as c:
        sc = socketio.test_client(app, namespace='/chat', flask_test_client=c)
        assert not sc.is_connected('/chat')
