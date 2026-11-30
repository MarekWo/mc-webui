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


def test_one_worker_gthread_based_192_threads_no_preload(monkeypatch):
    conf = load_conf(monkeypatch)
    assert conf.workers == 1 and conf.worker_class == 'app.web.worker.Worker'
    assert conf.threads == 192 and conf.preload_app is False
    assert conf.graceful_timeout < 10
    assert callable(conf.post_worker_init)


def test_the_request_line_has_no_limit_below_the_workers_own(monkeypatch):
    """gunicorn's 4094 refused update polls (6309 bytes seen); > 8190 is not settable."""
    assert load_conf(monkeypatch).limit_request_line == 0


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


@pytest.mark.parametrize('threads, parts', [
    (192, (104, 24, 16, 8, 16, 8)), (128, (64, 17, 11, 5, 11, 5)), (32, (16, 4, 2, 1, 2, 1))])
def test_thread_budget_leaves_room_for_the_owner(monkeypatch, threads, parts):
    from app.web import connections
    monkeypatch.delenv('MC_MAX_LONG_LIVED', raising=False)
    monkeypatch.setenv('MC_GUNICORN_THREADS', str(threads))
    got = (connections.default_limit(), connections.anonymous_limit(), connections.waiting_limit(),
           connections.login_limit(), connections.viewer_limit(), connections.pre_auth_limit())
    assert got == parts
    assert threads - sum(got) >= threads // 12
    assert load_conf(monkeypatch).threads == threads


def test_socket_refused_when_busy(make_app, monkeypatch):
    from app.web import connections
    monkeypatch.setattr(connections.limiter, 'limit', 0)
    # Counted where a thread is taken (app/web/gate.py): the transport request
    app = make_app(auth='off')
    with app.test_client() as c:
        resp = c.get('/socket.io/?EIO=4&transport=websocket', headers={'Upgrade': 'websocket'})
        assert resp.status_code == 503 and resp.headers['Retry-After']
