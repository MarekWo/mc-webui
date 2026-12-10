"""Joining the public demo from the app (API revision 6): POST
/api/v1/auth/demo-device hands out a viewer token without a pairing code,
only while MC_DEMO is on.

Checked here: the route does not exist outside demo mode; the token has
exactly the anonymous demo visitor's rights (every url rule, every method);
idle expiry, the cap with least-recently-used pruning, the join limits; demo
tokens die with demo mode; the server DB migration keeps devices and links."""

import sqlite3

import pytest

from app.auth import instance, roles, tokens
from app.auth import service as auth_service
from app.auth.ratelimit import WindowLimit
from app.auth.service import AuthError, AuthService
from app.config import config
from app.storage.migrations.runner import migrate
from app.storage.server_db import SERVER_MIGRATIONS, ServerDatabase

JOIN = '/api/v1/auth/demo-device'


class Clock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


# ---------------------------------------------------------------- service, no Flask

@pytest.fixture
def sdb(tmp_path):
    database = ServerDatabase(tmp_path / 'server' / 'mc-server.db')
    yield database
    database.close()


def make_svc(sdb, tmp_path, demo=True, clock=None, limiter=None):
    keys = instance.InstanceKeys(instance.load_or_create(tmp_path / 'server' / 'instance.key'))
    return AuthService(sdb.auth, keys, tmp_path / 'setup-code.txt', clock=clock or Clock(),
                       limiter_clock=limiter or Clock(0.0), demo=demo)


def test_join_gives_a_viewer_that_resolves(sdb, tmp_path):
    svc = make_svc(sdb, tmp_path)
    joined = svc.join_demo('Pixel 8', ip='1.2.3.4', user_agent='mc-app')
    assert joined['role'] == 'viewer' and joined['name'] == 'Pixel 8'
    assert joined['idle_expiry_seconds'] == 14 * 86400
    p = svc.resolve_token(joined['token'])
    assert p.role == 'viewer' and p.kind == 'token' and p.device_id == joined['device_id']
    row = sdb.auth.get_device(joined['device_id'])
    assert row['paired_via'] == 'demo' and row['role'] == 'viewer'
    assert row['token_hash'] == tokens.sha256_hex(joined['token'])     # only the hash stored
    assert svc.join_demo(None)['name'] == 'Demo device'


def test_join_outside_demo_mode_is_not_found(sdb, tmp_path):
    svc = make_svc(sdb, tmp_path, demo=False)
    with pytest.raises(AuthError) as e:
        svc.join_demo('x')
    assert e.value.code == 'not_found'


def test_each_join_is_its_own_device(sdb, tmp_path):
    svc = make_svc(sdb, tmp_path)
    a, b = svc.join_demo('a', ip='1.1.1.1'), svc.join_demo('b', ip='1.1.1.1')
    assert a['token'] != b['token'] and a['device_id'] != b['device_id']


def test_idle_demo_token_expires(sdb, tmp_path):
    clock = Clock()
    svc = make_svc(sdb, tmp_path, clock=clock)
    joined = svc.join_demo('x')
    clock.t += 14 * 86400 - 60
    svc.invalidate_cache()
    assert svc.resolve_token(joined['token']) is not None       # used: last seen moves
    clock.t += 14 * 86400 - 60
    svc.invalidate_cache()
    assert svc.resolve_token(joined['token']) is not None
    clock.t += 14 * 86400 + 1
    svc.invalidate_cache()
    assert svc.resolve_token(joined['token']) is None
    assert sdb.auth.get_device(joined['device_id']) is None     # and is gone


def test_an_owner_token_never_expires_by_the_demo_rule(sdb, tmp_path):
    clock = Clock()
    svc = make_svc(sdb, tmp_path, clock=clock)
    svc.reset_password('owner password 1')
    paired = svc.pair_with_password('owner password 1', 'phone', role='viewer')
    clock.t += 400 * 86400
    svc.invalidate_cache()
    svc.purge_demo_devices()
    assert svc.resolve_token(paired['token']) is not None


