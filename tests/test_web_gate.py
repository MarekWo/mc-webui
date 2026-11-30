"""The layer in front of the app (app/web/gate.py), the Socket.IO recipients
(app/web/socket_manager.py) and the body limits: what a client without a
credential can reach, hold or fill."""

import base64
import io
import os
import socket
import threading
import time

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from werkzeug.serving import make_server  # noqa: E402

from app.web import connections, gate as gate_module  # noqa: E402
from tests.test_auth_web import owner_client, set_password, socket_client, token_client  # noqa: E402

POLL = '/socket.io/?EIO=4&transport=polling'


@pytest.fixture
def auth_app(make_app):
    app = make_app(auth='on')
    set_password(app)
    return app


@pytest.fixture
def demo_app(make_app, monkeypatch):
    from app.config import config
    monkeypatch.setattr(config, 'MC_DEMO', True)
    app = make_app(auth='on')
    set_password(app)
    return app


@pytest.fixture(autouse=True)
def _no_leftover_long_lived():
    connections.non_owners._counts.clear()
    yield
    connections.non_owners._counts.clear()


def sio_server():
    from app.main import socketio
    return socketio.server


# ---------------------------------------------------------------- live pushes

def names(sc):
    """Event names that went out to this test client, connected or not."""
    return [p['name'] for p in sc.queue]


def publish_during_connect(app, monkeypatch, *topics):
    """Every topic is published while a connect handler is deciding: the
    moment python-socketio has the client in the broadcast room already."""
    real = app.auth_guard.socket_connect

    def socket_connect(namespace, auth, sid):
        for topic in topics:
            app.events.publish(topic, {'text': 'private'})
        return real(namespace, auth, sid)
    monkeypatch.setattr(app.auth_guard, 'socket_connect', socket_connect)


@pytest.mark.parametrize('namespace', ['/logs', '/chat', '/console'])
def test_a_refused_client_receives_nothing(auth_app, monkeypatch, namespace):
    publish_during_connect(auth_app, monkeypatch, 'log_entry', 'new_message', 'device_status')
    with auth_app.test_client() as c:
        sc = socket_client(auth_app, c, namespace)
        assert not sc.is_connected(namespace)
        assert names(sc) == []


def test_a_viewer_refused_on_logs_receives_nothing(auth_app, monkeypatch):
    c, paired = token_client(auth_app, role='viewer')
    publish_during_connect(auth_app, monkeypatch, 'log_entry')
    sc = socket_client(auth_app, c, '/logs', auth={'token': paired['token']})
    assert not sc.is_connected('/logs')
    assert names(sc) == []


def test_a_demo_visitor_refused_on_logs_receives_nothing(demo_app, monkeypatch):
    publish_during_connect(demo_app, monkeypatch, 'log_entry')
    with demo_app.test_client() as c:
        sc = socket_client(demo_app, c, '/logs')
        assert not sc.is_connected('/logs') and names(sc) == []


def test_a_signed_in_owner_receives_pushes(auth_app):
    c = owner_client(auth_app)
    csrf = c.environ_base['HTTP_X_CSRF_TOKEN']
    sc = socket_client(auth_app, c, '/logs', auth={'csrf': csrf})
    auth_app.events.publish('log_entry', {'message': 'x'})
    assert names(sc) == ['log_entry']


def test_a_client_about_to_be_let_in_receives_nothing_before_the_decision(auth_app, monkeypatch):
    c = owner_client(auth_app)
    publish_during_connect(auth_app, monkeypatch, 'log_entry')
    sc = socket_client(auth_app, c, '/logs', auth={'csrf': c.environ_base['HTTP_X_CSRF_TOKEN']})
    assert sc.is_connected('/logs') and names(sc) == []
    auth_app.events.publish('log_entry', {'message': 'after'})
    assert [p['args'][0]['message'] for p in sc.queue] == ['after']


def test_with_auth_off_pushes_arrive(make_app):
    app = make_app(auth='off')
    with app.test_client() as c:
        sc = socket_client(app, c, '/chat')
        app.events.publish('device_status', {'connected': True})
        assert names(sc) == ['device_status']


def test_a_revoked_client_receives_nothing_more_even_while_still_listed(auth_app, monkeypatch):
    c, paired = token_client(auth_app)
    sc = socket_client(auth_app, c, '/chat', auth={'token': paired['token']})
    # The worst case: Socket.IO's own disconnect does not get through.
    monkeypatch.setattr(auth_app.auth_guard._socketio.server, 'disconnect',
                        lambda *a, **kw: None)
    auth_app.auth.revoke_device(paired['device_id'])
    sc.queue.clear()
    auth_app.events.publish('new_message', {'type': 'dm'})
    auth_app.events.publish('new_message', {'type': 'dm', 'owner_only': True})
    assert names(sc) == []


