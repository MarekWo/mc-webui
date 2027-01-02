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


def test_a_refused_token_is_4001(live):
    app = live()
    for headers in (None, {'X-MC-Token': 'junk'}):
        ws = connect(app, headers=headers)
        send(ws, type='auth', token='junk')
        assert close_code(ws) == 4001


def test_a_first_frame_without_a_credential_is_1008(live):
    """4001 makes an app drop its pairing: only for a refused credential (T39)."""
    app = live()
    ws = connect(app)
    ws.send('not json')
    assert close_code(ws) == 1008
    ws = connect(app)
    send(ws, type='resume', cursor=None)
    assert close_code(ws) == 1008


@pytest.mark.parametrize('headers', [None, {'X-MC-Token': 'junk'}])
def test_auth_timeout_is_1008(live, ws_module, headers):
    app = live()
    t0 = time.monotonic()
    ws = connect(app, headers=headers)
    assert close_code(ws) == 1008
    assert time.monotonic() - t0 < ws_module.AUTH_TIMEOUT + 1.5     # strangers wait no longer


def test_auth_timeout_of_a_browser_cookie_is_1008(live, monkeypatch, ws_module):
    """The cookie alone is not enough (no CSRF value), nor is it refused."""
    monkeypatch.setattr(ws_module, 'AUTH_TIMEOUT', 0.3)
    app = live()
    sid = app.auth.create_session('127.0.0.1', 'pytest')
    ws = connect(app, headers={'Cookie': f'{app.auth_guard.cookie_name}={sid}'})
    assert close_code(ws) == 1008


def test_a_handshake_token_survives_a_late_auth_frame(live, ws_module):
    """T39: on a slow link the frame came after 3 s and the app lost its pairing."""
    app = live()
    paired = token(app)
    ws = connect(app, headers={'X-MC-Token': paired['token']})
    assert recv(ws)['type'] == 'ready'                    # not waiting for the frame
    time.sleep(ws_module.AUTH_TIMEOUT + 0.5)
    send(ws, type='auth', token=paired['token'])          # what installed apps send
    send(ws, type='resume', cursor=app.db.event_cursor())
    assert recv(ws)['type'] == 'caught_up'                # no error frame for the late one
    send(ws, type='auth', token=paired['token'])          # later still: harmless as well
    send(ws, type='ping')
    assert recv(ws) == {'type': 'pong'}
    app.auth.revoke_device(paired['device_id'])
    assert close_code(ws) == 4001


def test_a_handshake_token_does_not_excuse_a_foreign_origin(live):
    app = live()
    ws = connect(app, headers={'X-MC-Token': token(app)['token'],
                               'Origin': 'https://evil.example'})
    assert close_code(ws) == 1008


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


@pytest.mark.parametrize('in_handshake', [False, True])
def test_revocation_between_auth_and_register_is_caught(live, monkeypatch, in_handshake):
    app = live()
    paired = token(app)
    guard = app.auth_guard
    real = guard.register_ws

    def late(key, principal, session_id, close):
        app.auth.revoke_device(paired['device_id'])       # lands before we register
        real(key, principal, session_id, close)
    monkeypatch.setattr(guard, 'register_ws', late)
    ws = connect(app, headers={'X-MC-Token': paired['token']} if in_handshake else None)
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


# -- notify mode (API revision 3) ------------------------------------------------------------

def ready_notify(app, cursor=None, role='owner', paired=None, **options):
    paired = paired or token(app, role)
    ws = connect(app)
    send(ws, type='auth', token=paired['token'])
    assert recv(ws)['type'] == 'ready'
    send(ws, type='resume', cursor=cursor, mode='notify', **options)
    return ws, paired


def notifies(frames):
    return [f['notify'] for f in frames if f['type'] == 'notify']


def no_frame(ws, timeout=0.5):
    with pytest.raises(AssertionError):
        recv(ws, timeout)