def test_cap_drops_the_least_recently_used(sdb, tmp_path, monkeypatch):
    monkeypatch.setattr(auth_service, 'MAX_DEMO_DEVICES', 3)
    clock = Clock()
    svc = make_svc(sdb, tmp_path, clock=clock)
    revoked = []
    svc.add_revoke_listener(lambda kind, ident: revoked.append((kind, ident)))
    joined = []
    for i in range(3):
        joined.append(svc.join_demo(f'd{i}', ip=f'10.0.0.{i}'))
        clock.t += 10
    clock.t += 3600
    svc.resolve_token(joined[0]['token'])        # d0 is used again: d1 is now the oldest
    clock.t += 10
    fourth = svc.join_demo('d3', ip='10.0.0.9')
    names = sorted(d['name'] for d in svc.list_devices())
    assert names == ['d0', 'd2', 'd3']
    assert ('device', joined[1]['device_id']) in revoked
    svc.invalidate_cache()
    assert svc.resolve_token(joined[1]['token']) is None
    assert svc.resolve_token(fourth['token']) is not None


def test_owner_devices_are_never_pruned_by_the_cap(sdb, tmp_path, monkeypatch):
    monkeypatch.setattr(auth_service, 'MAX_DEMO_DEVICES', 1)
    svc = make_svc(sdb, tmp_path)
    svc.reset_password('owner password 1')
    owner = svc.pair_with_password('owner password 1', 'owner phone')
    for i in range(3):
        svc.join_demo(f'd{i}', ip=f'10.0.0.{i}')
    roles_left = sorted((d['role'], d['paired_via']) for d in svc.list_devices())
    assert roles_left == [('owner', 'password'), ('viewer', 'demo')]
    assert svc.resolve_token(owner['token']).role == 'owner'


def test_join_limit_per_address_and_in_total(sdb, tmp_path, monkeypatch):
    # Small per-address limit, so the three addresses below stay under the total.
    monkeypatch.setattr(auth_service, 'DEMO_JOINS_PER_ADDRESS', 10)
    limiter = Clock(0.0)
    svc = make_svc(sdb, tmp_path, limiter=limiter)
    for _ in range(auth_service.DEMO_JOINS_PER_ADDRESS):
        svc.join_demo('x', ip='5.5.5.5')
    with pytest.raises(AuthError) as e:
        svc.join_demo('x', ip='5.5.5.5')
    assert e.value.code == 'too_many_attempts' and e.value.retry_after > 0
    svc.join_demo('x', ip='6.6.6.6')                 # another address still may
    # one IPv6 host is its /64
    for i in range(auth_service.DEMO_JOINS_PER_ADDRESS):
        svc.join_demo('x', ip=f'2001:db8::{i + 1}')
    with pytest.raises(AuthError):
        svc.join_demo('x', ip='2001:db8::ffff')
    limiter.t += auth_service.DEMO_JOIN_WINDOW + 1
    svc.join_demo('x', ip='5.5.5.5')                 # the window moved on
    # the total
    limiter.t += auth_service.DEMO_JOIN_WINDOW + 1
    for i in range(auth_service.DEMO_JOINS_TOTAL):
        svc.join_demo('x', ip=f'7.7.{i}.1')
    with pytest.raises(AuthError) as e:
        svc.join_demo('x', ip='8.8.8.8')
    assert e.value.code == 'too_many_attempts'


def test_window_limit_refund():
    clock = Clock(0.0)
    lim = WindowLimit(2, 60, clock=clock)
    assert lim.take('k') == 0 and lim.take('k') == 0
    assert lim.take('k') == 60
    lim.refund('k')
    assert lim.take('k') == 0
    clock.t = 61
    assert lim.take('k') == 0


def test_demo_tokens_die_when_demo_mode_is_off(sdb, tmp_path):
    on = make_svc(sdb, tmp_path, demo=True)
    joined = on.join_demo('x')
    off = make_svc(sdb, tmp_path, demo=False)
    assert off.resolve_token(joined['token']) is None       # refused at once...
    joined2 = on.join_demo('y')
    off.bootstrap()                                          # ...and purged at start
    assert all(d['paired_via'] != 'demo' for d in off.list_devices())
    assert off.resolve_token(joined2['token']) is None


def test_a_demo_device_cannot_be_made_owner(sdb, tmp_path):
    svc = make_svc(sdb, tmp_path)
    joined = svc.join_demo('x')
    with pytest.raises(AuthError) as e:
        svc.update_device(joined['device_id'], role='owner')
    assert e.value.code == 'invalid_role'
    assert svc.update_device(joined['device_id'], name='renamed')
    with pytest.raises(sqlite3.IntegrityError):              # and the schema says so too
        with sdb.auth._provider.transaction() as conn:
            conn.execute("UPDATE devices SET role = 'owner' WHERE id = ?", (joined['device_id'],))