def test_a_revocation_during_the_connect_is_not_missed(auth_app, monkeypatch):
    c, paired = token_client(auth_app)
    guard = auth_app.auth_guard
    real, calls = guard._resolve, []

    def resolve(cookies, token, ip):
        out = real(cookies, token, ip)
        if ip is None and not calls:            # socket_connect's first look-up
            calls.append(1)
            auth_app.auth.revoke_device(paired['device_id'])
        return out
    monkeypatch.setattr(guard, '_resolve', resolve)
    sc = socket_client(auth_app, c, '/chat', auth={'token': paired['token']})
    assert calls and not sc.is_connected('/chat')
    assert guard._sockets == {}


# ---------------------------------------------------------------- Socket.IO needs a credential

def test_engineio_session_is_refused_without_a_credential(auth_app):
    before = len(sio_server().eio.sockets)
    with auth_app.test_client() as c:
        for resp in (c.get(POLL), c.post(POLL + '&sid=x', data='40'),
                     c.get('/socket.io/?EIO=4&transport=websocket',
                           headers={'Upgrade': 'websocket', 'Connection': 'Upgrade'})):
            assert resp.status_code == 401
            assert 'WWW-Authenticate' not in resp.headers
    assert len(sio_server().eio.sockets) == before


def test_engineio_session_opens_with_a_session_or_a_token(auth_app):
    assert owner_client(auth_app).get(POLL).status_code == 200
    c, _ = token_client(auth_app, role='viewer')
    assert c.get(POLL).status_code == 200


def test_engineio_needs_our_origin(auth_app):
    c = owner_client(auth_app)
    assert c.get(POLL, headers={'Origin': 'https://evil.example'}).status_code == 403
    assert c.get(POLL, headers={'Origin': 'http://localhost'}).status_code == 200


def test_engineio_is_open_with_auth_off(make_app):
    with make_app(auth='off').test_client() as c:
        assert c.get(POLL).status_code == 200


def test_demo_visitors_open_a_bounded_number_of_sessions(demo_app, monkeypatch):
    with demo_app.test_client() as c:
        assert c.get(POLL).status_code == 200
        monkeypatch.setattr(gate_module, 'MAX_ANONYMOUS_SESSIONS', len(sio_server().eio.sockets))
        assert c.get(POLL).status_code == 503
        assert owner_client(demo_app).get(POLL).status_code == 200


def test_an_engineio_message_is_bounded_while_it_arrives(auth_app, monkeypatch):
    import engineio.async_drivers._websocket_wsgi as driver
    seen = {}
    monkeypatch.setattr(driver.simple_websocket, 'Server',
                        lambda environ, **kw: seen.update(kw) or pytest.skip.Exception)
    eio = sio_server().eio
    ws = eio._async['websocket'](lambda w: [], eio)
    try:
        ws({}, None)
    except AttributeError:              # the stand-in has no .mode
        pass
    assert seen['max_message_size'] == eio.max_http_buffer_size == 1000000


# ---------------------------------------------------------------- anonymous requests

def fill(app, key='all', leave=0):
    pool = app.gate.anonymous
    n = 0
    while pool.count(key) < pool.limit - leave:
        pool.acquire(key)
        n += 1
    return n


def test_anonymous_requests_have_their_own_pool(auth_app):
    fill(auth_app)
    with auth_app.test_client() as c:
        resp = c.get('/login')
        assert resp.status_code == 503 and resp.headers['Retry-After'] == '2'
        assert c.get('/static/css/style.css').status_code == 503
        assert c.get('/health').status_code in (200, 503) and c.get('/health').data != resp.data
    assert owner_client(auth_app).get('/api/regions').status_code == 200
    assert token_client(auth_app)[0].get('/api/v1/auth/me').status_code == 200


def test_one_address_cannot_take_the_whole_pool(auth_app):
    pool = auth_app.gate.anonymous
    share = pool.limit * 3 // 4
    assert 0 < share < pool.limit
    for _ in range(share):
        pool.acquire(('address', '127.0.0.1'))
    with auth_app.test_client() as c:
        assert c.get('/login').status_code == 503
        assert c.get('/login', environ_base={'REMOTE_ADDR': '10.0.0.9'}).status_code == 200


def test_slots_are_given_back(auth_app, monkeypatch):
    pool = auth_app.gate.anonymous
    with auth_app.test_client() as c:
        for path in ('/login', '/static/css/style.css', '/nope', '/api/status'):
            c.get(path).close()
            assert pool._counts == {}, path
    monkeypatch.setattr(auth_app.gate, 'wsgi_app', lambda e, s: 1 / 0)
    with auth_app.test_client() as c, pytest.raises(ZeroDivisionError):
        c.get('/login')
    assert pool._counts == {}


