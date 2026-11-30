"""app/web/worker.py under a real gunicorn with two threads: an unfinished
request holds none of them."""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytest.importorskip('fcntl', reason='gunicorn needs a Unix system')
pytest.importorskip('gunicorn')

ROOT = Path(__file__).resolve().parents[1]

CONF = """
import sys
sys.path.insert(0, {root!r})
from app.web import worker
worker.REQUEST_SECONDS = 2.0
worker.MAX_PENDING = 20
worker_class = 'app.web.worker.Worker'
bind = '127.0.0.1:{port}'
workers, threads, keepalive = 1, 2, 2
limit_request_line = 0
"""

APP = """
def app(environ, start_response):
    n = int(environ.get('CONTENT_LENGTH') or 0)
    body = environ['wsgi.input'].read(n) if environ['PATH_INFO'] == '/read' else b''
    out = ('%d %s' % (len(body), environ['PATH_INFO'])).encode()
    start_response('200 OK', [('Content-Length', str(len(out)))])
    return [out]
"""


@pytest.fixture(scope='module')
def port(tmp_path_factory):
    where = tmp_path_factory.mktemp('gunicorn')
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    (where / 'conf.py').write_text(CONF.format(root=str(ROOT), port=port))
    (where / 'tiny.py').write_text(APP)
    proc = subprocess.Popen([sys.executable, '-m', 'gunicorn', '-c', str(where / 'conf.py'), 'tiny:app'],
                            cwd=where, env=dict(os.environ, PYTHONPATH=str(ROOT)),
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 15
    while True:
        try:
            socket.create_connection(('127.0.0.1', port), 1).close()
            break
        except OSError:
            assert time.monotonic() < deadline and proc.poll() is None
            time.sleep(0.05)
    yield port
    proc.terminate()
    proc.wait(10)


def conn(port, data=b''):
    s = socket.create_connection(('127.0.0.1', port), 3)
    if data:
        s.sendall(data)
    return s


def answer(s, timeout=3):
    """The status line and body, of one response with a Content-Length."""
    s.settimeout(timeout)
    data = b''
    while b'\r\n\r\n' not in data:
        chunk = s.recv(4096)
        if not chunk:
            return data
        data += chunk
    head, body = data.split(b'\r\n\r\n', 1)
    if head.startswith(b'HTTP/1.1 100'):
        return head
    length = int(head.lower().split(b'content-length: ')[1].split(b'\r\n')[0])
    while len(body) < length:
        body += s.recv(4096)
    return head.split(b'\r\n')[0] + b' | ' + body


def get(port, path=b'/', timeout=3):
    s = conn(port, b'GET ' + path + b' HTTP/1.1\r\nHost: x\r\n\r\n')
    try:
        return answer(s, timeout)
    finally:
        s.close()


def closed_within(s, seconds):
    s.settimeout(seconds)
    try:
        return s.recv(4096) == b''
    except ConnectionResetError:
        return True
    except socket.timeout:
        return False


OK = b'HTTP/1.1 200 OK | 0 /'

UNFINISHED = {
    'silent': b'',
    'headers': b'GET / HTTP/1.1\r\nHost: x\r\nX-A: ',
    'body': b'POST /read HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\n\r\nabc',
    'expect': b'POST /read HTTP/1.1\r\nHost: x\r\nContent-Length: 1000\r\nExpect: 100-continue\r\n\r\n',
}


@pytest.mark.parametrize('kind', sorted(UNFINISHED))
def test_unfinished_requests_hold_no_thread_and_end(port, kind):
    held = [conn(port, UNFINISHED[kind]) for _ in range(6)]         # three times the threads
    time.sleep(0.2)
    assert get(port) == OK
    time.sleep(2.8)
    for s in held:
        if kind == 'expect':
            assert answer(s).startswith(b'HTTP/1.1 100')
        assert closed_within(s, 1)
        s.close()


def test_a_dripped_request_ends_too(port):
    s = conn(port, UNFINISHED['headers'])
    start, ended = time.monotonic(), None
    while time.monotonic() - start < 6:
        try:
            s.sendall(b'a')
            s.setblocking(False)
            if s.recv(10) == b'':
                ended = time.monotonic() - start
        except BlockingIOError:
            pass
        except OSError:
            ended = time.monotonic() - start
        s.setblocking(True)
        if ended:
            break
        time.sleep(0.2)
    assert ended and ended < 4


def test_more_silent_connections_than_allowed_push_out_the_oldest(port):
    held = [conn(port) for _ in range(40)]
    time.sleep(0.3)
    assert get(port) == OK
    assert closed_within(held[0], 0.5)
    assert not closed_within(held[-1], 0.2)
    for s in held:
        s.close()


def test_a_request_in_pieces_and_keep_alive(port):
    s = conn(port)
    for _ in range(2):
        for piece in (b'POST /read HT', b'TP/1.1\r\nHost: x\r\nContent-Le', b'ngth: 6\r\n\r', b'\nab', b'cdef'):
            s.sendall(piece)
            time.sleep(0.03)
        assert answer(s) == b'HTTP/1.1 200 OK | 6 /read'
    assert closed_within(s, 4)                                      # idle: keepalive
    s.close()


def test_expect_continue(port):
    s = conn(port, UNFINISHED['expect'])
    assert answer(s).startswith(b'HTTP/1.1 100')
    s.sendall(b'a' * 1000)
    got = b''
    while b'1000 /read' not in got:             # gunicorn repeats the 100 first
        chunk = s.recv(4096)
        assert chunk, got
        got += chunk
    assert b'HTTP/1.1 200 OK' in got
    s.close()


def test_a_large_body_is_read_by_the_app(port):
    n = 200 * 1024
    s = conn(port, b'POST /read HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n' % n + b'a' * n)
    assert answer(s) == b'HTTP/1.1 200 OK | %d /read' % n
    assert closed_within(s, 1)                  # not read by the loop: closed after the answer
    s.close()


@pytest.mark.parametrize('tail', [b'Content-Length: 900000\r\n\r\nabc',
                                  b'Transfer-Encoding: chunked\r\n\r\n3\r\nabc\r\n'])
def test_a_body_nobody_reads_holds_no_thread_afterwards(port, tail):
    held = []
    for _ in range(6):
        s = conn(port, b'POST / HTTP/1.1\r\nHost: x\r\n' + tail)
        assert answer(s) == OK
        try:
            s.sendall(b'x')
        except OSError:
            pass
        held.append(s)
    time.sleep(0.2)
    assert get(port) == OK
    for s in held:
        s.close()


def test_a_second_request_hidden_behind_the_first_is_not_waited_for(port):
    first = b'GET / HTTP/1.1\r\nHost: x\r\n\r\n'
    held = [conn(port, first + UNFINISHED['body']) for _ in range(6)]
    for s in held:
        assert answer(s) == OK
        assert closed_within(s, 1)
        s.close()
    assert get(port) == OK


def test_oversized_heads_are_refused(port):
    s = conn(port, b'GET / HTTP/1.1\r\nX: ' + b'a' * 70000)
    assert answer(s).startswith(b'HTTP/1.1 431')
    s.close()


def test_garbage_does_not_stop_the_worker(port):
    for junk in (b'\r\n\r\n', b'\0' * 100 + b'\r\n\r\n', b'\x16\x03\x01\r\n\r\n',
                 b'GET / HTTP/1.1\r\nContent-Length: -5\r\n\r\n',
                 b'GET / HTTP/1.1\r\nContent-Length: 5\r\nContent-Length: 7\r\n\r\n'):
        conn(port, junk).close()
    assert get(port) == OK


def test_a_long_request_line_is_served_up_to_the_head_limit(port):
    """GET update polls of 2.x pages: 30 000 bytes worked there."""
    assert get(port, b'/?last_seen=' + b'x' * 30000).startswith(b'HTTP/1.1 200')
    big = conn(port, b'GET /?' + b'x' * 70000)
    assert answer(big).startswith(b'HTTP/1.1 431')
    big.close()