def test_notify_mode_catches_up_then_sends_alerts_only(live):
    app = live()
    db = app.db
    db.upsert_channel(1, '#test', 'aa' * 16)
    start = db.event_cursor()
    missed = db.insert_channel_message(1, 'Kosu', 'missed', 1000)
    ws, _ = ready_notify(app, cursor=start)
    frames = recv_until(ws, 'caught_up')
    assert [f['type'] for f in frames] == ['notify', 'caught_up']
    alert = frames[0]['notify']
    assert (alert['message'], alert['preview'], alert['ts'], alert['radio']) == (
        f'cm:{missed}', 'missed', 1000, None)
    assert alert['cursor'] == frames[1]['cursor'] == db.event_cursor()
    assert frames[1] == {'type': 'caught_up', 'cursor': db.event_cursor(), 'mode': 'notify',
                         'ping_interval': 25,
                         'notify_settings': {'enabled': True, 'sound': True}}
    # No events, no live-only notify frames from the bus
    db.mark_read('chan_9', 1)
    app.device_manager.events.publish('new_message', {
        'type': 'channel', 'channel_idx': 1, 'sender': 'Bob', 'content': 'bus only',
        'id': 999, 'timestamp': 1})
    no_frame(ws)
    later = db.insert_channel_message(1, 'Kosu', 'live one', 1001)
    frame = recv(ws)
    assert frame['type'] == 'notify' and frame['notify']['message'] == f'cm:{later}'
    assert frame['notify']['cursor'] == db.event_cursor()
    db.mark_read('chan_10', 1)
    send(ws, type='ping')
    assert recv(ws) == {'type': 'pong', 'cursor': db.event_cursor()}
    ws.close()


def test_notify_mode_resume_from_an_alert_cursor_gives_each_alert_once(live):
    app = live()
    db = app.db
    db.upsert_channel(1, '#test', 'aa' * 16)
    start = db.event_cursor()
    ws, paired = ready_notify(app, cursor=start)
    recv_until(ws, 'caught_up')
    db.insert_channel_message(1, 'Kosu', 'first', 1000)
    first = recv(ws)['notify']
    ws.close()
    db.insert_channel_message(1, 'Kosu', 'second', 1001)
    db.insert_channel_message(1, 'Kosu', 'third', 1002)
    ws, _ = ready_notify(app, cursor=first['cursor'], paired=paired)
    frames = recv_until(ws, 'caught_up')
    assert [n['preview'] for n in notifies(frames)] == ['second', 'third']
    ws.close()


def test_notify_mode_and_the_full_stream_side_by_side(live):
    app = live()
    db = app.db
    db.upsert_channel(1, '#test', 'aa' * 16)
    full, paired = ready(app, cursor=db.event_cursor())
    recv_until(full, 'caught_up')
    quiet, _ = ready_notify(app, cursor=db.event_cursor(), paired=paired)
    recv_until(quiet, 'caught_up')
    db.mark_read('chan_1', 5)
    db.insert_channel_message(1, 'Kosu', 'hello', 1000)
    got = [recv(full), recv(full)]
    assert [f['event']['type'] for f in got] == ['read_marker.moved', 'message.added']
    assert recv(quiet)['notify']['preview'] == 'hello'
    no_frame(quiet)
    # A notify socket of the same device does not close the full stream
    send(full, type='ping')
    assert recv(full) == {'type': 'pong'}
    full.close()
    quiet.close()


def test_notify_mode_without_a_cursor_resyncs_and_replays_nothing(live):
    app = live()
    app.db.upsert_channel(1, '#test', 'aa' * 16)
    app.db.insert_channel_message(1, 'Kosu', 'old', 1000)
    ws, _ = ready_notify(app)
    frames = recv_until(ws, 'caught_up')
    assert [f['type'] for f in frames] == ['resync_required', 'caught_up']
    assert frames[0]['cursor'] == frames[1]['cursor'] == app.db.event_cursor()
    assert frames[1]['mode'] == 'notify'
    ws.close()