def test_the_slot_is_held_until_the_body_is_sent(auth_app):
    pool = auth_app.gate.anonymous
    environ = {'REQUEST_METHOD': 'GET', 'PATH_INFO': '/static/css/style.css', 'SERVER_NAME': 'x',
               'SERVER_PORT': '80', 'wsgi.url_scheme': 'http', 'wsgi.input': io.BytesIO(),
               'wsgi.errors': io.StringIO(), 'REMOTE_ADDR': '10.0.0.1'}
    body = auth_app.wsgi_app(environ, lambda *a: None)
    next(body)
    assert pool.count('all') == 1
    body.close()
    assert pool._counts == {}


class FakeSocket:
    def __init__(self):
        self.ended = False

    def shutdown(self, how):
        self.ended = True


def test_a_late_anonymous_request_is_cut(auth_app, monkeypatch):
    gate = auth_app.gate
    monkeypatch.setattr(gate_module, 'ANONYMOUS_SECONDS', 0.0)
    monkeypatch.setattr(gate, '_start_reaper', lambda: None)
    sock = FakeSocket()

    def slow(environ, start_response):
        assert gate.reap_expired() == 1
        start_response('200 OK', [])
        return []
    monkeypatch.setattr(gate, 'wsgi_app', slow)
    with auth_app.test_client() as c:
        c.get('/login', environ_overrides={'gunicorn.socket': sock}).close()
        assert sock.ended and gate._live == {}


def test_a_signed_in_request_has_no_deadline(auth_app, monkeypatch):
    gate = auth_app.gate
    monkeypatch.setattr(gate_module, 'ANONYMOUS_SECONDS', 0.0)
    sock = FakeSocket()

    def check(environ, start_response):
        assert gate.reap_expired() == 0
        start_response('200 OK', [])
        return []
    c = owner_client(auth_app)
    monkeypatch.setattr(gate, 'wsgi_app', check)
    c.get('/', environ_overrides={'gunicorn.socket': sock})
    assert not sock.ended