def test_bootstrap_in_demo_mode_drops_only_idle_demo_devices(sdb, tmp_path):
    clock = Clock()
    svc = make_svc(sdb, tmp_path, clock=clock)
    old = svc.join_demo('old')
    clock.t += 15 * 86400
    fresh = svc.join_demo('fresh')
    svc.bootstrap()
    names = [d['name'] for d in svc.list_devices()]
    assert names == ['fresh']
    assert svc.resolve_token(fresh['token']) is not None
    assert svc.resolve_token(old['token']) is None


# ---------------------------------------------------------------- migration m0004

def test_migration_keeps_devices_links_and_the_id_counter(tmp_path):
    path = tmp_path / 'mc-server.db'
    migrate(path, SERVER_MIGRATIONS[:3])
    conn = sqlite3.connect(path)
    conn.execute('PRAGMA foreign_keys=ON')
    for i, name in enumerate(('a', 'b', 'c'), start=1):
        conn.execute("INSERT INTO devices (name, role, token_hash, paired_via, created_at, "
                     "notify_sound) VALUES (?, 'viewer', ?, 'code', 1, ?)",
                     (name, f'{i:064d}', i % 2))
    conn.execute("INSERT INTO pairing_codes (code_hash, role, created_at, expires_at, used_at, "
                 "device_id) VALUES (?, 'viewer', 1, 2, 1, 2)", ('f' * 64,))
    conn.execute("DELETE FROM devices WHERE id = 3")          # the counter stays at 3
    conn.commit()
    conn.close()

    assert migrate(path, SERVER_MIGRATIONS[:4]).applied == [4]
    conn = sqlite3.connect(path)
    conn.execute('PRAGMA foreign_keys=ON')
    rows = conn.execute("SELECT id, name, notify_sound FROM devices ORDER BY id").fetchall()
    assert rows == [(1, 'a', 1), (2, 'b', 0)]
    assert conn.execute("SELECT device_id FROM pairing_codes").fetchone()[0] == 2
    conn.execute("INSERT INTO devices (name, role, token_hash, paired_via, created_at) "
                 "VALUES ('d', 'viewer', ?, 'demo', 5)", ('9' * 64,))
    assert conn.execute("SELECT max(id) FROM devices").fetchone()[0] == 4    # not 3 again
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO devices (name, role, token_hash, paired_via, created_at) "
                     "VALUES ('e', 'owner', ?, 'demo', 5)", ('8' * 64,))
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    # the FK still points at the new table: deleting a device nulls its code's link
    conn.execute("DELETE FROM devices WHERE id = 2")
    assert conn.execute("SELECT device_id FROM pairing_codes").fetchone()[0] is None
    conn.close()


def test_migration_on_an_empty_devices_table(tmp_path):
    path = tmp_path / 'mc-server.db'
    assert migrate(path, SERVER_MIGRATIONS).applied == [1, 2, 3, 4, 5]
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO devices (name, role, token_hash, paired_via, created_at) "
                 "VALUES ('d', 'viewer', ?, 'demo', 5)", ('9' * 64,))
    assert conn.execute("SELECT id FROM devices").fetchone()[0] == 1
    conn.close()


# ---------------------------------------------------------------- the real app

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')


@pytest.fixture
def demo_app(make_app, monkeypatch):
    monkeypatch.setattr(config, 'MC_DEMO', True)
    app = make_app(auth='on')
    app.auth.reset_password('owner password 1')
    return app


@pytest.fixture
def private_app(make_app, monkeypatch):
    monkeypatch.setattr(config, 'MC_DEMO', False)
    app = make_app(auth='on')
    app.auth.reset_password('owner password 1')
    return app


def join(app, **body):
    """POST and close the answer at once: an open answer holds a place in the
    gate's login pool (app/web/gate.py)."""
    with app.test_client() as c:
        resp = c.post(JOIN, json=body)
        resp.get_data()
        resp.close()
        return resp


def test_server_advertises_the_feature_only_in_demo_mode(demo_app, private_app):
    for app, on in ((demo_app, True), (private_app, False)):
        with app.test_client() as c:
            body = c.get('/api/v1/server').get_json()
        assert body['api_revision'] >= 6
        assert ('auth.demo_device' in body['features']) is on
        assert body['auth']['demo'] is on
        assert body['auth']['methods'] == ['pairing_code', 'password']