def test_notify_mode_follows_role_and_device_switch(live):
    app = live()
    db = app.db
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.upsert_contact('c2' * 32, 'Rpt', type=2)
    start = db.event_cursor()
    db.insert_direct_message('c2' * 32, 'in', 'cli reply', 1000, txt_type=1)
    db.insert_channel_message(1, 'Kosu', 'for all', 1001)
    owner, _ = ready_notify(app, cursor=start)
    viewer, _ = ready_notify(app, cursor=start, role='viewer')
    quiet_paired = token(app)
    c = app.test_client()
    c.environ_base['HTTP_X_MC_TOKEN'] = quiet_paired['token']
    assert c.patch('/api/v1/notifications/settings', json={'enabled': False}).status_code == 200
    quiet, _ = ready_notify(app, cursor=start, paired=quiet_paired)
    assert [n['preview'] for n in notifies(recv_until(owner, 'caught_up'))] == ['cli reply', 'for all']
    assert [n['preview'] for n in notifies(recv_until(viewer, 'caught_up'))] == ['for all']
    assert notifies(recv_until(quiet, 'caught_up')) == []
    for ws in (owner, viewer, quiet):
        ws.close()


@pytest.mark.parametrize('frame, mode, ping', [
    ({'mode': 'nope'}, None, None),
    ({'mode': ['notify']}, None, None),
    ({'ping_interval': 60}, None, None),
    ({'mode': 'notify', 'ping_interval': '60'}, 'notify', 25),
    ({'mode': 'notify', 'ping_interval': True}, 'notify', 25),
    ({'mode': 'notify', 'ping_interval': 60.5}, 'notify', 25),
])
def test_unknown_resume_options_are_ignored_as_before(live, frame, mode, ping):
    """Additive: what a revision-2 server ignored is still ignored."""
    app = live()
    paired = token(app)
    ws = connect(app)
    send(ws, type='auth', token=paired['token'])
    recv(ws)
    send(ws, type='resume', cursor=None, **frame)
    frames = recv_until(ws, 'caught_up')
    assert [f['type'] for f in frames] == ['resync_required', 'caught_up']
    assert frames[-1].get('mode') == mode and frames[-1].get('ping_interval') == ping
    ws.close()


def test_ping_interval_is_for_paired_devices_only(live):
    app = live(auth='off')
    ws = connect(app)
    assert recv(ws)['type'] == 'ready'
    send(ws, type='resume', cursor=None, mode='notify', ping_interval=200)
    assert recv_until(ws, 'caught_up')[-1]['ping_interval'] == 25
    ws.close()


def test_far_behind_gets_a_progress_cursor_then_4008(live, monkeypatch, ws_module):
    from app.services import notify_backlog
    monkeypatch.setattr(ws_module, 'MAX_NOTIFY_PAGES', 2)
    monkeypatch.setattr(ws_module, 'NOTIFY_PAGE', 1)
    app = live()
    db = app.db
    db.upsert_channel(1, '#test', 'aa' * 16)
    start = db.event_cursor()
    ids = [db.insert_channel_message(1, 'Kosu', f'm{i}', 1000 + i) for i in range(4)]
    ws, paired = ready_notify(app, cursor=start)
    frames = []
    code = None
    try:
        while True:
            frames.append(recv(ws))
    except simple_websocket.ConnectionClosed as e:
        code = int(e.reason)
    except AssertionError:
        code = close_code(ws)
    got = [f['notify']['message'] for f in frames if f['type'] == 'notify']
    assert got == [f'cm:{ids[0]}', f'cm:{ids[1]}']
    assert frames[-1] == {'type': 'progress', 'cursor': frames[-2]['notify']['cursor']}
    assert code == 4008
    assert notify_backlog.MAX_LIMIT >= 1
    ws, _ = ready_notify(app, cursor=frames[-1]['cursor'], paired=paired)
    rest = recv_until(ws, 'caught_up')
    assert [n['message'] for n in notifies(rest)] == [f'cm:{ids[2]}', f'cm:{ids[3]}']
    ws.close()


@pytest.mark.parametrize('asked, given', [(1, 25), (25, 25), (120, 120), (10_000, 300),
                                          (-5, 25)])
def test_notify_ping_interval_is_clamped(live, asked, given):
    app = live()
    ws, _ = ready_notify(app, ping_interval=asked)
    assert recv_until(ws, 'caught_up')[-1]['ping_interval'] == given
    ws.close()


