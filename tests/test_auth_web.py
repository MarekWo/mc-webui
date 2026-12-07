"""The auth layer in the real app (R13): the global guard, the login and setup
pages, CSRF, roles, demo mode as the viewer role, Socket.IO connects, and a
walk over every viewer-readable route looking for leaked secrets."""

import re

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.auth import instance, roles  # noqa: E402
from app.config import config  # noqa: E402

PASSWORD = 'owner password 1'


@pytest.fixture
def auth_app(make_app):
    return make_app(auth='on')


@pytest.fixture
def anon(auth_app):
    with auth_app.test_client() as c:
        yield c


def set_password(app):
    if not app.auth.has_password():
        app.auth.reset_password(PASSWORD)


def owner_client(app):
    set_password(app)
    c = app.test_client()
    sid = app.auth.create_session('127.0.0.1', 'pytest')
    c.set_cookie(app.auth_guard.cookie_name, sid)
    c.environ_base['HTTP_X_CSRF_TOKEN'] = app.auth.csrf_token(sid)
    return c


def token_client(app, role='owner'):
    set_password(app)
    paired = app.auth.pair_with_password(PASSWORD, 'test device', role=role)
    c = app.test_client()
    c.environ_base['HTTP_X_MC_TOKEN'] = paired['token']
    return c, paired