def test_endpoint_does_not_exist_outside_demo_mode(private_app):
    resp = join(private_app, device_name='x')
    assert resp.status_code == 404
    assert resp.get_json()['error']['code'] == 'not_found'
    assert private_app.auth.list_devices() == []
    with private_app.test_client() as c:                     # nor with the owner's token
        c.environ_base['HTTP_X_MC_TOKEN'] = private_app.auth.pair_with_password(
            'owner password 1', 'o')['token']
        assert c.post(JOIN, json={}).status_code == 404
    assert [d['paired_via'] for d in private_app.auth.list_devices()] == ['password']


def test_endpoint_is_not_found_with_auth_off_either(make_app, monkeypatch):
    monkeypatch.setattr(config, 'MC_DEMO', False)
    app = make_app(auth='off')
    assert join(app).status_code == 404


def test_join_over_http(demo_app):
    resp = join(demo_app, device_name='Pixel 8')
    assert resp.status_code == 201
    body = resp.get_json()
    assert set(body) == {'token', 'device_id', 'role', 'name', 'idle_expiry_seconds'}
    assert body['role'] == 'viewer' and body['name'] == 'Pixel 8'
    with demo_app.test_client() as c:
        c.environ_base['HTTP_X_MC_TOKEN'] = body['token']
        me = c.get('/api/v1/auth/me').get_json()
    assert me['role'] == 'viewer' and me['kind'] == 'token' and me['device_id'] == body['device_id']
    assert me['viewer_can_send'] is True
    devices = demo_app.auth.list_devices()
    assert [(d['name'], d['paired_via'], d['role']) for d in devices] == [
        ('Pixel 8', 'demo', 'viewer')]


def test_join_rate_limit_answers_429_with_retry_after(demo_app):
    for _ in range(auth_service.DEMO_JOINS_PER_ADDRESS):
        assert join(demo_app).status_code == 201
    resp = join(demo_app)
    assert resp.status_code == 429
    assert resp.get_json()['error']['code'] == 'too_many_attempts'
    assert int(resp.headers['Retry-After']) > 0


def test_join_body_is_bounded(demo_app):
    with demo_app.test_client() as c:
        resp = c.post(JOIN, data='{"device_name": "' + 'x' * 20000 + '"}',
                      content_type='application/json')
    assert resp.status_code == 413
    long_name = join(demo_app, device_name='y' * 500).get_json()['name']
    assert len(long_name) == 64


def test_owner_cannot_promote_a_demo_device(demo_app):
    joined = join(demo_app).get_json()
    with demo_app.test_client() as c:
        c.environ_base['HTTP_X_MC_TOKEN'] = demo_app.auth.pair_with_password(
            'owner password 1', 'o')['token']
        resp = c.patch(f"/api/v1/auth/devices/{joined['device_id']}", json={'role': 'owner'})
        assert resp.status_code == 400
        assert resp.get_json()['error']['code'] == 'invalid_role'
        # but may revoke it
        assert c.delete(f"/api/v1/auth/devices/{joined['device_id']}").status_code == 200
    with demo_app.test_client() as c:
        c.environ_base['HTTP_X_MC_TOKEN'] = joined['token']
        assert c.get('/api/v1/auth/me').status_code == 401


def _fill_rule(method, rule):
    import re
    path = re.sub(r'<int:[a-z_]+>', '1', rule)
    path = re.sub(r'<path:[a-z_]+>', 'x', path)
    path = re.sub(r'<(pubkey|public_key)>', 'ab' * 32, path)
    path = re.sub(r'<[a-z_]+>', '1', path)
    return path


def _status(client, path, method):
    resp = client.open(path, method=method, json={})
    resp.get_data()
    resp.close()                     # an open answer holds a place in the gate's pool
    return resp.status_code