def test_a_new_notify_socket_of_the_device_replaces_the_old_one(live):
    app = live()
    first, paired = ready_notify(app)
    recv_until(first, 'caught_up')
    full, _ = ready(app, paired=paired)
    recv_until(full, 'caught_up')
    second, _ = ready_notify(app, paired=paired)
    recv_until(second, 'caught_up')
    assert close_code(first) == 4010
    for ws in (full, second):
        send(ws, type='ping')
        assert recv(ws)['type'] == 'pong'
        ws.close()


class PingCounter(Client):
    """Records when protocol pings arrive (simple_websocket answers them itself)."""

    def __init__(self, *args, **kwargs):
        self.pings = []
        super().__init__(*args, **kwargs)

    def _handle_events(self):
        import wsproto.events
        original = self.ws.events

        def events():
            for event in original():
                if isinstance(event, wsproto.events.Ping):
                    self.pings.append(time.monotonic())
                yield event
        self.ws.events = events
        try:
            return super()._handle_events()
        finally:
            del self.ws.events


def test_the_asked_ping_interval_reaches_the_protocol_pings(live, monkeypatch, ws_module):
    """Pins simple-websocket 1.1.0: its reader thread reads ping_interval
    again after each ping, so setting it after resume works from then on."""
    monkeypatch.setitem(ws_module.SERVER_OPTIONS, 'ping_interval', 1)
    monkeypatch.setattr(ws_module, 'PING_INTERVAL', 1)
    app = live()
    paired = token(app)
    runs = {}
    for name, options in (('default', {}), ('asked', {'ping_interval': 2})):
        ws = PingCounter.connect(app.ws_url)
        send(ws, type='auth', token=paired['token'])
        recv(ws)
        send(ws, type='resume', cursor=None, mode='notify', **options)
        assert recv_until(ws, 'caught_up')[-1]['ping_interval'] == (options.get('ping_interval') or 1)
        t0 = time.monotonic()
        while time.monotonic() - t0 < 5.5:
            ws.receive(0.2)
        runs[name] = [b - a for a, b in zip(ws.pings, ws.pings[1:])]
        ws.close()
    assert len(runs['default']) >= 3 and max(runs['default']) < 1.6
    assert 1 <= len(runs['asked']) <= 2 and min(runs['asked']) > 1.6


# -- revision 5: the device switch and read markers in notify mode ---------------------------

def _device_client(app, paired):
    c = app.test_client()
    c.environ_base['HTTP_X_MC_TOKEN'] = paired['token']
    return c


def test_caught_up_says_the_device_switch_and_a_change_is_sent(live):
    app = live()
    paired = token(app)
    phone = _device_client(app, paired)
    assert phone.patch('/api/v1/notifications/settings', json={'enabled': False}).status_code == 200
    ws, _ = ready_notify(app, cursor=app.db.event_cursor(), paired=paired)
    full, _ = ready(app, cursor=app.db.event_cursor(), paired=paired)
    recv_until(full, 'caught_up')
    assert recv_until(ws, 'caught_up')[-1]['notify_settings'] == {'enabled': False, 'sound': True}
    assert phone.patch('/api/v1/notifications/settings', json={'enabled': True}).status_code == 200
    assert recv(ws) == {'type': 'notify_settings',
                        'notify_settings': {'enabled': True, 'sound': True}}
    # The same value again is no change; the owner's device page changes it too
    assert phone.patch('/api/v1/notifications/settings', json={'enabled': True}).status_code == 200
    no_frame(ws)
    owner = _device_client(app, token(app))
    assert owner.patch(f"/api/v1/auth/devices/{paired['device_id']}",
                       json={'notify_sound': False}).status_code == 200
    assert recv(ws)['notify_settings'] == {'enabled': True, 'sound': False}
    # The full stream of the same device gets no such frame
    send(full, type='ping')
    assert recv(full) == {'type': 'pong'}
    for s in (ws, full):
        s.close()


def test_a_client_without_device_switches_is_always_on(live):
    app = live(auth='off')
    ws = connect(app)
    assert recv(ws)['type'] == 'ready'
    send(ws, type='resume', cursor=None, mode='notify')
    assert recv_until(ws, 'caught_up')[-1]['notify_settings'] == {'enabled': True, 'sound': True}
    ws.close()


