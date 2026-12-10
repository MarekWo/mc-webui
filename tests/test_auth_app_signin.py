"""App sign-on into the web UI (API revision 8).

``POST /api/v1/auth/web-session-code`` (device token) -> one-time code ->
``/auth/app-signin?code=&next=`` sets the normal session cookie and redirects.

Every rule of the contract is checked here: same role as the device (owner,
viewer, demo viewer, and a later role change), single use, short life, bound
to the device, same-site ``next`` only, never in the log, rate limited,
revocation ends the sessions (and their sockets), MC_AUTH on/off and demo
mode, CSRF of the web forms, an owner session is never downgraded, plus the
``embed=app`` / ``theme`` / ``lang`` parameters.
"""

import logging

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.auth import service as auth_service  # noqa: E402
from app.config import config  # noqa: E402

PASSWORD = 'owner password 1'
MINT = '/api/v1/auth/web-session-code'
SIGNIN = '/auth/app-signin'


@pytest.fixture
def auth_app(make_app):
    app = make_app(auth='on')
    app.auth.reset_password(PASSWORD)
    return app


@pytest.fixture
def demo_app(make_app, monkeypatch):
    monkeypatch.setattr(config, 'MC_DEMO', True)
    app = make_app(auth='on')
    app.auth.reset_password(PASSWORD)
    return app


def pair(app, role='owner'):
    return app.auth.pair_with_password(PASSWORD, f'{role} phone', role=role)


def mint(app, token):
    with app.test_client() as c:
        resp = c.post(MINT, headers={'X-MC-Token': token}, json={})
    assert resp.status_code == 201, resp.get_json()
    assert resp.headers['Cache-Control'] == 'no-store'
    return resp.get_json()['code']


def signin(app, code, nxt='/', method='GET', client=None, **extra):
    c = client or app.test_client()
    params = {'code': code, 'next': nxt, **extra}
    if method == 'GET':
        resp = c.get(SIGNIN, query_string=params)
    else:
        resp = c.post(SIGNIN, data=params)
    return c, resp


def session_cookie(app, client):
    cookie = client.get_cookie(app.auth_guard.cookie_name)
    return cookie.value if cookie else None


def whoami(client):
    return client.get('/api/v1/auth/me').get_json()


# ---------------------------------------------------------------- roles

@pytest.mark.parametrize('role', ['owner', 'viewer'])
def test_session_has_the_devices_role(auth_app, role):
    device = pair(auth_app, role)
    c, resp = signin(auth_app, mint(auth_app, device['token']), '/devices')
    assert resp.status_code == 302 and resp.headers['Location'].endswith('/devices')
    assert resp.headers['Cache-Control'] == 'no-store'
    assert resp.headers['Referrer-Policy'] == 'no-referrer'
    me = whoami(c)
    assert me['role'] == role and me['kind'] == 'session'
    assert me['device_id'] is None          # nothing per-device is done in its name
    # owner-only page: owner yes, viewer refused
    assert c.get('/devices').status_code == (200 if role == 'owner' else 403)
    assert c.get('/api/backup/list').status_code == (200 if role == 'owner' else 403)
    assert c.get('/').status_code == 200


def test_form_post_works_too(auth_app):
    device = pair(auth_app, 'viewer')
    c, resp = signin(auth_app, mint(auth_app, device['token']), '/path-analyzer', method='POST')
    assert resp.status_code == 302 and resp.headers['Location'].endswith('/path-analyzer')
    assert whoami(c)['role'] == 'viewer'


def test_role_change_of_the_device_reaches_the_session(auth_app):
    device = pair(auth_app, 'owner')
    c, _ = signin(auth_app, mint(auth_app, device['token']))
    assert whoami(c)['role'] == 'owner'
    auth_app.auth.update_device(device['device_id'], role='viewer')
    assert whoami(c)['role'] == 'viewer'
    assert c.get('/devices').status_code == 403
    assert not auth_app.auth.still_owner(auth_app.auth.resolve_session(session_cookie(auth_app, c)))


def test_demo_device_stays_a_demo_viewer(demo_app):
    with demo_app.test_client() as c:
        joined = c.post('/api/v1/auth/demo-device', json={}).get_json()
    code = mint(demo_app, joined['token'])
    c, resp = signin(demo_app, code, '/repeaters')
    assert resp.status_code == 302
    me = whoami(c)
    assert me['role'] == 'viewer' and me['kind'] == 'session'
    assert c.get('/console').status_code == 403
    assert c.get('/api/v1/auth/devices').status_code == 403