def test_demo_token_has_exactly_the_anonymous_visitors_rights(demo_app):
    """Every url rule, every method: a demo token is refused wherever the
    anonymous demo visitor is, and where the visitor is let through the
    token is too. The token's only extra is its own notification switch."""
    token = join(demo_app).get_json()['token']
    anon = demo_app.test_client()
    tok = demo_app.test_client()
    tok.environ_base['HTTP_X_MC_TOKEN'] = token
    refused = (401, 403)
    skip = {('POST', JOIN), ('POST', '/logout'), ('POST', '/login'), ('POST', '/setup')}
    checked, owner_only, differences, statuses = 0, 0, [], {}
    for rule in demo_app.url_map.iter_rules():
        for method in sorted(rule.methods - {'HEAD', 'OPTIONS'}):
            if (method, rule.rule) in skip:
                continue
            key = roles.rule_key(method, rule.rule)
            path = _fill_rule(method, rule.rule)
            a, t = _status(anon, path, method), _status(tok, path, method)
            checked += 1
            if roles.decide('viewer', key, True) is not None:
                owner_only += 1
                assert t == 403, (key, t)
                assert a in refused, (key, a)
            if (a in refused) != (t in refused):
                differences.append((key, a, t))
            statuses[t] = statuses.get(t, 0) + 1
            assert t != 503 or a == 503, (key, 'the gate refused the token', t)
    # The token's extra: it is a device, so its notification switch is stored;
    # for the anonymous visitor the same PATCH is a 409 not_a_device, not a refusal.
    # Revision 8: a device may ask for a web sign-on code (a viewer session,
    # the same rights again); the anonymous visitor has no device (403).
    assert differences == [('POST /api/v1/auth/web-session-code', 403, 201)], differences
    assert checked > 250 and owner_only > 150
    print('demo token statuses:', sorted(statuses.items()), 'checked', checked,
          'owner-only', owner_only)


def test_demo_token_sockets_are_a_viewers(demo_app):
    from app.main import socketio
    token = join(demo_app).get_json()['token']
    with demo_app.test_client() as c:
        for ns, ok in (('/chat', True), ('/console', False), ('/logs', False)):
            sc = socketio.test_client(demo_app, namespace=ns, flask_test_client=c,
                                      auth={'token': token})
            assert sc.is_connected(ns) is ok, ns
            if ok:
                sc.disconnect(namespace=ns)


def test_demo_token_notify_switch_is_its_own(demo_app):
    a = join(demo_app).get_json()['token']
    b = join(demo_app).get_json()['token']
    with demo_app.test_client() as c:
        c.environ_base['HTTP_X_MC_TOKEN'] = a
        resp = c.patch('/api/v1/notifications/settings', json={'enabled': False})
        assert resp.status_code == 200
        assert resp.get_json()['settings'] == {'enabled': False, 'sound': True, 'stored': True}
    with demo_app.test_client() as c:
        c.environ_base['HTTP_X_MC_TOKEN'] = b
        assert c.get('/api/v1/notifications/settings').get_json()['settings']['enabled'] is True


def test_expired_demo_token_is_401_invalid_token(demo_app):
    joined = join(demo_app).get_json()
    demo_app.auth._clock = Clock(demo_app.auth.now() + 15 * 86400)
    demo_app.auth.invalidate_cache()
    with demo_app.test_client() as c:
        c.environ_base['HTTP_X_MC_TOKEN'] = joined['token']
        resp = c.get('/api/v1/conversations')
    assert resp.status_code == 401
    assert resp.get_json()['error']['code'] == 'invalid_token'


def test_demo_token_ws_role_is_viewer(demo_app):
    """/api/v1/ws authenticates through the same resolve as HTTP."""
    joined = join(demo_app).get_json()
    with demo_app.test_request_context('/api/v1/ws'):
        principal, _, reason = demo_app.auth_guard.authenticate_ws({}, joined['token'], None)
    assert reason == '' and principal.role == 'viewer' and principal.kind == 'token'


def test_an_open_socket_keeps_a_demo_device_alive(demo_app):
    """An app that only listens (notify-mode /api/v1/ws, Socket.IO) makes no
    HTTP requests: the sweep counts its open socket as use."""
    from app.main import socketio
    joined = join(demo_app).get_json()
    clock = Clock(demo_app.auth.now())
    demo_app.auth._clock = clock
    with demo_app.test_client() as c:
        sc = socketio.test_client(demo_app, namespace='/chat', flask_test_client=c,
                                  auth={'token': joined['token']})
        assert sc.is_connected('/chat')
        for _ in range(3):                         # 3 x 10 days with the socket open
            clock.t += 10 * 86400
            assert demo_app.auth_guard.revalidate_sockets() == 0
        demo_app.auth.repo._write(lambda: None)    # the touches are queued: drain the writer
        sc.disconnect(namespace='/chat')
    demo_app.auth.invalidate_cache()
    row = demo_app.auth.repo.get_device(joined['device_id'])
    assert row['last_seen_at'] >= clock.t - 60
    assert demo_app.auth.resolve_token(joined['token']) is not None
