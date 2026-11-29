"""R16: the guard side of /api/v1/ws: first-message authentication and
WebSocket clients in the revocation registry (app/auth/guard.py)."""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

PASSWORD = 'owner password 1'


@pytest.fixture
def app(make_app):
    app = make_app(auth='on')
    app.auth.reset_password(PASSWORD)
    return app


def auth(app, cookies=None, token=None, csrf=None, origin=None):
    headers = {'Origin': origin} if origin else {}
    with app.test_request_context('/api/v1/ws', headers=headers):
        return app.auth_guard.authenticate_ws(cookies or {}, token, csrf)


def test_token(app):
    paired = app.auth.pair_with_password(PASSWORD, 'phone', role='viewer')
    p, sid, reason = auth(app, token=paired['token'])
    assert reason == '' and p.kind == 'token' and p.role == 'viewer' and sid is None


def test_bad_token_never_falls_back_to_the_cookie(app):
    session = app.auth.create_session('127.0.0.1', 'pytest')
    cookies = {app.auth_guard.cookie_name: session}
    csrf = app.auth.csrf_token(session)
    assert auth(app, cookies, token='junk', csrf=csrf)[2] == 'invalid_token'
    assert auth(app, cookies, token=['x'], csrf=csrf)[2] == 'invalid_token'
    p, sid, reason = auth(app, cookies, csrf=csrf)
    assert reason == '' and p.kind == 'session' and sid == session


def test_session_needs_its_csrf_value(app):
    session = app.auth.create_session('127.0.0.1', 'pytest')
    cookies = {app.auth_guard.cookie_name: session}
    assert auth(app, cookies)[2] == 'csrf_failed'
    assert auth(app, cookies, csrf='wrong')[2] == 'csrf_failed'
    assert auth(app, cookies, csrf=123)[2] == 'csrf_failed'


def test_nothing_and_foreign_origin(app):
    assert auth(app)[2] == 'auth_required'
    paired = app.auth.pair_with_password(PASSWORD, 'phone')
    assert auth(app, token=paired['token'], origin='https://evil.example')[2] == 'bad_origin'
    assert auth(app, token=paired['token'], origin='http://localhost')[2] == ''


def test_auth_off_is_the_owner(make_app):
    app = make_app(auth='off')
    p, _, reason = auth(app)
    assert reason == '' and p.kind == 'auth_off'


def test_revocation_and_sweep_close_ws_clients(app):
    closed = []
    paired = app.auth.pair_with_password(PASSWORD, 'phone', role='viewer')
    p, _, _ = auth(app, token=paired['token'])
    guard = app.auth_guard
    guard.register_ws('ws:1', p, None, lambda: closed.append('token'))
    session = app.auth.create_session('127.0.0.1', 'pytest')
    sp, sid, _ = auth(app, {guard.cookie_name: session}, csrf=app.auth.csrf_token(session))
    guard.register_ws('ws:2', sp, sid, lambda: closed.append('session'))
    app.auth.update_device(paired['device_id'], role='owner')      # a role change reconnects
    assert closed == ['token'] and set(guard._sockets) == {'ws:2'}
    app.auth.repo.delete_sessions()                                 # as another process would
    assert guard.revalidate_sockets() == 1
    assert closed == ['token', 'session'] and guard._sockets == {}
    guard.register_ws('ws:3', sp, sid, lambda: closed.append('again'))
    guard.unregister_ws('ws:3')
    assert guard._sockets == {}


def test_close_errors_do_not_stop_the_others(app):
    closed = []
    guard = app.auth_guard
    for i in range(2):
        paired = app.auth.pair_with_password(PASSWORD, f'p{i}')
        p, _, _ = auth(app, token=paired['token'])

        def close(i=i):
            closed.append(i)
            raise RuntimeError('socket gone')
        guard.register_ws(f'ws:{i}', p, None, close)
    app.auth.revoke_all_devices()
    assert sorted(closed) == [0, 1]