def test_behind_a_trusted_proxy_the_gate_sees_the_client_address(make_app, monkeypatch):
    from app.config import config
    monkeypatch.setattr(config, 'MC_TRUST_PROXY', True)
    app = make_app(auth='on')
    set_password(app)
    pool = app.gate.anonymous
    for _ in range(pool.limit * 3 // 4):
        pool.acquire(('address', '203.0.113.7'))
    with app.test_client() as c:
        assert c.get('/login', headers={'X-Forwarded-For': '203.0.113.7'}).status_code == 503
        assert c.get('/login', headers={'X-Forwarded-For': '203.0.113.8'}).status_code == 200
    # ... Socket.IO too: its Origin check compares with the forwarded host
    c = owner_client(app)
    fwd = {'X-Forwarded-Host': 'mc.example.org', 'Origin': 'https://mc.example.org'}
    assert c.get(POLL, headers=fwd).status_code == 200


# ---------------------------------------------------------------- bodies

FORM = 'application/x-www-form-urlencoded'


@pytest.mark.parametrize('path, kind', [
    ('/login', FORM), ('/login', 'multipart/form-data; boundary=x'),
    ('/api/v1/auth/token', 'application/json'), ('/api/v1/auth/pair', 'application/json')])
def test_public_posts_take_a_small_body(auth_app, path, kind):
    with auth_app.test_client() as c:
        assert c.post(path, data=b'a' * (17 * 1024), content_type=kind).status_code == 413
        assert c.post(path, data=b'a' * (100 * 1024), content_type=kind).status_code == 413


def test_setup_takes_a_small_body(make_app):
    with make_app(auth='on').test_client() as c:
        assert c.post('/setup', data=b'a' * (17 * 1024), content_type=FORM).status_code == 413


def test_a_v1_refusal_has_the_v1_shape(auth_app):
    with auth_app.test_client() as c:
        resp = c.post('/api/v1/auth/token', data=b'a' * (17 * 1024), content_type='application/json')
        assert resp.get_json()['error']['code'] == 'request_entity_too_large'


def test_the_largest_legitimate_login_fits(auth_app):
    with auth_app.test_client() as c:
        html = c.get('/login').get_data(as_text=True)
        from tests.test_auth_web import form_csrf
        resp = c.post('/login', data={'csrf': form_csrf(html), 'password': 'ł' * 512})
        assert resp.status_code == 401          # read, and wrong


def test_anonymous_bodies_need_a_length(auth_app):
    with auth_app.test_client() as c:
        resp = c.post('/login', input_stream=io.BytesIO(b'a=b'), content_type=FORM,
                      headers={'Transfer-Encoding': 'chunked'},
                      environ_overrides={'wsgi.input_terminated': True, 'CONTENT_LENGTH': ''})
        assert resp.status_code == 411


def test_a_signed_in_body_is_bounded_too(auth_app):
    c = owner_client(auth_app)
    ok = c.post('/api/contacts/blocked-names-list', data=b'[' + b' ' * 100000 + b']',
                content_type='application/json')
    assert ok.status_code != 413
    resp = c.post('/api/messages', data=b'{"a":"' + b'x' * 1100000 + b'"}',
                  content_type='application/json')
    assert resp.status_code == 413
    assert resp.get_json() == {'success': False, 'error': 'request_entity_too_large'}


# ---------------------------------------------------------------- long-lived connections, live

@pytest.fixture
def live():
    servers = []

    def start(app):
        server = make_server('127.0.0.1', 0, app, threaded=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server.server_port
    yield start
    for server in servers:
        server.shutdown()


def upgrade(port, path, headers=''):
    key = base64.b64encode(os.urandom(16)).decode()
    s = socket.create_connection(('127.0.0.1', port), 5)
    s.sendall((f'GET {path} HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\n'
               f'Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n'
               f'Sec-WebSocket-Version: 13\r\n{headers}\r\n').encode())
    s.settimeout(5)
    return s, s.recv(200)


def wait_until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, 'condition not met in time'
        time.sleep(0.01)


EIO_WS = '/socket.io/?EIO=4&transport=websocket'


def test_a_websocket_counts_before_it_joins_a_namespace(auth_app, live, monkeypatch):
    port = live(auth_app)
    paired = auth_app.auth.pair_with_password('owner password 1', 'phone')
    token = f"X-MC-Token: {paired['token']}\r\n"
    s, answer = upgrade(port, EIO_WS)
    assert b' 401 ' in answer
    s.close()
    base = connections.limiter.open_count
    s, answer = upgrade(port, EIO_WS, token)
    assert b' 101 ' in answer
    wait_until(lambda: connections.limiter.open_count == base + 1)
    monkeypatch.setattr(connections.limiter, 'limit', base + 1)
    s2, answer = upgrade(port, EIO_WS, token)
    assert b' 503 ' in answer
    s2.close()
    s.close()
    wait_until(lambda: connections.limiter.open_count == base)


def test_a_revoked_credential_gives_its_thread_back(auth_app, live):
    port = live(auth_app)
    paired = auth_app.auth.pair_with_password('owner password 1', 'phone')
    s, answer = upgrade(port, EIO_WS, f"X-MC-Token: {paired['token']}\r\n")
    assert b' 101 ' in answer
    wait_until(lambda: auth_app.gate._live)
    assert auth_app.gate.drop_revoked() == 0
    auth_app.auth.revoke_device(paired['device_id'])
    assert auth_app.gate.drop_revoked() == 1
    wait_until(lambda: not auth_app.gate._live)
    s.close()


def test_visitors_get_at_most_half_and_one_address_less(demo_app, live, monkeypatch):
    port = live(demo_app)
    monkeypatch.setattr(connections.limiter, 'limit', connections.limiter.open_count + 8)
    cap = connections.non_owner_limit()
    held = [upgrade(port, EIO_WS) for _ in range(cap)]
    share = max(1, cap * 3 // 4)
    assert [b' 101 ' in a for _, a in held] == [True] * share + [False] * (cap - share)
    token = demo_app.auth.pair_with_password('owner password 1', 'phone')['token']
    s, answer = upgrade(port, EIO_WS, f'X-MC-Token: {token}\r\n')
    assert b' 101 ' in answer                   # the owner still gets in
    for sock, _ in held + [(s, b'')]:
        sock.close()
    wait_until(lambda: connections.non_owners.count('all') == 0)


def test_v1_ws_with_a_credential_in_the_handshake_skips_the_anonymous_pool(auth_app, live, monkeypatch):
    import app.api.v1.ws as ws_module
    monkeypatch.setattr(ws_module.PRE_AUTH, 'limit', 0)
    port = live(auth_app)
    token = auth_app.auth.pair_with_password('owner password 1', 'phone')['token']

    def first_frame(headers):
        s, data = upgrade(port, '/api/v1/ws', headers)
        while b'\r\n\r\n' not in data:
            data += s.recv(200)
        rest = data.split(b'\r\n\r\n', 1)[1]
        s.settimeout(0.5)
        try:
            rest = rest or s.recv(200)
        except socket.timeout:
            rest = b''
        s.close()
        return rest
    assert first_frame('')[:1] == b'\x88'                       # close frame (1013)
    assert first_frame('X-MC-Token: wrong\r\n')[:1] == b'\x88'
    assert first_frame(f'X-MC-Token: {token}\r\n') == b''       # waits for the auth frame
