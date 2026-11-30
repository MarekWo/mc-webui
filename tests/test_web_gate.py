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
    from app.web import sockets
    seen = {}
    monkeypatch.setattr(sockets, 'Server',
                        lambda environ, **kw: seen.update(kw) or pytest.skip.Exception)
    eio = sio_server().eio
    ws = eio._async['websocket'](lambda w: [], eio)
    try:
        ws({}, None)
    except AttributeError:              # the stand-in has no .mode
        pass
    assert seen['max_message_size'] == eio.max_http_buffer_size == 1000000


# ---------------------------------------------------------------- anonymous requests

CSS = '/static/css/style.css'


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(gate_module, 'WAIT_SECONDS', 0.0)


def fill(pool):
    while pool.acquire('all'):
        pass


def test_anonymous_requests_have_their_own_pool(auth_app):
    fill(auth_app.gate.anonymous)
    with auth_app.test_client() as c:
        resp = c.get(CSS)
        assert resp.status_code == 503 and resp.headers['Retry-After'] == '2'
        assert c.get('//static/css/style.css').status_code == 503
        assert c.get('/login').status_code == 200           # a pool of its own
        assert c.get('/api/v1/server').status_code == 200
        assert c.get('/health').status_code in (200, 503) and c.get('/health').data != resp.data
    assert owner_client(auth_app).get('/api/regions').status_code == 200
    assert token_client(auth_app)[0].get('/api/v1/auth/me').status_code == 200


def test_one_address_cannot_take_the_whole_pool(auth_app):
    pool = auth_app.gate.anonymous
    share = pool.limit * 3 // 4
    assert 0 < share < pool.limit
    for _ in range(share):
        pool.acquire(('one', '127.0.0.1'))
    with auth_app.test_client() as c:
        assert c.get(CSS).status_code == 503
        assert c.get(CSS, environ_base={'REMOTE_ADDR': '10.0.0.9'}).status_code == 200


def test_slots_are_given_back(auth_app, monkeypatch):
    gate = auth_app.gate
    c, paired = token_client(auth_app, role='viewer')
    for client in (auth_app.test_client(), c):
        for path in ('/login', CSS, '/nope', '/api/status'):
            client.get(path).close()
            assert not (gate.anonymous._counts or gate.logins._counts or gate.viewers._counts), path
    monkeypatch.setattr(auth_app.gate, 'wsgi_app', lambda e, s: 1 / 0)
    with auth_app.test_client() as c, pytest.raises(ZeroDivisionError):
        c.get(CSS)
    assert gate.anonymous._counts == {}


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
    monkeypatch.setattr(gate_module, 'SHARED_SECONDS', 0.0)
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


def test_an_owners_request_has_no_deadline(auth_app, monkeypatch):
    gate = auth_app.gate
    monkeypatch.setattr(gate_module, 'SHARED_SECONDS', 0.0)
    monkeypatch.setattr(gate_module, 'VIEWER_SECONDS', 0.0)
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
        pool.acquire(('one', '203.0.113.7'))
    with app.test_client() as c:
        assert c.get(CSS, headers={'X-Forwarded-For': '203.0.113.7'}).status_code == 503
        assert c.get(CSS, headers={'X-Forwarded-For': '203.0.113.8'}).status_code == 200
        # the app has one address: nobody picks where its links point
        page = c.get('/login', headers={'X-Forwarded-Prefix': '//evil.example'})
        assert b'evil.example' not in page.data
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
    auth_app.auth.revoke_device(paired['device_id'])            # at once, not at the next sweep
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


# ---------------------------------------------------------------- findings of the second review

def test_a_burst_waits_for_a_place(auth_app, monkeypatch):
    monkeypatch.setattr(gate_module, 'WAIT_SECONDS', 5.0)
    pool = auth_app.gate.anonymous
    fill(pool)
    threading.Timer(0.3, lambda: pool.release('all')).start()
    with auth_app.test_client() as c:
        assert c.get(CSS).status_code == 200
    assert auth_app.gate.waiting._counts == {}
    pool.acquire('all')
    fill(auth_app.gate.waiting)
    start = time.monotonic()
    with auth_app.test_client() as c:
        assert c.get(CSS).status_code == 503 and time.monotonic() - start < 2