def test_demo_session_ends_with_its_expired_device(demo_app):
    clock = [demo_app.auth.now()]
    demo_app.auth._clock = lambda: clock[0]
    joined = demo_app.auth.join_demo('x', ip='1.2.3.4')
    c, _ = signin(demo_app, mint(demo_app, joined['token']))
    assert whoami(c)['kind'] == 'session'
    clock[0] += auth_service.DEMO_DEVICE_IDLE_SECONDS + 10
    demo_app.auth.invalidate_cache()
    assert whoami(c)['kind'] == 'anonymous'         # back to the plain demo visitor


def test_only_device_tokens_may_mint(auth_app, demo_app):
    # an owner browser session
    sid = auth_app.auth.create_session('127.0.0.1', 'pytest')
    with auth_app.test_client() as c:
        c.set_cookie(auth_app.auth_guard.cookie_name, sid)
        resp = c.post(MINT, json={}, headers={'X-CSRF-Token': auth_app.auth.csrf_token(sid)})
        assert resp.status_code == 403 and resp.get_json()['error']['code'] == 'token_required'
        # without the CSRF header the guard refuses first
        assert c.post(MINT, json={}).status_code == 403
    with auth_app.test_client() as c:
        assert c.post(MINT, json={}).status_code == 401
        assert c.post(MINT, json={}, headers={'X-MC-Token': 'x' * 43}).status_code == 401
    with demo_app.test_client() as c:                # anonymous demo visitor
        resp = c.post(MINT, json={})
        assert resp.status_code == 403 and resp.get_json()['error']['code'] == 'token_required'


# ---------------------------------------------------------------- the code

def test_code_is_single_use(auth_app):
    device = pair(auth_app)
    code = mint(auth_app, device['token'])
    c1, _ = signin(auth_app, code)
    assert whoami(c1)['role'] == 'owner'
    c2, resp = signin(auth_app, code, '/dm')
    assert resp.status_code == 302 and resp.headers['Location'].endswith('/dm')
    assert session_cookie(auth_app, c2) is None
    assert c2.get('/api/v1/auth/me').status_code == 401


def test_code_expires(auth_app):
    clock = [auth_app.auth.now()]
    auth_app.auth._clock = lambda: clock[0]
    device = pair(auth_app)
    code = mint(auth_app, device['token'])
    clock[0] += auth_service.WEB_CODE_SECONDS + 1
    c, _ = signin(auth_app, code)
    assert session_cookie(auth_app, c) is None


def test_code_dies_with_its_device(auth_app):
    device = pair(auth_app)
    code = mint(auth_app, device['token'])
    auth_app.auth.revoke_device(device['device_id'])
    c, _ = signin(auth_app, code)
    assert session_cookie(auth_app, c) is None


def test_code_is_bound_to_its_device(auth_app):
    owner = pair(auth_app, 'owner')
    viewer = pair(auth_app, 'viewer')
    code = mint(auth_app, viewer['token'])
    # whoever redeems it, it is the viewer device's session, never the owner's
    c, _ = signin(auth_app, code)
    assert whoami(c)['role'] == 'viewer'
    row = auth_app.auth.repo.get_session(
        auth_service.tokens.sha256_hex(session_cookie(auth_app, c)))
    assert row['device_id'] == viewer['device_id'] != owner['device_id']


@pytest.mark.parametrize('bad', ['', 'x', 'A' * 129, 'nope-nope-nope'])
def test_garbage_codes_sign_nobody_in(auth_app, bad):
    c, resp = signin(auth_app, bad, '/repeaters')
    assert resp.status_code == 302 and resp.headers['Location'].endswith('/repeaters')
    assert session_cookie(auth_app, c) is None


def test_codes_are_stored_as_hashes_only(auth_app):
    device = pair(auth_app)
    code = mint(auth_app, device['token'])
    assert code not in auth_app.auth._web_codes
    assert all(len(h) == 64 for h in auth_app.auth._web_codes)


def test_mint_is_rate_limited_per_device(auth_app):
    a, b = pair(auth_app), pair(auth_app)
    with auth_app.test_client() as c:
        for _ in range(auth_service.WEB_CODES_PER_DEVICE):
            assert c.post(MINT, json={}, headers={'X-MC-Token': a['token']}).status_code == 201
        resp = c.post(MINT, json={}, headers={'X-MC-Token': a['token']})
        assert resp.status_code == 429 and int(resp.headers['Retry-After']) > 0
        assert resp.get_json()['error']['code'] == 'too_many_attempts'
        # another device is not affected
        assert c.post(MINT, json={}, headers={'X-MC-Token': b['token']}).status_code == 201


def test_outstanding_codes_are_capped(auth_app, monkeypatch):
    monkeypatch.setattr(auth_service, 'MAX_WEB_CODES', 3)
    monkeypatch.setattr(auth_service, 'WEB_CODES_PER_DEVICE', 100)
    device = pair(auth_app)
    p = auth_app.auth.resolve_token(device['token'])
    for _ in range(10):
        auth_app.auth.issue_web_session_code(p)
    assert len(auth_app.auth._web_codes) == 3


