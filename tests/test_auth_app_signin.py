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


def signin(app, code, nxt='/', method='POST', client=None, headers=None, **extra):
    """The app's way: a form POST (revision 9 signs nobody in from a GET)."""
    c = client or app.test_client()
    params = {'code': code, 'next': nxt, **extra}
    if method == 'GET':
        resp = c.get(SIGNIN, query_string=params, headers=headers)
    else:
        resp = c.post(SIGNIN, data=params, headers=headers)
    resp.close()            # frees its place in the gate's pool (app/web/gate.py)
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


def test_get_signs_nobody_in(auth_app):
    """Revision 9 (review F3): a code in a URL lands in proxy logs and history."""
    device = pair(auth_app, 'owner')
    code = mint(auth_app, device['token'])
    c, resp = signin(auth_app, code, '/repeaters', method='GET')
    assert resp.status_code == 302 and resp.headers['Location'].endswith('/repeaters')
    assert resp.headers['Cache-Control'] == 'no-store'
    assert session_cookie(auth_app, c) is None
    # nor a POST that carries the code in its query string
    with auth_app.test_client() as c2:
        r = c2.post(SIGNIN, query_string={'code': code}, data={'next': '/'})
        r.close()
        assert session_cookie(auth_app, c2) is None
    # the code was not even looked at: the app's own POST still redeems it
    c3, _ = signin(auth_app, code)
    assert whoami(c3)['role'] == 'owner'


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


def test_outstanding_codes_are_capped_per_device(auth_app):
    now = auth_app.auth.now()
    auth_app.auth._clock = lambda: now          # same-second mints: expiries tie, mint order decides
    a, b = pair(auth_app), pair(auth_app)
    b_code = mint(auth_app, b['token'])
    a_codes = [mint(auth_app, a['token']) for _ in range(auth_service.WEB_CODES_OUTSTANDING_PER_DEVICE + 3)]
    held = [d for d, _ in auth_app.auth._web_codes.values()]
    assert held.count(a['device_id']) == auth_service.WEB_CODES_OUTSTANDING_PER_DEVICE
    assert held.count(b['device_id']) == 1
    # A's flood voided only A's oldest codes; B's pending code still works (review F4)
    c, _ = signin(auth_app, b_code)
    assert whoami(c)['role'] == 'owner'
    c, _ = signin(auth_app, a_codes[0])
    assert session_cookie(auth_app, c) is None
    c, _ = signin(auth_app, a_codes[-1])
    assert whoami(c)['role'] == 'owner'


def test_the_global_bound_refuses_new_codes_instead_of_dropping_others(auth_app, monkeypatch):
    monkeypatch.setattr(auth_service, 'MAX_WEB_CODES', 4)
    a, b, c_dev = pair(auth_app), pair(auth_app), pair(auth_app)
    for _ in range(3):
        mint(auth_app, a['token'])
    b_code = mint(auth_app, b['token'])
    with auth_app.test_client() as c:
        resp = c.post(MINT, json={}, headers={'X-MC-Token': c_dev['token']})
    assert resp.status_code == 429 and int(resp.headers['Retry-After']) > 0
    assert resp.get_json()['error']['code'] == 'too_many_attempts'
    assert len(auth_app.auth._web_codes) == 4
    cl, _ = signin(auth_app, b_code)
    assert whoami(cl)['role'] == 'owner'


def test_demo_devices_alone_cannot_fill_the_global_bound():
    assert (auth_service.MAX_DEMO_DEVICES * auth_service.WEB_CODES_OUTSTANDING_PER_DEVICE
            < auth_service.MAX_WEB_CODES)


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


# A cross-site form POST does not carry the browser's SameSite=Lax session
# cookie, so the owner's session cannot be seen in that request. Flask's test
# client always sends its cookies, so these use a client WITHOUT the owner
# cookie (as the browser would send it) and look at the response's Set-Cookie:
# a new session cookie would replace the owner's in the real browser.

def _set_cookie_names(resp):
    return [h.split('=', 1)[0] for h in resp.headers.getlist('Set-Cookie')]


@pytest.mark.parametrize('headers', [
    {'Sec-Fetch-Site': 'cross-site', 'Origin': 'https://evil.example'},
    {'Sec-Fetch-Site': 'cross-site'},
    {'Sec-Fetch-Site': 'same-site', 'Origin': 'http://other.localhost'},
    {'Sec-Fetch-Site': 'cross-site', 'Origin': 'null'},          # sandboxed frame, modern browser
    {'Origin': 'https://evil.example'},                          # no Sec-Fetch-Site (plain HTTP)
    {'Origin': 'http://localhost:8080'},                         # another port is another origin
    {'Origin': 'not a url'},
])
def test_cross_site_signin_is_refused_without_the_owner_cookie(auth_app, headers):
    """Review F1/F2: the attacker's viewer code must not replace (or create)
    a session in a browser that did not ask for it."""
    owner_sid = auth_app.auth.create_session('127.0.0.1', 'pytest')     # the victim's, in the DB
    viewer = pair(auth_app, 'viewer')
    code = mint(auth_app, viewer['token'])
    with auth_app.test_client() as c:          # no cookie: what a cross-site POST carries
        _, resp = signin(auth_app, code, '/devices', client=c, headers=headers)
        assert resp.status_code == 302 and resp.headers['Location'].endswith('/devices')
        assert auth_app.auth_guard.cookie_name not in _set_cookie_names(resp)
        assert session_cookie(auth_app, c) is None
    assert auth_app.auth.resolve_session(owner_sid).is_owner
    assert [s for s in auth_app.auth.repo.list_sessions(auth_app.auth.now())
            if s['device_id'] == viewer['device_id']] == []