def test_viewers_have_a_pool_a_deadline_and_small_bodies(auth_app, monkeypatch):
    gate = auth_app.gate
    c, paired = token_client(auth_app, role='viewer')
    path = '/api/v1/notifications/settings'
    assert c.patch(path, json={'enabled': True}).status_code == 200
    assert c.patch(path, data=b'x' * 70000, content_type='application/json').status_code == 413
    assert c.patch(path, input_stream=io.BytesIO(b'{}'), headers={'Transfer-Encoding': 'chunked'},
                   environ_overrides={'CONTENT_LENGTH': ''}).status_code == 411
    for _ in range(gate.viewers.limit * 3 // 4):
        assert gate.viewers.acquire(('one', f"device:{paired['device_id']}"))
    assert c.get('/api/v1/auth/me').status_code == 503
    other, _ = token_client(auth_app, role='viewer')
    assert other.get('/api/v1/auth/me').status_code == 200
    sock = FakeSocket()
    monkeypatch.setattr(gate, '_start_reaper', lambda: None)

    def slow(environ, start_response):
        assert gate.reap_expired() == 0                 # not yet
        for lv in gate._live.values():
            lv.deadline = 0
        assert gate.reap_expired() == 1
        start_response('200 OK', [])
        return []
    monkeypatch.setattr(gate, 'wsgi_app', slow)
    other.get('/', environ_overrides={'gunicorn.socket': sock}).close()
    assert sock.ended


@pytest.mark.parametrize('role', ['viewer', 'owner'])
def test_revoking_ends_a_request_whose_body_is_still_coming(auth_app, monkeypatch, role):
    gate, sock = auth_app.gate, FakeSocket()
    c, paired = token_client(auth_app, role=role)

    def slow(environ, start_response):
        assert not sock.ended
        auth_app.auth.revoke_device(paired['device_id'])
        assert sock.ended
        start_response('200 OK', [])
        return []
    monkeypatch.setattr(gate, 'wsgi_app', slow)
    body = b'x' * (70000 if role == 'owner' else 10)
    c.post('/api/messages', data=body, environ_overrides={'gunicorn.socket': sock}).close()
    assert sock.ended


def test_one_address_cannot_open_every_demo_session(demo_app, monkeypatch):
    server = sio_server()
    monkeypatch.setattr(gate_module, 'MAX_ANONYMOUS_SESSIONS', len(server.eio.sockets) + 4)
    with demo_app.test_client() as c:
        got = [c.get(POLL).status_code for _ in range(4)]
        assert got[0] == 200 and got[-1] == 503
        assert c.get(POLL, environ_base={'REMOTE_ADDR': '10.0.0.9'}).status_code == 200


def frame(data, opcode=1):
    n = len(data)
    head = bytes([0x80 | opcode])
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 65536:
        head += bytes([0x80 | 126]) + n.to_bytes(2, 'big')
    else:
        head += bytes([0x80 | 127]) + n.to_bytes(8, 'big')
    return head + bytes(4) + data


def test_an_oversized_message_gives_the_thread_back(demo_app, live):
    port = live(demo_app)
    base = connections.limiter.open_count
    for _ in range(5):
        s, answer = upgrade(port, EIO_WS)
        assert b' 101 ' in answer
        try:
            s.sendall(frame(b'4' * 1200000))
        except OSError:
            pass
        s.close()
    wait_until(lambda: connections.limiter.open_count == base, timeout=10)


def test_binary_attachments_are_not_collected(demo_app):
    with demo_app.test_client() as c:
        sc = socket_client(demo_app, c, '/chat')
        server = sio_server()
        eio_sid = sc.eio_sid
        server._handle_eio_message(eio_sid, '459999999-/chat,["x",1]'[1:])
        assert eio_sid not in server._binary_packet
        assert not sc.is_connected('/chat') or \
            server.manager.sid_from_eio_sid(eio_sid, '/chat') is None


@pytest.mark.parametrize('junk', [b'\0' * 50, 'x', '9', '2{', '2' + '[' * 20000, '4/chat,"x"', '', '2', '2[]',
                                  '2[{}]', '2"x"', '3', '3/chat,5', '0{', '5-[', '6'])
def test_junk_packets_are_no_server_error(demo_app, caplog, junk):
    with demo_app.test_client() as c:
        sc = socket_client(demo_app, c, '/chat')
        sio_server()._handle_eio_message(sc.eio_sid, junk)
        assert sc.is_connected('/chat')
    assert not [r for r in caplog.records if r.exc_info]


def test_text_packets_decode_as_before():
    from app.web.socket_manager import TextPacket
    p = TextPacket(encoded_packet='2/console,7["send_command",{"command":"help"}]')
    assert (p.packet_type, p.namespace, p.id) == (2, '/console', 7)
    assert p.data == ['send_command', {'command': 'help'}]
    assert TextPacket(packet_type=2, data=['a', 1], namespace='/chat').encode() == '2/chat,["a",1]'


class SlowSocket:
    """A socket with a timeout that takes part of what it is given."""
    sent = b''

    def settimeout(self, t):
        self.timeout = t

    def send(self, data):
        self.sent += data[:10]
        return min(10, len(data))

    def sendall(self, data):
        self.sent += data


def test_socketio_frames_are_sent_whole():
    from app.web import sockets
    raw = SlowSocket()
    s = sockets.SendAll(raw, 60)
    assert s.send(b'x' * 100) == 100 and raw.sent == b'x' * 100 and raw.timeout == 60
    import flask_sock
    assert flask_sock.Server is sockets.Server
    assert sio_server().eio._async['websocket'] is sockets.EngineIoWebSocket


@pytest.mark.parametrize('wrap', [True, False])
def test_a_slow_reader_gets_whole_frames(wrap):
    """A socket with a timeout (app/web/worker.py gives it one) sends only what
    fits; the WebSocket library ignores how much that was."""
    from app.web import sockets
    left, right = socket.socketpair()
    left.settimeout(5)
    out = sockets.SendAll(left, 5) if wrap else left
    data, got = os.urandom(4_000_000), []

    def read():
        time.sleep(0.3)
        while chunk := right.recv(65536):
            got.append(chunk)
    reader = threading.Thread(target=read)
    reader.start()
    out.send(data)
    left.close()
    reader.join(10)
    right.close()
    assert (b''.join(got) == data) is wrap


def test_unread_messages_are_bounded(demo_app, live, monkeypatch):
    """A client that floods /api/v1/ws while its handler is busy is closed."""
    import app.api.v1.ws as ws_module
    from app.web import sockets
    seen = []
    real = sockets.Server._handle_events

    def handle(self):
        out = real(self)
        seen.append(len(self.input_buffer))
        return out
    monkeypatch.setattr(sockets.Server, '_handle_events', handle)
    monkeypatch.setattr(ws_module, '_live', lambda ws, client, position: time.sleep(3))
    port = live(demo_app)
    s, data = upgrade(port, '/api/v1/ws')
    s.sendall(frame(b'{"type":"auth"}') + frame(b'{"type":"resume"}'))
    time.sleep(0.5)
    try:
        for _ in range(50):
            s.sendall(frame(b'{"type":"auth"}') * 100)
    except OSError:
        pass
    wait_until(lambda: seen and seen[-1] == 0 and max(seen) <= 400)
    s.close()


def test_no_unauthenticated_input_is_a_server_error(auth_app, caplog):
    with auth_app.test_client() as c:
        deep = c.post('/api/v1/auth/pair', data=b'[' * 15000, content_type='application/json')
        assert deep.status_code in (400, 401)
        lone = c.post('/api/v1/auth/token', data=b'{"password":"\\ud800aaaaaaaaaa"}',
                      content_type='application/json')
        assert lone.status_code == 401 and 'codec' not in lone.get_data(as_text=True)
        assert c.get('/api/v1/auth/me', headers={'X-MC-Token': 'x'}).status_code == 401
        assert c.head('/login').status_code == 200
    assert auth_app.auth.resolve_token('\ud800') is None
    assert 'Traceback' not in caplog.text


def test_a_made_up_session_logs_nobody_out(auth_app):
    owner_client(auth_app).get('/api/status')
    before = auth_app.auth._generation
    with auth_app.test_client() as c:
        c.set_cookie(auth_app.auth_guard.cookie_name, 'made-up')
        assert c.post('/logout').status_code == 302
    assert auth_app.auth._generation == before


def test_a_password_that_was_not_looked_at_is_no_failure(auth_app, monkeypatch):
    from app.auth.service import AuthError

    def busy(*a):
        raise AuthError('too_many_attempts', retry_after=1)
    real = auth_app.auth._verify
    monkeypatch.setattr(auth_app.auth, '_verify', busy)
    for _ in range(10):
        with pytest.raises(AuthError):
            auth_app.auth.login('owner password 1', '10.1.1.1')
    monkeypatch.setattr(auth_app.auth, '_verify', real)
    assert auth_app.auth.login('owner password 1', '10.1.1.1')


def test_one_ipv6_network_is_one_address(auth_app):
    from app.auth.service import AuthError
    key = connections.address_key
    assert key('2001:db8::1') == key('2001:db8::ffff:1') != key('2001:db8:0:1::1')
    assert key('::ffff:10.0.0.1') == key('10.0.0.1') == '10.0.0.1'
    codes = []
    for i in range(8):
        with pytest.raises(AuthError) as e:
            auth_app.auth.login('wrong', f'2001:db8::{i + 1:x}')
        codes.append(e.value.code)
    assert codes[-1] == 'too_many_attempts'


def test_private_answers_stay_out_of_shared_caches(auth_app):
    c = owner_client(auth_app)
    assert c.get('/').headers['Cache-Control'] == 'private, no-cache'
    from app.i18n import catalog_url
    url = catalog_url('en')
    assert 'immutable' in c.get(url).headers['Cache-Control']
    assert c.get('/i18n/en.00000000.js').headers['Cache-Control'] == 'no-cache'


def test_reads_are_bounded(auth_app, monkeypatch):
    c = owner_client(auth_app)
    seen = {}
    monkeypatch.setattr(auth_app.db, 'get_channel_messages',
                        lambda **kw: seen.update(kw) or [])
    for value, want in (('-1', 1), ('1000000000', 1000), ('500', 500), ('0', 50)):
        c.get(f'/api/messages?limit={value}')
        assert seen['limit'] == want
