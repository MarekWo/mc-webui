"""R16: /api/v1/ws over a real socket (werkzeug server in a thread,
simple_websocket client): auth, resume without gaps or repeats, revocation,
the connection limit, a lagging client, owner-only operation frames."""

import base64
import hashlib
import json
import socket
import struct
import threading
import time

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')
simple_websocket = pytest.importorskip('simple_websocket')

from werkzeug.serving import make_server  # noqa: E402

from app.web import connections  # noqa: E402
from app.web.ws_hub import WsClient  # noqa: E402

PASSWORD = 'owner password 1'


@pytest.fixture
def live(make_app):
    servers = []

    def start(auth='on'):
        app = make_app(auth=auth)
        if auth == 'on':
            app.auth.reset_password(PASSWORD)
        server = make_server('127.0.0.1', 0, app, threaded=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        app.ws_url = f'ws://127.0.0.1:{server.server_port}/api/v1/ws'
        return app
    yield start
    for server in servers:
        server.app.ws_hub.shutdown()
        server.shutdown()


def token(app, role='owner'):
    return app.auth.pair_with_password(PASSWORD, f'{role} phone', role=role)


class Client(simple_websocket.Client):
    """simple_websocket's client, minus a race that made these tests flaky.

    Its handshake handles only the 101 of what it read. A frame that arrived
    in the same read (``ready``, a 1013 close) stays in the parser until more
    bytes come: the close code was lost (1005) or the frame never showed up.
    """

    def _thread(self):
        self.connected = self._handle_events()
        super()._thread()


def connect(app, headers=None):
    return Client.connect(app.ws_url, headers=headers)


def wait_until(condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, 'condition not met in time'
        time.sleep(0.01)


def send(ws, **frame):
    ws.send(json.dumps(frame))


def recv(ws, timeout=5):
    raw = ws.receive(timeout)
    assert raw is not None, 'no frame in time'
    return json.loads(raw)


def recv_until(ws, type_, timeout=5):
    frames = []
    while True:
        frame = recv(ws, timeout)
        frames.append(frame)
        if frame['type'] == type_:
            return frames


def close_code(ws, timeout=5):
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            ws.receive(0.2)
    except simple_websocket.ConnectionClosed as e:
        return int(e.reason)
    raise AssertionError('the server did not close')


def ready(app, role='owner', cursor=None, paired=None):
    paired = paired or token(app, role)
    ws = connect(app)
    send(ws, type='auth', token=paired['token'])
    hello = recv(ws)
    assert hello == {'type': 'ready', 'role': role, 'auth': 'on', 'ping_interval': 25,
                     'radio': None}
    send(ws, type='resume', cursor=cursor)
    return ws, paired


def events(frames):
    return [f['event'] for f in frames if f['type'] == 'event']


@pytest.mark.parametrize('tail, expected', [
    (b'\x88\x02' + struct.pack('!H', 1013), 1013),
    (b'\x81\x05ready', 'ready'),
    (b'\x81\x05ready' + b'\x88\x02' + struct.pack('!H', 1013), 'ready'),
])
def test_client_sees_a_frame_sent_together_with_the_101(tail, expected):
    """Guards the test client itself: handshake reply and frames in one packet."""
    listener = socket.create_server(('127.0.0.1', 0))

    def serve():
        conn, _ = listener.accept()
        request = b''
        while b'\r\n\r\n' not in request:
            request += conn.recv(4096)
        key = next(line.split(b': ', 1)[1] for line in request.split(b'\r\n')
                   if line.lower().startswith(b'sec-websocket-key'))
        accept = base64.b64encode(hashlib.sha1(
            key + b'258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())
        conn.sendall(b'HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n'
                     b'Connection: Upgrade\r\nSec-WebSocket-Accept: ' + accept
                     + b'\r\n\r\n' + tail)
        conn.close()
    threading.Thread(target=serve, daemon=True).start()
    ws = Client.connect(f'ws://127.0.0.1:{listener.getsockname()[1]}/')
    if expected == 'ready':
        assert ws.receive(5) == 'ready'
    else:
        assert close_code(ws) == expected
    listener.close()


def test_resume_replays_then_streams_live(live):
    app = live()
    start = app.db.event_cursor()
    app.db.upsert_channel(1, '#test', 'aa' * 16)
    app.db.mark_read('chan_1', 100)
    ws, _ = ready(app, cursor=start)
    frames = recv_until(ws, 'caught_up')
    replayed = events(frames)
    assert [e['type'] for e in replayed] == ['channel.added', 'read_marker.moved']
    assert frames[-1]['cursor'] == replayed[-1]['cursor'] == app.db.event_cursor()
    app.db.mark_read('chan_1', 200)
    live_event = recv(ws)['event']
    assert live_event['type'] == 'read_marker.moved' and live_event['data'] == {'ts': 200}
    assert live_event['cursor'] == app.db.event_cursor()
    send(ws, type='ping')
    assert recv(ws) == {'type': 'pong'}
    ws.close()


def test_no_cursor_asks_for_a_resync(live):
    app = live()
    ws, _ = ready(app)
    frames = recv_until(ws, 'caught_up')
    assert [f['type'] for f in frames] == ['resync_required', 'caught_up']
    assert frames[0]['cursor'] == frames[1]['cursor'] == app.db.event_cursor()
    ws.close()


def test_replay_and_live_have_no_gap_and_no_repeat(live):
    app = live()
    start = app.db.event_cursor()
    for i in range(30):
        app.db.mark_read(f'chan_{i}', 1)

    def writer():
        for i in range(30, 90):
            app.db.mark_read(f'chan_{i}', 1)
    ws, _ = ready(app, cursor=start)
    t = threading.Thread(target=writer)
    t.start()
    seen = []
    deadline = time.monotonic() + 15
    while len(seen) < 90 and time.monotonic() < deadline:
        frame = recv(ws)
        if frame['type'] == 'event':
            seen.append(frame['event']['id'])
    t.join()
    assert seen == [f'chan_{i}' for i in range(90)]
    ws.close()


def test_bad_token_and_junk_are_4001(live):
    app = live()
    ws = connect(app)
    send(ws, type='auth', token='junk')
    assert close_code(ws) == 4001
    ws = connect(app)
    ws.send('not json')
    assert close_code(ws) == 4001
    ws = connect(app)
    send(ws, type='resume', cursor=None)
    assert close_code(ws) == 4001


def test_auth_timeout_is_4001(live, monkeypatch):
    from app.api.v1 import ws as ws_module
    monkeypatch.setattr(ws_module, 'AUTH_TIMEOUT', 0.3)
    app = live()
    ws = connect(app)
    assert close_code(ws) == 4001


def test_browser_session_needs_csrf_and_foreign_origin_is_1008(live):
    app = live()
    sid = app.auth.create_session('127.0.0.1', 'pytest')
    cookie = {'Cookie': f'{app.auth_guard.cookie_name}={sid}'}
    ws = connect(app, headers=cookie)
    send(ws, type='auth')
    assert close_code(ws) == 4001
    ws = connect(app, headers=cookie)
    send(ws, type='auth', csrf=app.auth.csrf_token(sid))
    assert recv(ws)['role'] == 'owner'
    ws.close()
    ws = connect(app, headers={'Origin': 'https://evil.example'})
    assert close_code(ws) == 1008


def test_auth_off_needs_no_auth_frame(live):
    app = live(auth='off')
    ws = connect(app)
    assert recv(ws) == {'type': 'ready', 'role': 'owner', 'auth': 'off', 'ping_interval': 25,
                        'radio': None}
    send(ws, type='auth', token='ignored')
    send(ws, type='resume')
    assert recv_until(ws, 'caught_up')[0]['type'] == 'resync_required'
    ws.close()


def test_revoking_the_token_closes_4001(live):
    app = live()
    ws, paired = ready(app)
    recv_until(ws, 'caught_up')
    app.auth.revoke_device(paired['device_id'])
    assert close_code(ws) == 4001


def test_revoking_before_resume_closes_4001(live):
    app = live()
    paired = token(app)
    ws = connect(app)
    send(ws, type='auth', token=paired['token'])
    assert recv(ws)['type'] == 'ready'
    app.auth.revoke_device(paired['device_id'])           # no resume sent yet
    assert close_code(ws) == 4001


def test_shutdown_closes_1001(live):
    app = live()
    ws, _ = ready(app)
    recv_until(ws, 'caught_up')
    app.ws_hub.shutdown()
    assert close_code(ws) == 1001


def test_connection_limit_is_1013(live, monkeypatch):
    app = live()
    monkeypatch.setattr(connections.limiter, 'limit', 0)
    ws = connect(app)                  # the shared slot is taken only after auth
    send(ws, type='auth', token=token(app)['token'])
    assert close_code(ws) == 1013


def test_a_lagging_client_is_closed_4008(live, monkeypatch):
    app = live()
    app.ws_hub.queue_size = 3
    gate, armed = threading.Event(), threading.Event()
    real_get = WsClient.get

    def gated_get(self, timeout=1.0):
        if armed.is_set():
            gate.wait(5)
        return real_get(self, timeout)
    monkeypatch.setattr(WsClient, 'get', gated_get)
    ws, _ = ready(app)
    recv_until(ws, 'caught_up')
    armed.set()
    time.sleep(1.2)                 # the handler is now parked in the gate
    for i in range(10):
        app.db.mark_read(f'chan_{i}', 1)
    gate.set()
    assert close_code(ws) == 4008


def test_operation_frames_reach_owners_and_the_result_its_starter(live):
    app = live()
    owner_a, paired_a = ready(app)
    owner_b, _ = ready(app)
    viewer, _ = ready(app, role='viewer')
    for ws in (owner_a, owner_b, viewer):
        recv_until(ws, 'caught_up')
    ops = app.device_manager.operations
    op = ops.submit('path.trace', '01', lambda o: {'hops': 2},
                    started_by=f"device:{paired_a['device_id']}")
    ops.wait(op.id, 5)
    a = recv_until(owner_a, 'operation.result')
    assert [f.get('event') for f in a if f['type'] == 'operation'][:1] == ['operation.started']
    assert a[-1]['operation']['result'] == {'hops': 2}
    b = recv_until(owner_b, 'event')               # operation.finished from the log
    assert 'operation.result' not in [f['type'] for f in b]
    app.db.mark_read('chan_1', 5)
    frames = recv_until(viewer, 'event')
    assert [f['type'] for f in frames] == ['event']
    assert frames[0]['event']['type'] == 'read_marker.moved'
    for ws in (owner_a, owner_b, viewer):
        ws.close()


def test_plain_http_get_is_a_v1_error(live):
    app = live()
    c = app.test_client()
    paired = token(app)
    resp = c.get('/api/v1/ws', headers={'X-MC-Token': paired['token']})
    assert resp.status_code == 400 and resp.get_json()['error']['code'] == 'bad_request'


# ---------------------------------------------------------------- admission (review H2, M1, L1)

@pytest.fixture
def ws_module():
    from app.api.v1 import ws
    return ws


def test_unauthenticated_sockets_have_their_own_small_pool(live, monkeypatch, ws_module):
    app = live()
    monkeypatch.setattr(ws_module.PRE_AUTH, 'limit', 1)
    monkeypatch.setattr(connections.limiter, 'limit', 100)
    wait_until(lambda: ws_module.PRE_AUTH.count('all') == 0)     # earlier tests' sockets
    idle = connect(app)                                   # holds the one pre-auth slot
    wait_until(lambda: ws_module.PRE_AUTH.count('all') == 1)
    assert close_code(connect(app)) == 1013
    send(idle, type='auth', token=token(app)['token'])
    assert recv(idle)['type'] == 'ready'                  # slot released after auth
    second = connect(app)
    send(second, type='auth', token=token(app)['token'])
    assert recv(second)['type'] == 'ready'
    idle.close()
    second.close()


def test_pre_auth_and_total_caps_per_address(live, monkeypatch, ws_module):
    app = live()
    monkeypatch.setattr(ws_module.PRE_AUTH_PER_IP, 'limit', 1)
    ip = '127.0.0.1'
    wait_until(lambda: ws_module.PER_IP.count(ip) == 0)          # earlier tests' sockets
    idle = connect(app)
    wait_until(lambda: ws_module.PRE_AUTH_PER_IP.count(ip) == 1)
    assert close_code(connect(app)) == 1013
    idle.close()
    wait_until(lambda: ws_module.PER_IP.count(ip) == 0)
    monkeypatch.setattr(ws_module.PER_IP, 'limit', 1)
    first, _ = ready(app)
    recv_until(first, 'caught_up')
    assert close_code(connect(app)) == 1013
    first.close()


def test_viewers_get_half_the_shared_limit(live, monkeypatch):
    app = live()
    monkeypatch.setattr(connections.limiter, 'limit', 2)
    viewer, _ = ready(app, role='viewer')
    recv_until(viewer, 'caught_up')
    ws = connect(app)
    send(ws, type='auth', token=token(app, 'viewer')['token'])
    assert close_code(ws) == 1013
    owner, _ = ready(app)
    recv_until(owner, 'caught_up')
    viewer.close()
    owner.close()


def test_resume_deadline_is_1008(live, monkeypatch, ws_module):
    monkeypatch.setattr(ws_module, 'RESUME_TIMEOUT', 0.3)
    app = live()
    ws = connect(app)
    send(ws, type='auth', token=token(app)['token'])
    assert recv(ws)['type'] == 'ready'
    assert close_code(ws) == 1008


def test_a_long_replay_sends_the_client_to_sync(live, monkeypatch, ws_module):
    monkeypatch.setattr(ws_module, 'MAX_LIMIT', 2)
    monkeypatch.setattr(ws_module, 'MAX_REPLAY_PAGES', 2)
    app = live()
    start = app.db.event_cursor()
    for i in range(7):
        app.db.mark_read(f'chan_{i}', 1)
    ws, _ = ready(app, cursor=start)
    assert close_code(ws) == 4008


def test_revocation_between_auth_and_register_is_caught(live, monkeypatch):
    app = live()
    paired = token(app)
    guard = app.auth_guard
    real = guard.register_ws

    def late(key, principal, session_id, close):
        app.auth.revoke_device(paired['device_id'])       # lands before we register
        real(key, principal, session_id, close)
    monkeypatch.setattr(guard, 'register_ws', late)
    ws = connect(app)
    send(ws, type='auth', token=paired['token'])
    assert close_code(ws) == 4001


def test_send_times_out_on_a_peer_that_stops_reading(ws_module):
    import socket
    a, b = socket.socketpair()
    try:
        wrapped = ws_module._SendAll(a, 0.2)
        chunk = b'x' * 65536
        t0 = time.monotonic()
        with pytest.raises(TimeoutError):
            for _ in range(10000):
                wrapped.send(chunk)
        assert time.monotonic() - t0 < 5
    finally:
        a.close()
        b.close()


def test_notify_frames_follow_role_and_device_switch(live):
    """R17 end to end: a received message on the bus becomes a live notify
    frame for whoever may see it; a device that switched off gets none."""
    from app.events.bus import OWNER_ONLY
    app = live()
    owner, _ = ready(app)
    viewer, _ = ready(app, role='viewer')
    quiet, quiet_paired = ready(app)
    for ws in (owner, viewer, quiet):
        recv_until(ws, 'caught_up')
    c = app.test_client()
    c.environ_base['HTTP_X_MC_TOKEN'] = quiet_paired['token']
    r = c.patch('/api/v1/notifications/settings', json={'enabled': False})
    assert r.status_code == 200 and r.get_json()['settings']['enabled'] is False
    bus = app.device_manager.events
    bus.publish('new_message', {'type': 'dm', 'contact_pubkey': 'ab' * 32, 'sender': 'Rep',
                                'content': 'reply', 'id': 1, 'txt_type': 1, OWNER_ONLY: True})
    bus.publish('new_message', {'type': 'channel', 'channel_idx': 0, 'sender': 'Bob',
                                'content': 'hello', 'id': 2, 'timestamp': 1})
    o = [f for f in recv_until(owner, 'notify') + recv_until(owner, 'notify') if f['type'] == 'notify']
    assert [f['notify']['message'] for f in o] == ['dm:1', 'cm:2']
    v = [f for f in recv_until(viewer, 'notify') if f['type'] == 'notify']
    assert [f['notify']['message'] for f in v] == ['cm:2']
    with pytest.raises(AssertionError):
        recv_until(quiet, 'notify', timeout=0.5)
    for ws in (owner, viewer, quiet):
        ws.close()