def test_read_markers_only_when_asked(live):
    app = live()
    db = app.db
    db.upsert_channel(1, '#test', 'aa' * 16)
    ws, _ = ready_notify(app, cursor=db.event_cursor())
    assert 'read_markers' not in recv_until(ws, 'caught_up')[-1]
    db.mark_read('chan_1', 5)
    no_frame(ws)
    ws.close()
    full, _ = ready(app, cursor=db.event_cursor())
    full.close()
    # read_markers outside notify mode, or not true: ignored
    for options in ({'read_markers': 'yes'}, {'read_markers': 1}):
        ws, _ = ready_notify(app, cursor=db.event_cursor(), **options)
        assert 'read_markers' not in recv_until(ws, 'caught_up')[-1]
        ws.close()


def test_read_markers_catch_up_and_live_in_log_order_once(live):
    app = live()
    db = app.db
    db.upsert_channel(1, '#test', 'aa' * 16)
    start = db.event_cursor()
    db.insert_channel_message(1, 'Kosu', 'first', 1000)
    db.mark_read('chan_1', 1000)             # read elsewhere: no alert for it
    db.insert_channel_message(1, 'Kosu', 'second', 1001)
    ws, paired = ready_notify(app, cursor=start, read_markers=True)
    frames = recv_until(ws, 'caught_up')
    assert [f['type'] for f in frames] == ['read', 'notify', 'caught_up']
    read, alert, caught_up = frames
    assert caught_up['read_markers'] is True
    assert (read['conversation'], read['ts']) == (alert['notify']['conversation'], 1000)
    assert read['cursor'] < alert['notify']['cursor'] == caught_up['cursor']
    # Live: a marker moved by any client, each with its cursor
    db.mark_read('chan_1', 1001)
    live_read = recv(ws)
    assert live_read == {'type': 'read', 'conversation': read['conversation'], 'ts': 1001,
                         'cursor': db.event_cursor()}
    db.insert_channel_message(1, 'Kosu', 'third', 1002)
    assert recv(ws)['notify']['preview'] == 'third'
    send(ws, type='ping')
    assert recv(ws) == {'type': 'pong', 'cursor': db.event_cursor()}
    ws.close()
    # Resume from the last cursor: nothing again, and 'third', read while
    # away, comes as the read marker that clears it
    db.mark_read('chan_1', 1002)
    ws, _ = ready_notify(app, cursor=live_read['cursor'], paired=paired, read_markers=True)
    frames = recv_until(ws, 'caught_up')
    assert [f['type'] for f in frames] == ['read', 'caught_up']
    assert frames[0]['ts'] == 1002
    ws.close()


def test_read_markers_reach_viewers_only_where_they_may_read(live):
    app = live()
    db = app.db
    chat, rpt = 'c1' * 32, 'c2' * 32
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.upsert_contact(chat, 'Anna', type=1)
    db.upsert_contact(rpt, 'Rpt', type=2)
    db.insert_direct_message(chat, 'in', 'hi', 1000)
    db.insert_direct_message(rpt, 'in', 'cli', 1000, txt_type=1)
    start = db.event_cursor()
    db.mark_read(f'dm_pk_{rpt}', 1000)
    db.mark_read(f'dm_pk_{chat}', 1000)
    db.mark_read('chan_1', 7)
    owner, _ = ready_notify(app, cursor=start, read_markers=True)
    viewer, _ = ready_notify(app, cursor=start, role='viewer', read_markers=True)
    seen = {}
    for name, ws in (('owner', owner), ('viewer', viewer)):
        seen[name] = [f['conversation'] for f in recv_until(ws, 'caught_up') if f['type'] == 'read']
    assert seen['owner'][:2] == [f'd:{rpt}', f'd:{chat}'] and len(seen['owner']) == 3
    assert seen['viewer'] == seen['owner'][1:]
    db.mark_read(f'dm_pk_{rpt}', 1001)
    db.mark_read(f'dm_pk_{chat}', 1001)
    assert recv(owner)['conversation'] == f'd:{rpt}'
    assert recv(owner)['conversation'] == f'd:{chat}'
    assert recv(viewer)['conversation'] == f'd:{chat}'
    no_frame(viewer)
    for ws in (owner, viewer):
        ws.close()
