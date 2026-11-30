"""
What one Socket.IO client may make the server keep (app/web/sockets.py, app/web/socket_manager.py).

Runs a real Flask-SocketIO server on Werkzeug and talks to it over raw sockets.
Who may open one at all, and the same limits on the app: tests/test_web_gate.py.

Run: python -m pytest tests/test_socket_limits.py -v
"""

import base64
import os
import socket
import struct
import threading
import time

import pytest
from flask import Flask
from flask_socketio import SocketIO
from socketio import packet
from werkzeug.serving import make_server

from app.web import sockets
from app.web.socket_manager import SOCKETIO_OPTIONS, TextPacket
from app.web.sockets import MAX_MESSAGE_BYTES

PART = b'a' * 8192


@pytest.fixture
def server():
    app = Flask(__name__)
    socketio = SocketIO(async_mode='threading')
    socketio.init_app(app, cors_allowed_origins='*', async_mode='threading',
                      ping_interval=1, **SOCKETIO_OPTIONS)
    sockets.bound_engineio(socketio.server.eio)
    received = []
    socketio.on_event('connect', lambda *a: None, namespace='/chat')
    socketio.on_event('hello', received.append, namespace='/chat')
    httpd = make_server('127.0.0.1', 0, app, threaded=True)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    socketio.port, socketio.received = httpd.server_port, received
    yield socketio
    httpd.shutdown()
    thread.join()


def connect(server):
    sock = socket.create_connection(('127.0.0.1', server.port), timeout=5)
    sock.sendall(b'GET /socket.io/?EIO=4&transport=websocket HTTP/1.1\r\nHost: localhost\r\n'
                 b'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                 b'Sec-WebSocket-Key: ' + base64.b64encode(os.urandom(16)) + b'\r\n\r\n')
    assert b' 101 ' in sock.recv(4096)
    return sock


def send(sock, opcode, data, fin=True):
    head = bytes([(0x80 if fin else 0) | opcode])
    if len(data) < 126:
        head += bytes([0x80 | len(data)])
    else:
        head += bytes([0x80 | 126]) + struct.pack('>H', len(data))
    sock.sendall(head + b'\0\0\0\0' + data)     # an all-zero mask


def join_chat(sock):
    send(sock, 1, b'40/chat,')
    wait_for(sock, b'40/chat,')


def wait_for(sock, text, timeout=5):
    seen, end = b'', time.time() + timeout
    while time.time() < end:
        data = sock.recv(4096)
        if not data:
            break
        seen += data
        if text in seen:
            return True
    raise AssertionError(f'{text!r} not in {seen!r}')


def sent_until_closed(write, limit):
    """Bytes the server took before it closed the connection, up to `limit`."""
    sent = 0
    try:
        while sent < limit:
            write(sent)
            sent += len(PART)
            time.sleep(0.002)
    except OSError:
        pass
    return sent


def test_an_ordinary_event_arrives(server):
    sock = connect(server)
    join_chat(sock)
    send(sock, 1, b'42/chat,["hello","' + b'x' * 1000 + b'"]')
    end = time.time() + 5
    while not server.received and time.time() < end:
        time.sleep(0.02)
    assert server.received == ['x' * 1000]
    sock.close()


def test_an_unfinished_message_is_cut_off(server):
    sock = connect(server)
    sent = sent_until_closed(
        lambda n: send(sock, 0 if n else 1, PART, fin=False), limit=100 * MAX_MESSAGE_BYTES)
    assert sent < 50 * MAX_MESSAGE_BYTES
    sock.close()


def test_an_unfinished_frame_is_cut_off(server):
    sock = connect(server)
    sock.sendall(b'\x81\xff' + struct.pack('>Q', 10 ** 9) + b'\0\0\0\0')
    sent = sent_until_closed(lambda n: sock.sendall(PART), limit=100 * MAX_MESSAGE_BYTES)
    assert sent < 50 * MAX_MESSAGE_BYTES
    sock.close()


def test_a_cut_off_client_leaves_no_thread_behind(server):
    before = threading.active_count()
    for _ in range(5):
        sock = connect(server)
        sent_until_closed(lambda n: send(sock, 0 if n else 1, PART, fin=False),
                          limit=100 * MAX_MESSAGE_BYTES)
        sock.close()
    end = time.time() + 10
    while threading.active_count() > before + 2 and time.time() < end:
        time.sleep(0.1)
    # two for Engine.IO itself: its service task starts with the first client.
    # (Each client's ping task also outlives it, by ping_interval.)
    assert threading.active_count() <= before + 2


def test_binary_attachments_are_not_kept(server):
    sock = connect(server)
    join_chat(sock)
    send(sock, 1, b'459999999999-/chat,["hello",{"_placeholder":true,"num":0}]')
    for _ in range(20):
        try:
            send(sock, 2, PART)
        except OSError:
            break
    time.sleep(0.5)
    assert server.server._binary_packet == {}
    assert server.received == []
    sock.close()


@pytest.mark.parametrize('encoded', [
    '451-/chat,["x",{"_placeholder":true,"num":0}]'[1:],   # binary event
    '61-/chat,1[{"_placeholder":true,"num":0}]',           # binary ack
    '2/chat,{"not":"a list"}',
    '2/chat,[]',
    '2/chat,[1]',
    '9', 'nonsense', '', '2[',
])
def test_what_is_no_text_packet_becomes_a_disconnect(encoded):
    assert TextPacket(encoded_packet=encoded).packet_type == packet.DISCONNECT


def test_text_packets_are_unchanged():
    p = TextPacket(encoded_packet='2/console,7["send_command",{"command":"help"}]')
    assert (p.packet_type, p.namespace, p.id, p.data) == (
        packet.EVENT, '/console', 7, ['send_command', {'command': 'help'}])
    assert TextPacket(packet_type=packet.EVENT, data=['a', 1], namespace='/chat').encode() == '2/chat,["a",1]'


def test_a_message_at_the_limit_arrives_and_one_above_does_not(server):
    sock = connect(server)
    join_chat(sock)
    head, tail = b'42/chat,["hello","', b'"]'
    room = MAX_MESSAGE_BYTES - len(head) - len(tail)
    data = head + b'x' * room + tail
    sock.sendall(b'\x81\xff' + struct.pack('>Q', len(data)) + b'\0\0\0\0' + data)
    end = time.time() + 5
    while not server.received and time.time() < end:
        time.sleep(0.02)
    assert [len(m) for m in server.received] == [room]
    data += b' '
    try:
        sock.sendall(b'\x81\xff' + struct.pack('>Q', len(data)) + b'\0\0\0\0' + data)
        while sock.recv(4096):
            pass
    except OSError:
        pass
    assert len(server.received) == 1
    sock.close()


def test_the_app_uses_the_limits(make_app):
    make_app()
    from app.main import socketio
    server = socketio.server
    assert server.eio.max_http_buffer_size == MAX_MESSAGE_BYTES == 64 * 1024
    assert server.packet_class is TextPacket
    assert server.eio._async['websocket'] is sockets.EngineIoWebSocket


def test_the_v1_stream_has_a_smaller_limit_of_its_own(make_app):
    pytest.importorskip('meshcore')
    from app.api.v1 import ws
    assert make_app().config['SOCK_SERVER_OPTIONS']['max_message_size'] == ws.MAX_MESSAGE == 4096
    assert ws.MAX_MESSAGE * sockets.MAX_UNREAD <= sockets.MAX_UNREAD_BYTES