def form_csrf(html: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', html).group(1)


# ---------------------------------------------------------------- open routes

@pytest.mark.parametrize('path', ['/health', '/api/version', '/static/css/style.css'])
def test_public_routes_stay_open(anon, path):
    resp = anon.get(path)
    assert resp.status_code in (200, 503)            # /health may be 503 without a radio
    assert 'WWW-Authenticate' not in resp.headers


def test_i18n_catalog_stays_open(anon, auth_app):
    from app.i18n import catalog_url
    assert anon.get(catalog_url('en')).status_code == 200


# ---------------------------------------------------------------- first run

def test_without_a_password_everything_points_to_setup(anon):
    resp = anon.get('/')
    assert resp.status_code == 302 and resp.headers['Location'].endswith('/setup')
    resp = anon.get('/api/status')
    assert resp.status_code == 401
    assert resp.get_json() == {'success': False, 'error': 'setup_required'}
    assert 'WWW-Authenticate' not in resp.headers
    assert anon.get('/login').headers['Location'].endswith('/setup')


def test_setup_page_sets_the_password_with_the_code(anon, auth_app):
    code = instance.read_setup_code(auth_app.auth.setup_code_path)
    page = anon.get('/setup')
    assert page.status_code == 200
    csrf = form_csrf(page.get_data(as_text=True))
    bad = anon.post('/setup', data={'csrf': csrf, 'code': 'WRONG-CODE', 'password': PASSWORD,
                                    'password2': PASSWORD})
    assert bad.status_code == 400 and not auth_app.auth.has_password()
    mismatch = anon.post('/setup', data={'csrf': csrf, 'code': code, 'password': PASSWORD,
                                         'password2': PASSWORD + 'x'})
    assert mismatch.status_code == 400
    no_csrf = anon.post('/setup', data={'csrf': 'forged', 'code': code, 'password': PASSWORD,
                                        'password2': PASSWORD})
    assert no_csrf.status_code == 400 and not auth_app.auth.has_password()
    ok = anon.post('/setup', data={'csrf': csrf, 'code': code, 'password': PASSWORD,
                                   'password2': PASSWORD})
    assert ok.status_code == 302 and auth_app.auth.has_password()
    assert auth_app.auth_guard.cookie_name in ok.headers.get('Set-Cookie', '')
    assert anon.get('/api/status').status_code == 200          # signed in by setup
    assert anon.get('/setup').status_code == 302               # gone once set


# ---------------------------------------------------------------- login

def test_unauthenticated_api_and_pages(anon, auth_app):
    set_password(auth_app)
    resp = anon.get('/api/messages')
    assert resp.status_code == 401 and resp.get_json()['error'] == 'auth_required'
    assert 'WWW-Authenticate' not in resp.headers
    page = anon.get('/dm?x=1')
    assert page.status_code == 302
    assert page.headers['Location'].endswith('/login?next=/dm%3Fx%3D1')
    assert anon.get('/no/such/page').status_code == 302        # no anonymous probing


def test_login_flow(anon, auth_app):
    set_password(auth_app)
    page = anon.get('/login?next=/dm')
    assert page.status_code == 200 and page.headers['Cache-Control'] == 'no-store'
    csrf = form_csrf(page.get_data(as_text=True))
    wrong = anon.post('/login', data={'csrf': csrf, 'password': 'nope', 'next': '/dm'})
    assert wrong.status_code == 401
    ok = anon.post('/login', data={'csrf': csrf, 'password': PASSWORD, 'next': '/dm'})
    assert ok.status_code == 302 and ok.headers['Location'].endswith('/dm')
    cookie = ok.headers['Set-Cookie']
    assert 'HttpOnly' in cookie and 'SameSite=Lax' in cookie and 'Max-Age=2592000' in cookie
    assert anon.get('/api/status').status_code == 200
    assert anon.get('/login').status_code == 302                # already signed in


@pytest.mark.parametrize('target', ['//evil.example', '/\\evil.example', 'https://evil.example',
                                    '/ok\r\nSet-Cookie: x', '/\t/evil.example', '/ /evil.example'])
def test_login_never_redirects_off_site(anon, auth_app, target):
    set_password(auth_app)
    csrf = form_csrf(anon.get('/login').get_data(as_text=True))
    ok = anon.post('/login', data={'csrf': csrf, 'password': PASSWORD, 'next': target})
    assert ok.status_code == 302
    assert ok.headers['Location'] in ('/', 'http://localhost/')


def test_login_form_needs_its_csrf_value(anon, auth_app):
    set_password(auth_app)
    anon.get('/login')
    resp = anon.post('/login', data={'csrf': 'forged', 'password': PASSWORD})
    assert resp.status_code == 400
    assert auth_app.auth.repo.list_sessions(auth_app.auth.now()) == []


def test_logout_ends_the_session(auth_app):
    c = owner_client(auth_app)
    assert c.get('/api/status').status_code == 200
    resp = c.post('/logout')
    assert resp.status_code == 302
    c.delete_cookie(auth_app.auth_guard.cookie_name)
    assert auth_app.auth.repo.list_sessions(auth_app.auth.now()) == []


# ---------------------------------------------------------------- CSRF and tokens

def test_cookie_writes_need_the_csrf_header(auth_app):
    c = owner_client(auth_app)
    good = c.environ_base.pop('HTTP_X_CSRF_TOKEN')
    resp = c.post('/api/ui/settings', json={'theme': 'dark'})
    assert resp.status_code == 403 and resp.get_json()['error'] == 'csrf_failed'
    resp = c.post('/api/ui/settings', json={'theme': 'dark'}, headers={'X-CSRF-Token': 'x' * 64})
    assert resp.status_code == 403
    resp = c.post('/api/ui/settings', json={'theme': 'dark'}, headers={'X-CSRF-Token': good})
    assert resp.status_code != 403


def test_page_carries_the_csrf_value(auth_app):
    c = owner_client(auth_app)
    html = c.get('/').get_data(as_text=True)
    assert c.environ_base['HTTP_X_CSRF_TOKEN'] in html
    assert "role: 'owner'" in html


def test_token_requests_need_no_csrf(auth_app):
    c, _ = token_client(auth_app)
    assert c.post('/api/ui/settings', json={'theme': 'dark'}).status_code != 403


def test_a_bad_token_is_refused_even_with_a_good_cookie(auth_app):
    c = owner_client(auth_app)
    resp = c.get('/api/status', headers={'X-MC-Token': 'not-a-token'})
    assert resp.status_code == 401 and resp.get_json()['error'] == 'invalid_token'


def test_revoked_token_stops_working(auth_app):
    c, paired = token_client(auth_app)
    assert c.get('/api/status').status_code == 200
    auth_app.auth.revoke_device(paired['device_id'])
    assert c.get('/api/status').status_code == 401


# ---------------------------------------------------------------- roles

def test_viewer_token(auth_app):
    c, _ = token_client(auth_app, role='viewer')
    assert c.get('/api/messages').status_code == 200
    assert c.get('/').status_code == 200
    resp = c.get('/api/backup/list')
    assert resp.status_code == 403 and resp.get_json()['required_role'] == 'owner'
    assert c.get('/console').status_code == 403
    assert c.post('/api/device/reboot').status_code == 403
    assert c.post('/api/messages', json={'text': 'hi', 'channel_idx': 0}).status_code == 403
    auth_app.auth.set_viewer_can_send(True)
    assert c.post('/api/messages', json={'text': 'hi', 'channel_idx': 0}).status_code != 403
    assert c.post('/api/device/reboot').status_code == 403


@pytest.mark.parametrize('path', ['/api/messages/updates', '/api/dm/updates'])
def test_update_polls_by_post_are_reads(auth_app, path):
    """Markers in a body: a viewer who may not send polls too; CSRF as for any POST."""
    body = {'last_seen': {}}
    assert auth_app.auth.viewer_can_send() is False
    assert token_client(auth_app, 'viewer')[0].post(path, json=body).status_code == 200
    assert owner_client(auth_app).post(path, json=body).status_code == 200
    assert auth_app.test_client().post(path, json=body).status_code == 401


def test_every_get_rule_is_classified(auth_app):
    """Default deny needs a decision per GET route: add a new one to
    VIEWER_READ, OWNER_READ or PUBLIC in app/auth/roles.py."""
    known = roles.PUBLIC | roles.VIEWER_READ | roles.OWNER_READ
    missing = sorted(
        f'GET {r.rule}' for r in auth_app.url_map.iter_rules()
        if 'GET' in r.methods and f'GET {r.rule}' not in known)
    assert missing == []


def test_auth_off_lets_everything_through(make_app):
    app = make_app(auth='off')
    with app.test_client() as c:
        assert c.get('/api/status').status_code == 200
        assert c.post('/api/ui/settings', json={'theme': 'dark'}).status_code not in (401, 403)
        assert c.get('/api/backup/list').status_code == 200


def test_production_default_follows_mc_auth(monkeypatch):
    from app.config import Config
    assert Config({}).MC_AUTH == 'on'                  # 3.0: on unless switched off
    assert Config({'MC_AUTH': 'off'}).MC_AUTH == 'off'
    assert Config({'MC_DEMO': '1'}).MC_DEMO is True
    assert Config({'MC_DEMO': 'yes'}).MC_DEMO is True
    assert Config({'MC_AUTH': 'on'}).MC_AUTH == 'on'
    assert Config({'MC_AUTH': 'banana'}).MC_AUTH == 'on'


# ---------------------------------------------------------------- demo mode

@pytest.fixture
def demo_app(make_app, monkeypatch):
    monkeypatch.setattr(config, 'MC_DEMO', True)
    return make_app(auth='on')


def test_demo_visitor_is_a_viewer_who_may_send(demo_app):
    with demo_app.test_client() as c:
        assert c.get('/').status_code == 200
        assert c.get('/api/messages').status_code == 200
        status = c.get('/api/status').get_json()
        assert status['demo_mode'] is True and status['demo_unlocked'] is False
        assert c.post('/api/messages', json={'text': 'hi', 'channel_idx': 0}).status_code != 403
        assert c.post('/api/device/reboot').status_code == 403
        assert c.get('/api/logs').status_code == 403
        assert c.get('/console').status_code == 403
        assert "role: 'viewer'" in c.get('/').get_data(as_text=True)


def test_viewer_pages_embed_no_owner_page(demo_app):
    # 2026-12-07: index.html loaded /console into a hidden iframe on every load;
    # for a viewer that 403 page frame-busted and threw the window to /console.
    adapter = demo_app.url_map.bind('localhost')
    with demo_app.test_client() as c:
        for entry in sorted(roles.VIEWER_PAGES):
            path = entry.split(' ', 1)[1]
            html = c.get(path).get_data(as_text=True)
            for src in re.findall(r'<iframe\b[^>]*\bsrc="([^"]+)"', html):
                rule, _ = adapter.match(src.split('?')[0], return_rule=True)
                assert 'GET ' + rule.rule not in roles.OWNER_PAGES, (path, src)


def test_forbidden_page_stays_in_its_frame(demo_app):
    # Only the login and setup pages take the whole window when framed; the
    # 403 card must not navigate the top window to the owner page.
    with demo_app.test_client() as c:
        forbidden = c.get('/console')
        assert forbidden.status_code == 403
        assert 'window.top.location' not in forbidden.get_data(as_text=True)


def test_login_and_setup_still_leave_a_frame(anon, auth_app):
    assert 'window.top.location' in anon.get('/setup').get_data(as_text=True)
    set_password(auth_app)
    assert 'window.top.location' in anon.get('/login').get_data(as_text=True)


def test_demo_visitor_polls_for_updates(demo_app):
    with demo_app.test_client() as c:
        for path in ('/api/messages/updates', '/api/dm/updates'):
            assert c.post(path, json={'last_seen': {}}).status_code == 200


def test_demo_owner_signs_in(demo_app):
    c = owner_client(demo_app)
    assert c.post('/api/device/reboot').status_code != 403
    assert c.get('/api/status').get_json()['demo_unlocked'] is True


def test_demo_keeps_auth_on_even_with_mc_auth_off(make_app, monkeypatch, caplog):
    monkeypatch.setattr(config, 'MC_DEMO', True)
    app = make_app(auth='off')
    assert app.auth_guard.enabled
    with app.test_client() as c:
        assert c.post('/api/device/reboot').status_code == 403


def test_retired_demo_settings_warn(make_app, monkeypatch, caplog):
    monkeypatch.setattr(config, 'MC_DEMO_UNLOCK_CODE', 'secret-code')
    make_app()
    assert 'MC_DEMO_UNLOCK_CODE is retired' in caplog.text


def test_demo_unlock_endpoints_are_gone(demo_app):
    with demo_app.test_client() as c:
        assert c.post('/api/demo/unlock', json={'code': 'x'}).status_code in (403, 404)


# ---------------------------------------------------------------- sockets

def socket_client(app, http_client, namespace, auth=None):
    from app.main import socketio
    return socketio.test_client(app, namespace=namespace, flask_test_client=http_client,
                                auth=auth)


def test_socket_without_credentials_is_refused(auth_app):
    set_password(auth_app)
    with auth_app.test_client() as c:
        sc = socket_client(auth_app, c, '/chat')
        assert not sc.is_connected('/chat')


def test_socket_with_session_needs_the_csrf_value(auth_app):
    c = owner_client(auth_app)
    csrf = c.environ_base['HTTP_X_CSRF_TOKEN']
    assert not socket_client(auth_app, c, '/chat', auth={}).is_connected('/chat')
    sc = socket_client(auth_app, c, '/console', auth={'csrf': csrf})
    assert sc.is_connected('/console')
    sc.disconnect(namespace='/console')


def test_viewer_socket_gets_chat_not_console_or_logs(auth_app):
    _, paired = token_client(auth_app, role='viewer')
    with auth_app.test_client() as c:
        sc = socket_client(auth_app, c, '/chat', auth={'token': paired['token']})
        assert sc.is_connected('/chat')
        sc.disconnect(namespace='/chat')
        assert not socket_client(auth_app, c, '/console',
                                 auth={'token': paired['token']}).is_connected('/console')
        assert not socket_client(auth_app, c, '/logs',
                                 auth={'token': paired['token']}).is_connected('/logs')


def test_revoking_a_device_drops_its_socket(auth_app):
    _, paired = token_client(auth_app)
    with auth_app.test_client() as c:
        sc = socket_client(auth_app, c, '/chat', auth={'token': paired['token']})
        assert sc.is_connected('/chat')
        sids = list(auth_app.auth_guard._sockets)
        assert len(sids) == 1
        auth_app.auth.revoke_device(paired['device_id'])
        assert auth_app.auth_guard._sockets == {}


def test_sweep_drops_sockets_whose_session_vanished(auth_app):
    c = owner_client(auth_app)
    csrf = c.environ_base['HTTP_X_CSRF_TOKEN']
    sc = socket_client(auth_app, c, '/chat', auth={'csrf': csrf})
    assert sc.is_connected('/chat')
    auth_app.auth.repo.delete_sessions()           # as the CLI in another process would
    assert auth_app.auth_guard.revalidate_sockets() == 1
    assert auth_app.auth_guard._sockets == {}


def test_auth_off_sockets_connect_without_anything(make_app):
    app = make_app(auth='off')
    with app.test_client() as c:
        sc = socket_client(app, c, '/console')
        assert sc.is_connected('/console')
        sc.disconnect(namespace='/console')


# ---------------------------------------------------------------- secrets a viewer must not see

REPEATER_KEY = 'ab' * 32
SECRETS = {
    'repeater password': 'RepeaterSecret-71',
    'mqtt password': 'BrokerSecret-72',
    'diagnostics token': 'DiagToken-73',
}


def _fill(rule: str, ids=None) -> str:
    ids = ids or {}
    path = rule.split(' ', 1)[1]
    if rule in V1_QUERIES:
        return path + V1_QUERIES[rule].format(**ids)
    if rule in V1_ROOM_RULES:
        return path.replace('<public_key>', ROOM_KEY)
    path = re.sub(r'<int:[a-z_]+>', '1', path)
    path = re.sub(r'<(pubkey|public_key)>', REPEATER_KEY, path)
    for name in ('conversation_id', 'message_id', 'channel_id'):
        path = path.replace(f'<{name}>', ids.get(name, '1'))
    return path


CHANNEL_KEY = '0f1e2d3c4b5a69788796a5b4c3d2e1f0'
# Stored with the v1 seed rows: no /api/v1 answer may carry them (R16)
V1_SECRETS = {
    'raw json': 'RawJsonSentinel-74',
    'raw packet': 'RawPacketSentinel-75',
    'dm raw json': 'DmRawJsonSentinel-76',
    'seeded channel key': CHANNEL_KEY,
    'room password': 'RoomSecret-77',
}
# A room shared with viewers (R18): its saved password must never show
ROOM_KEY = 'e4' * 32
V1_ROOM_RULES = {'GET /api/v1/rooms/<public_key>'}
V1_QUERIES = {'GET /api/v1/messages': '?ids={message_id},{dm_id}',
              'GET /api/v1/search': '?q=hel'}


def _seed_v1(db) -> dict:
    """Rows for the /api/v1 read model, each carrying a sentinel."""
    from app.domain.ids import channel_id
    db.upsert_channel(5, '#secret5', CHANNEL_KEY)
    cid = channel_id(CHANNEL_KEY, '#secret5')
    cm = db.insert_channel_message(5, 'Kosu', 'hello', 1000,
                                   raw_json='{"s": "RawJsonSentinel-74"}', pkt_payload='aa11')
    db.update_message_raw_packet(cm, 'RawPacketSentinel-75')
    db.upsert_contact(REPEATER_KEY, 'Rep', type=2)
    dm = db.insert_direct_message(REPEATER_KEY, 'in', 'psst', 1001,
                                  raw_json='{"s": "DmRawJsonSentinel-76"}')
    db.upsert_contact(ROOM_KEY, 'Room', type=3)
    db.save_room_settings(ROOM_KEY, viewers='read', auto_login=True)
    db.set_room_password(ROOM_KEY, 'RoomSecret-77')
    db.insert_direct_message(ROOM_KEY, 'in', 'a post', 1002, txt_type=2,
                             raw_json='{"s": "DmRawJsonSentinel-76"}', author_prefix='abababab')
    return {'conversation_id': f'c:{cid}', 'message_id': f'cm:{cm}', 'channel_id': cid,
            'dm_id': f'dm:{dm}'}


def test_no_viewer_route_returns_a_secret(make_app, device, db, monkeypatch):
    import time
    device_app = make_app(manager=device.dm, auth='on')
    assert device_app.auth_guard.enabled
    from app.routes import api
    monkeypatch.setattr(api, '_channels_cache',
                        [{'index': 1, 'name': '#secret', 'key': CHANNEL_KEY}])
    monkeypatch.setattr(api, '_channels_cache_timestamp', time.time())
    db.add_repeater(REPEATER_KEY)
    db.set_repeater_password(REPEATER_KEY, SECRETS['repeater password'])
    db.create_observer_broker('b1', 'mqtt.example', 1883, 'user', SECRETS['mqtt password'])
    db.set_setting_json('diagnostics_upload', {'url': 'https://u.example',
                                               'token': SECRETS['diagnostics token']})
    ids = _seed_v1(db)
    owner = owner_client(device_app)
    channel_keys = [ch['key'] for ch in owner.get('/api/channels').get_json()['channels']
                    if ch.get('key')]
    assert channel_keys, 'the fake radio should report channel keys to the owner'
    viewer, _ = token_client(device_app, role='viewer')
    assert viewer.get('/api/v1/auth/me').get_json()['role'] == 'viewer'
    leaks, answered, v1 = [], 0, 0
    for rule in sorted(roles.VIEWER_READ):
        resp = viewer.get(_fill(rule, ids))
        assert resp.status_code not in (401, 403), rule
        answered += resp.status_code == 200
        body = resp.get_data(as_text=True)
        secrets = list(SECRETS.items()) + [('channel key', k) for k in channel_keys]
        if rule.startswith('GET /api/v1/'):
            # Every v1 read route answers with real data, so the check is not vacuous
            assert resp.status_code == 200, (rule, body[:300])
            v1 += 1
            secrets += list(V1_SECRETS.items())
            if '"secret":' in body:
                leaks.append((rule, 'a secret field'))
        for what, secret in secrets:
            if secret.lower() in body.lower():
                leaks.append((rule, what))
    assert leaks == []
    assert answered > 30
    assert v1 >= 12


# ---------------------------------------------------------------- /api/v1/auth

def test_pairing_with_a_qr_code(auth_app):
    owner = owner_client(auth_app)
    issued = owner.post('/api/v1/auth/pairing-codes', json={'role': 'viewer',
                                                           'device_name': 'Tablet'})
    assert issued.status_code == 201
    body = issued.get_json()
    assert body['qr_payload'].startswith('mcwebui://pair?v=1&url=http%3A%2F%2Flocalhost&code=')
    assert body['qr_png'].startswith('data:image/png;base64,')
    status = owner.get('/api/v1/auth/pairing-codes/current').get_json()['pairing']
    assert status['state'] == 'pending' and 'code' not in status
    with auth_app.test_client() as app_side:
        bad = app_side.post('/api/v1/auth/pair', json={'code': 'NOPE0-NOPE0'})
        assert bad.status_code == 401
        assert bad.get_json() == {'error': {'code': 'invalid_pairing_code',
                                            'message': 'invalid pairing code'}}
        ok = app_side.post('/api/v1/auth/pair', json={'code': body['code']})
        assert ok.status_code == 201
        token = ok.get_json()['token']
        me = app_side.get('/api/v1/auth/me', headers={'X-MC-Token': token}).get_json()
        assert me['role'] == 'viewer' and me['kind'] == 'token' and me['name'] == 'Tablet'
    assert owner.get('/api/v1/auth/pairing-codes/current').get_json()['pairing']['state'] == 'used'


def test_qr_carries_public_url_and_fingerprint(auth_app, monkeypatch):
    monkeypatch.setattr(config, 'MC_PUBLIC_URL', 'https://mc.example.org')
    monkeypatch.setattr(config, 'MC_TLS_FINGERPRINT', 'AB:CD:EF')
    owner = owner_client(auth_app)
    uri = owner.post('/api/v1/auth/pairing-codes', json={}).get_json()['qr_payload']
    assert 'url=https%3A%2F%2Fmc.example.org' in uri and uri.endswith('&fp=abcdef')


def test_token_with_the_password(auth_app):
    set_password(auth_app)
    with auth_app.test_client() as c:
        assert c.post('/api/v1/auth/token', json={'password': 'wrong'}).status_code == 401
        ok = c.post('/api/v1/auth/token', json={'password': PASSWORD, 'device_name': 'Pixel',
                                                'role': 'viewer'})
        assert ok.status_code == 201 and ok.get_json()['role'] == 'viewer'
        assert c.post('/api/v1/auth/token', json={'password': PASSWORD,
                                                  'role': 'admin'}).status_code == 400


def test_token_endpoint_rate_limits_with_retry_after(auth_app):
    set_password(auth_app)
    with auth_app.test_client() as c:
        for _ in range(5):
            c.post('/api/v1/auth/token', json={'password': 'wrong'})
        resp = c.post('/api/v1/auth/token', json={'password': PASSWORD})
        assert resp.status_code == 429 and int(resp.headers['Retry-After']) >= 1


def test_device_management(auth_app):
    owner = owner_client(auth_app)
    _, paired = token_client(auth_app)
    devices = owner.get('/api/v1/auth/devices').get_json()['devices']
    assert [d['name'] for d in devices] == ['test device']
    assert 'token_hash' not in devices[0]
    renamed = owner.patch(f"/api/v1/auth/devices/{paired['device_id']}",
                          json={'name': 'Phone', 'role': 'viewer'}).get_json()['device']
    assert renamed['name'] == 'Phone' and renamed['role'] == 'viewer'
    assert owner.patch('/api/v1/auth/devices/999', json={'name': 'x'}).status_code == 404
    assert owner.delete(f"/api/v1/auth/devices/{paired['device_id']}").status_code == 200
    assert owner.delete(f"/api/v1/auth/devices/{paired['device_id']}").status_code == 404
    assert owner.post('/api/v1/auth/devices/revoke-all').get_json() == {'revoked': 0}


def test_viewer_cannot_manage_devices(auth_app):
    viewer, _ = token_client(auth_app, role='viewer')
    assert viewer.get('/api/v1/auth/devices').status_code == 403
    assert viewer.post('/api/v1/auth/pairing-codes', json={}).status_code == 403
    assert viewer.get('/api/v1/auth/me').status_code == 200


def test_password_change_over_the_api(auth_app):
    owner = owner_client(auth_app)
    other = owner_client(auth_app)
    resp = owner.put('/api/v1/auth/password', json={'current': 'wrong', 'new': 'new password 2'})
    assert resp.status_code == 401
    resp = owner.put('/api/v1/auth/password', json={'current': PASSWORD, 'new': 'new password 2'})
    assert resp.get_json() == {'changed': True, 'sessions_ended': 1}
    assert owner.get('/api/status').status_code == 200
    assert other.get('/api/status').status_code == 401


def test_viewer_can_send_setting_over_the_api(auth_app):
    owner = owner_client(auth_app)
    assert owner.get('/api/v1/auth/settings').get_json()['viewer_can_send'] is False
    assert owner.put('/api/v1/auth/settings', json={'viewer_can_send': 'yes'}).status_code == 400
    assert owner.put('/api/v1/auth/settings',
                     json={'viewer_can_send': True}).get_json()['viewer_can_send'] is True


def test_logout_other_browsers(auth_app):
    a, b = owner_client(auth_app), owner_client(auth_app)
    assert a.post('/api/v1/auth/sessions/logout-others').get_json() == {'ended': 1}
    assert a.get('/api/status').status_code == 200
    assert b.get('/api/status').status_code == 401


# ---------------------------------------------------------------- review fixes

def test_transmitting_gets_need_the_csrf_header(auth_app):
    c = owner_client(auth_app)
    good = c.environ_base.pop('HTTP_X_CSRF_TOKEN')
    resp = c.get('/api/repeaters/' + 'ab' * 32 + '/status')
    assert resp.status_code == 403 and resp.get_json()['error'] == 'csrf_failed'
    resp = c.get('/api/repeaters/' + 'ab' * 32 + '/status', headers={'X-CSRF-Token': good})
    assert resp.status_code != 403
    assert c.get('/api/status').status_code == 200          # ordinary reads need nothing


def test_pairing_is_refused_while_auth_is_off(make_app):
    app = make_app(auth='off')
    with app.test_client() as c:
        resp = c.post('/api/v1/auth/pairing-codes', json={'role': 'owner'})
        assert resp.status_code == 409 and resp.get_json()['error']['code'] == 'auth_disabled'
        assert c.post('/api/v1/auth/token', json={'password': 'x'}).status_code == 409
        assert c.get('/api/v1/auth/me', headers={'X-MC-Token': 'junk'}).status_code == 200


def test_socket_accepts_the_token_header(auth_app):
    _, paired = token_client(auth_app, role='viewer')
    from app.main import socketio
    with auth_app.test_client() as c:
        sc = socketio.test_client(auth_app, namespace='/chat', flask_test_client=c,
                                  headers={'X-MC-Token': paired['token']})
        assert sc.is_connected('/chat')
        principal = next(iter(auth_app.auth_guard._sockets.values())).principal
        assert principal.kind == 'token'
        sc.disconnect(namespace='/chat')


def test_observer_status_and_device_config_are_owner_only(auth_app):
    viewer, _ = token_client(auth_app, role='viewer')
    assert viewer.get('/api/observer/status').status_code == 403
    assert viewer.get('/api/device/config').status_code == 403


def test_parallel_failures_are_all_counted(auth_app):
    import threading
    set_password(auth_app)
    errors = []

    def attempt():
        try:
            auth_app.auth.login('wrong', ip='5.5.5.5')
        except Exception as e:
            errors.append(getattr(e, 'code', str(e)))
    threads = [threading.Thread(target=attempt) for _ in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors.count('invalid_password') <= 6
    assert 'too_many_attempts' in errors


def test_socket_from_another_origin_is_refused(make_app):
    app = make_app(auth='off')
    from app.main import socketio
    with app.test_client() as c:
        bad = socketio.test_client(app, namespace='/chat', flask_test_client=c,
                                   headers={'Origin': 'https://evil.example'})
        assert not bad.is_connected('/chat')
        good = socketio.test_client(app, namespace='/chat', flask_test_client=c,
                                    headers={'Origin': 'https://localhost'})
        assert good.is_connected('/chat')
        good.disconnect(namespace='/chat')


def test_forwarded_host_does_not_widen_the_socket_origin(make_app):
    app = make_app(auth='off')
    from app.main import socketio
    with app.test_client() as c:
        sc = socketio.test_client(app, namespace='/chat', flask_test_client=c,
                                  headers={'Origin': 'https://evil.example',
                                           'X-Forwarded-Host': 'evil.example'})
        assert not sc.is_connected('/chat')
        ok = socketio.test_client(app, namespace='/chat', flask_test_client=c,
                                  headers={'Origin': 'https://localhost:443'})
        assert ok.is_connected('/chat')
        ok.disconnect(namespace='/chat')


# ---------------------------------------------------------------- R18 review L3

def test_viewers_learn_no_room_session(make_app, device, db):
    """GET /api/repeaters/<pk>/session is viewer-readable: it answers for saved
    repeaters only, never for a room server (its session is the owner's)."""
    app = make_app(manager=device.dm, auth='on')
    room, rpt, other = 'e4' * 32, 'ab' * 32, 'cd' * 32
    db.upsert_contact(room, 'Room', type=3)
    db.upsert_contact(rpt, 'Rep', type=2)
    db.add_repeater(rpt)
    db.add_repeater(room)                         # even when listed as a repeater
    for key in (room, rpt, other):
        device.dm.repeaters.sessions[key] = {'is_admin': True, 'permissions': 1,
                                             'logged_in_at': 1.0}
    viewer, _ = token_client(app, role='viewer')
    owner = owner_client(app)
    url = '/api/repeaters/{}/session'
    assert viewer.get(url.format(room)).get_json()['logged_in'] is False
    assert viewer.get(url.format(other)).get_json()['logged_in'] is False
    assert viewer.get(url.format(rpt)).get_json()['logged_in'] is True
    assert owner.get(url.format(room)).get_json()['logged_in'] is True
    assert viewer.get(f'/api/repeaters/{room}').get_json()['session'] == {'logged_in': False}