# ---------------------------------------------------------------- next

@pytest.mark.parametrize('target', [
    'https://evil.example/', '//evil.example/x', '/\\evil.example', '\\\\evil', '/\t/evil',
    'javascript:alert(1)', 'http:/evil', ' /x', '/x\n/y', ''])
def test_next_must_be_a_same_site_path(auth_app, target):
    device = pair(auth_app)
    _, resp = signin(auth_app, mint(auth_app, device['token']), target)
    assert resp.status_code == 302
    assert resp.headers['Location'] in ('/', 'http://localhost/')


@pytest.mark.parametrize('target', ['/repeaters/manage?pubkey=' + 'ab' * 32 + '&tool=status',
                                    '/?open=settings&tab=observer', '/path-analyzer?days=7'])
def test_next_keeps_path_and_query(auth_app, target):
    device = pair(auth_app)
    _, resp = signin(auth_app, mint(auth_app, device['token']), target)
    assert resp.headers['Location'].endswith(target)


# ---------------------------------------------------------------- the log

def test_code_never_reaches_the_log(auth_app, caplog):
    from app.main import SigninCodeFilter
    device = pair(auth_app)
    code = mint(auth_app, device['token'])
    with caplog.at_level(logging.DEBUG):
        signin(auth_app, code, '/dm')
        signin(auth_app, code, '/dm')            # the refused second use logs too
        # werkzeug's request line, through the filter installed on its logger
        rec = logging.LogRecord('werkzeug', logging.INFO, __file__, 1,
                                '%s - - [x] "%s" %s -', ('1.2.3.4',
                                f'GET /auth/app-signin?next=/dm&code={code} HTTP/1.1', '302'),
                                None)
        assert SigninCodeFilter().filter(rec)
        assert code not in rec.getMessage() and 'code=***' in rec.getMessage()
    assert code not in caplog.text
    assert 'App sign-on' in caplog.text


# ---------------------------------------------------------------- revocation

def test_revoking_the_device_ends_its_sessions_and_sockets(auth_app):
    from tests.test_auth_web import socket_client
    device = pair(auth_app, 'viewer')
    c, _ = signin(auth_app, mint(auth_app, device['token']))
    sid = session_cookie(auth_app, c)
    sc = socket_client(auth_app, c, '/chat', auth={'csrf': auth_app.auth.csrf_token(sid)})
    assert sc.is_connected('/chat')
    assert auth_app.auth.revoke_device(device['device_id'])
    assert auth_app.auth_guard._sockets == {}
    assert c.get('/api/v1/auth/me').status_code == 401
    assert auth_app.auth.repo.get_session(auth_service.tokens.sha256_hex(sid)) is None


def test_revoke_all_ends_app_sessions_but_not_the_password_session(auth_app):
    owner_sid = auth_app.auth.create_session('127.0.0.1', 'pytest')
    device = pair(auth_app)
    c, _ = signin(auth_app, mint(auth_app, device['token']))
    auth_app.auth.revoke_all_devices()
    assert c.get('/api/v1/auth/me').status_code == 401
    assert auth_app.auth.resolve_session(owner_sid) is not None


def test_demo_eviction_ends_the_sessions(demo_app, monkeypatch):
    monkeypatch.setattr(auth_service, 'MAX_DEMO_DEVICES', 1)
    first = demo_app.auth.join_demo('a', ip='1.1.1.1')
    c, _ = signin(demo_app, mint(demo_app, first['token']))
    sid = session_cookie(demo_app, c)
    demo_app.auth.join_demo('b', ip='2.2.2.2')                # evicts the first
    assert demo_app.auth.repo.get_session(auth_service.tokens.sha256_hex(sid)) is None


def test_sweep_drops_a_socket_whose_role_changed(auth_app):
    from tests.test_auth_web import socket_client
    device = pair(auth_app, 'owner')
    c, _ = signin(auth_app, mint(auth_app, device['token']))
    sid = session_cookie(auth_app, c)
    sc = socket_client(auth_app, c, '/console', auth={'csrf': auth_app.auth.csrf_token(sid)})
    assert sc.is_connected('/console')
    auth_app.auth.repo.update_device(device['device_id'], role='viewer')   # behind its back
    assert auth_app.auth_guard.revalidate_sockets() == 1


# ---------------------------------------------------------------- login CSRF