def test_refused_cross_site_signin_is_logged_without_the_code(auth_app, caplog):
    viewer = pair(auth_app, 'viewer')
    code = mint(auth_app, viewer['token'])
    with caplog.at_level(logging.INFO, logger='app.routes.auth_pages'):
        signin(auth_app, code, headers={'Sec-Fetch-Site': 'cross-site',
                                        'Origin': 'https://evil.example'})
    text = '\n'.join(r.getMessage() for r in caplog.records)
    assert 'App sign-on refused (sec-fetch-site=cross-site)' in text
    assert 'evil.example' in text and code not in text


@pytest.mark.parametrize('headers', [
    {'Sec-Fetch-Site': 'none', 'Origin': 'null'},       # Chromium WebView postUrl (app-initiated)
    {'Sec-Fetch-Site': 'none'},
    {'Origin': 'null'},                                 # the same over plain HTTP
    {},                                                 # neither (older engines, plain HTTP)
    {'Sec-Fetch-Site': 'same-origin', 'Origin': 'http://localhost'},
    {'Origin': 'http://localhost'},
    {'Origin': 'https://localhost:443'},                # scheme not compared (TLS proxy)
])
def test_the_apps_own_signin_still_works(auth_app, headers):
    viewer = pair(auth_app, 'viewer')
    c, resp = signin(auth_app, mint(auth_app, viewer['token']), '/', headers=headers)
    assert auth_app.auth_guard.cookie_name in _set_cookie_names(resp)
    assert whoami(c)['role'] == 'viewer'


def test_public_url_counts_as_our_origin(auth_app, monkeypatch):
    monkeypatch.setattr(config, 'MC_PUBLIC_URL', 'https://mc.example.org')
    viewer = pair(auth_app, 'viewer')
    c, _ = signin(auth_app, mint(auth_app, viewer['token']),
                  headers={'Origin': 'https://mc.example.org'})
    assert whoami(c)['role'] == 'viewer'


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


# ---------------------------------------------------------------- bounded state

def test_app_sessions_per_device_are_capped(auth_app):
    device = pair(auth_app, 'viewer')
    clients = []
    for _ in range(auth_service.APP_SESSIONS_PER_DEVICE + 2):
        c, _ = signin(auth_app, mint(auth_app, device['token']))      # a new browser each
        clients.append(c)
    rows = [s for s in auth_app.auth.repo.list_sessions(auth_app.auth.now())
            if s['device_id'] == device['device_id']]
    assert len(rows) == auth_service.APP_SESSIONS_PER_DEVICE
    assert clients[0].get('/api/v1/auth/me').status_code == 401       # the oldest ended
    assert whoami(clients[-1])['role'] == 'viewer'
    # owner password sessions are not capped
    for _ in range(5):
        auth_app.auth.create_session('127.0.0.1', 'pytest')
    assert len([s for s in auth_app.auth.repo.list_sessions(auth_app.auth.now())
                if s['device_id'] is None]) == 5


def test_expired_sessions_are_purged_by_the_sweeper(auth_app):
    clock = [auth_app.auth.now()]
    auth_app.auth._clock = lambda: clock[0]
    device = pair(auth_app, 'viewer')
    signin(auth_app, mint(auth_app, device['token']))
    clock[0] += auth_service.APP_SESSION_SECONDS + 10
    assert auth_app.auth.purge_expired_now_and_then() == 0          # not yet ten minutes
    auth_app.auth._expired_purged_at -= 601
    assert auth_app.auth.purge_expired_now_and_then() >= 1
    assert [s for s in auth_app.auth.repo._all("SELECT * FROM web_sessions")
            if s['device_id'] == device['device_id']] == []
    assert auth_app.auth.purge_expired_now_and_then in auth_app.auth_guard.sweep_hooks


def test_failed_signins_stop_logging_past_the_limit(auth_app, caplog):
    svc = auth_app.auth
    allowed = [svc.signin_failure_should_log('9.9.9.9')
               for _ in range(auth_service.SIGNIN_FAILURES_PER_ADDRESS + 15)]
    assert allowed.count(True) == auth_service.SIGNIN_FAILURES_PER_ADDRESS
    assert svc.signin_failure_should_log('8.8.8.8')                 # per address
    # through the page: failures are logged until the limit (the gate in front
    # may refuse some anonymous requests first), and a valid code still works
    device = pair(auth_app, 'viewer')
    with caplog.at_level(logging.INFO, logger='app.routes.auth_pages'):
        for _ in range(auth_service.SIGNIN_FAILURES_PER_ADDRESS + 15):
            signin(auth_app, 'nope')
    refused = [r for r in caplog.records if 'App sign-on refused' in r.getMessage()]
    assert 0 < len(refused) <= auth_service.SIGNIN_FAILURES_PER_ADDRESS
    c, resp = signin(auth_app, mint(auth_app, device['token']))
    assert resp.status_code == 302 and whoami(c)['role'] == 'viewer'


def test_embed_cookies_last_for_the_browser_session_only(auth_app):
    device = pair(auth_app, 'owner')
    _, resp = signin(auth_app, mint(auth_app, device['token']), '/', embed='app',
                     theme='dark', lang='pl')
    cookies = {h.split('=', 1)[0]: h for h in resp.headers.getlist('Set-Cookie')}
    assert 'Max-Age' not in cookies['mc_embed'] and 'Expires' not in cookies['mc_embed']
    assert 'Max-Age' not in cookies['mc_embed_theme']
    assert 'Max-Age' in cookies['mc_lang']


def _max_age(resp, name):
    for h in resp.headers.getlist('Set-Cookie'):
        if h.startswith(name + '='):
            for part in h.split(';'):
                k, _, v = part.strip().partition('=')
                if k.lower() == 'max-age':
                    return int(v)
    return None


def test_app_session_cookie_lives_as_long_as_the_session(auth_app):
    """Review F5: 12 h, not the password session's 30 days, also on refresh."""
    name = auth_app.auth_guard.cookie_name
    device = pair(auth_app, 'viewer')
    c, resp = signin(auth_app, mint(auth_app, device['token']))
    assert _max_age(resp, name) == auth_service.APP_SESSION_SECONDS
    page = c.get('/')                                   # the sliding refresh
    assert _max_age(page, name) == auth_service.APP_SESSION_SECONDS
    # a password session keeps its 30 days
    with auth_app.test_client() as o:
        o.set_cookie(name, auth_app.auth.create_session('127.0.0.1', 'pytest'))
        assert _max_age(o.get('/'), name) == auth_service.SESSION_SECONDS


def test_embed_cookies_are_secure_behind_a_tls_proxy(auth_app):
    """Review F5: request_is_https(), like the session cookie."""
    device = pair(auth_app, 'owner')
    _, resp = signin(auth_app, mint(auth_app, device['token']), '/', embed='app', theme='dark',
                     lang='pl', headers={'X-Forwarded-Proto': 'https'})
    cookies = {h.split('=', 1)[0]: h for h in resp.headers.getlist('Set-Cookie')}
    for name in ('mc_embed', 'mc_embed_theme', 'mc_lang', auth_app.auth_guard.cookie_name):
        assert 'Secure' in cookies[name], name


# ---------------------------------------------------------------- migration m0005

def test_m0005_keeps_devices_and_sessions(tmp_path):
    import sqlite3
    from app.storage.migrations.runner import migrate
    from app.storage.server_db import SERVER_MIGRATIONS
    path = tmp_path / 'mc-server.db'
    migrate(path, SERVER_MIGRATIONS[:4])
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO devices (name, role, token_hash, paired_via, created_at) "
                 "VALUES ('phone', 'owner', ?, 'code', 1)", ('a' * 64,))
    conn.execute("INSERT INTO web_sessions (id_hash, created_at, last_seen_at, expires_at) "
                 "VALUES (?, 1, 1, 99999999999)", ('b' * 64,))
    conn.commit()
    before = (conn.execute("SELECT * FROM devices").fetchall(),
              conn.execute("SELECT * FROM web_sessions").fetchall())
    conn.close()
    assert migrate(path, SERVER_MIGRATIONS).applied == [5]
    conn = sqlite3.connect(path)
    conn.execute('PRAGMA foreign_keys=ON')
    assert conn.execute("SELECT * FROM devices").fetchall() == before[0]
    assert [r[:-1] for r in conn.execute("SELECT * FROM web_sessions").fetchall()] == before[1]
    assert conn.execute("SELECT device_id FROM web_sessions").fetchone()[0] is None
    # the device link cascades
    conn.execute("INSERT INTO web_sessions (id_hash, created_at, last_seen_at, expires_at, "
                 "device_id) VALUES (?, 1, 1, 2, 1)", ('c' * 64,))
    conn.execute("DELETE FROM devices WHERE id = 1")
    assert conn.execute("SELECT COUNT(*) FROM web_sessions").fetchone()[0] == 1
    conn.close()