def test_owner_session_is_not_replaced_by_a_viewer_code(auth_app):
    owner_sid = auth_app.auth.create_session('127.0.0.1', 'pytest')
    viewer = pair(auth_app, 'viewer')
    with auth_app.test_client() as c:
        c.set_cookie(auth_app.auth_guard.cookie_name, owner_sid)
        _, resp = signin(auth_app, mint(auth_app, viewer['token']), client=c)
        assert resp.status_code == 302
        assert session_cookie(auth_app, c) == owner_sid
        assert whoami(c)['role'] == 'owner'
    # and the spent code opened nothing that lingers
    assert [s for s in auth_app.auth.repo.list_sessions(auth_app.auth.now())
            if s['device_id'] == viewer['device_id']] == []


def test_a_new_app_session_replaces_the_previous_one(auth_app):
    device = pair(auth_app, 'viewer')
    c, _ = signin(auth_app, mint(auth_app, device['token']))
    first = session_cookie(auth_app, c)
    signin(auth_app, mint(auth_app, device['token']), client=c)
    second = session_cookie(auth_app, c)
    assert first != second
    assert auth_app.auth.resolve_session(first) is None


def test_viewer_session_may_still_log_in_with_the_password(auth_app):
    device = pair(auth_app, 'viewer')
    c, _ = signin(auth_app, mint(auth_app, device['token']))
    assert c.get('/login').status_code == 200          # not bounced as "already in"


# ---------------------------------------------------------------- CSRF of the forms

def test_csrf_still_guards_writes_of_an_app_session(auth_app):
    device = pair(auth_app, 'owner')
    c, _ = signin(auth_app, mint(auth_app, device['token']))
    sid = session_cookie(auth_app, c)
    assert c.post('/api/ui/settings', json={'theme': 'dark'}).status_code == 403
    ok = c.post('/api/ui/settings', json={'theme': 'dark'},
                headers={'X-CSRF-Token': auth_app.auth.csrf_token(sid)})
    assert ok.status_code not in (401, 403)
    page = c.get('/').get_data(as_text=True)
    assert auth_app.auth.csrf_token(sid) in page                # the page carries its value


# ---------------------------------------------------------------- MC_AUTH=off

def test_auth_off_mints_and_redirects(make_app):
    app = make_app(auth='off')
    with app.test_client() as c:
        resp = c.post(MINT, json={})
        assert resp.status_code == 201 and resp.get_json()['code']
        r = c.get(SIGNIN, query_string={'code': 'whatever', 'next': '/logs'})
        assert r.status_code == 302 and r.headers['Location'].endswith('/logs')
        r = c.get(SIGNIN, query_string={'code': 'x', 'next': '//evil.example'})
        assert r.headers['Location'] in ('/', 'http://localhost/')


# ---------------------------------------------------------------- embed=app

def test_embed_parameters_are_remembered(auth_app):
    device = pair(auth_app, 'owner')
    c, resp = signin(auth_app, mint(auth_app, device['token']), '/',
                     embed='app', theme='dark', lang='pl')
    cookies = resp.headers.getlist('Set-Cookie')
    assert any(h.startswith('mc_embed=app') for h in cookies)
    assert any(h.startswith('mc_embed_theme=dark') for h in cookies)
    assert any(h.startswith('mc_lang=pl') for h in cookies)
    page = c.get('/').get_data(as_text=True)
    assert 'data-embed="app"' in page and 'lang="pl"' in page
    assert '"dark"' in page                                     # theme handed to the pre-apply
    # every full-screen page knows it too
    for path in ('/path-analyzer', '/repeaters', '/contacts/manage', '/logs', '/console',
                 '/devices', '/dm'):
        assert 'data-embed="app"' in c.get(path).get_data(as_text=True), path
    # embed=off ends it
    page = c.get('/?embed=off').get_data(as_text=True)
    assert 'data-embed="app"' not in page
    assert 'data-embed="app"' not in c.get('/').get_data(as_text=True)


def test_embed_parameters_in_the_signin_form_post(auth_app):
    device = pair(auth_app, 'viewer')
    c, resp = signin(auth_app, mint(auth_app, device['token']), '/path-analyzer', method='POST',
                     embed='app', theme='light', lang='pl')
    cookies = resp.headers.getlist('Set-Cookie')
    assert any(h.startswith('mc_embed=app') for h in cookies)
    assert any(h.startswith('mc_lang=pl') for h in cookies)
    assert 'data-embed="app"' in c.get('/path-analyzer').get_data(as_text=True)


def test_bad_embed_values_are_ignored(auth_app):
    device = pair(auth_app, 'owner')
    c, resp = signin(auth_app, mint(auth_app, device['token']), '/',
                     embed='app', theme='<script>', lang='xx')
    cookies = resp.headers.getlist('Set-Cookie')
    assert not any(h.startswith('mc_embed_theme=') for h in cookies)
    assert not any(h.startswith('mc_lang=') for h in cookies)
    assert '<script>"' not in c.get('/').get_data(as_text=True)
