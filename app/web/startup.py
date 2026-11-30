"""Answers while the database is being upgraded, before the app exists.

The first 3.0 start may back up and migrate for minutes inside create_app().
gunicorn already listens, but the only worker is busy: Docker would call the
container unhealthy and the watchdog would restart it in the middle of the
upgrade. A thread of the worker answers meanwhile, and only while
app/storage/progress.py reports work: ``/health`` and ``/health/strict`` 200,
everything else 503. A start that hangs elsewhere stays unanswered.

One thread, non-blocking sockets, at most MAX_CONNS connections (the oldest
gives way) of CONN_SECONDS each: a silent client cannot hold it.
"""

import json
import selectors
import threading
import time
from collections import OrderedDict

from app.storage import progress

POLL_SECONDS = 0.2
CONN_SECONDS = 5.0
MAX_CONNS = 64
MAX_HEAD = 8192
DRAIN_SECONDS = 0.5               # for connections accepted just before the end

PAGE = b"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="10"><title>mc-webui</title></head>
<body style="font-family:sans-serif;margin:2em">
<h1>mc-webui is upgrading its database</h1>
<p>This can take several minutes on a slow disk. Do not restart it;
this page reloads by itself.</p></body></html>
"""


def response(head: bytes, what: str) -> bytes:
    parts = head.split(b'\r\n', 1)[0].split(b' ')
    path = parts[1].split(b'?', 1)[0] if len(parts) > 1 else b''
    if path == b'/health':
        status, ctype, body = '200 OK', 'text/plain', b'OK (' + what.encode() + b')'
    elif path == b'/health/strict':
        status, ctype = '200 OK', 'application/json'
        body = json.dumps({'status': 'ok', 'reason': 'database_upgrade'}).encode()
    elif path.startswith((b'/api/', b'/socket.io')):
        status, ctype = '503 Service Unavailable', 'application/json'
        body = json.dumps({'error': {'code': 'upgrading', 'message': 'the database is being upgraded'}}
                          if path == b'/api/v1' or path.startswith(b'/api/v1/')
                          else {'success': False, 'error': 'upgrading'}).encode()
    else:
        status, ctype, body = '503 Service Unavailable', 'text/html; charset=utf-8', PAGE
    lines = [f'HTTP/1.1 {status}', f'Content-Type: {ctype}', f'Content-Length: {len(body)}',
             'Cache-Control: no-store', 'Connection: close']
    if status.startswith('503'):
        lines.append('Retry-After: 10')
    out = '\r\n'.join(lines).encode() + b'\r\n\r\n'
    return out if parts[0] == b'HEAD' else out + body


class StartupResponder:
    """``with StartupResponder(listeners): load the app``."""

    def __init__(self, listeners):
        self.listeners = list(listeners)     # non-blocking, as gunicorn binds them
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name='startup-health', daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(2)

    def _run(self):
        while not self._stop.wait(POLL_SECONDS):
            if progress.current() is not None:
                self._serve()

    def _serve(self):
        conns = OrderedDict()                # socket -> [bytes read, deadline]
        sel = selectors.DefaultSelector()

        def drop(sock):
            conns.pop(sock, None)
            try:
                sel.unregister(sock)
            except (KeyError, ValueError, OSError):
                pass
            sock.close()

        try:
            for listener in self.listeners:
                sel.register(listener, selectors.EVENT_READ, True)
            end = None
            while True:
                what = progress.current()
                if end is None and (what is None or self._stop.is_set()):
                    end = time.monotonic() + DRAIN_SECONDS
                    for listener in self.listeners:      # the app's from here on
                        sel.unregister(listener)
                if end is not None and (not conns or time.monotonic() >= end):
                    break
                for key, _ in sel.select(POLL_SECONDS):
                    if key.data:
                        try:
                            sock = key.fileobj.accept()[0]
                        except OSError:
                            continue
                        sock.setblocking(False)
                        while len(conns) >= MAX_CONNS:
                            drop(next(iter(conns)))
                        conns[sock] = [b'', time.monotonic() + CONN_SECONDS]
                        sel.register(sock, selectors.EVENT_READ, False)
                    elif key.fileobj in conns:
                        self._read(key.fileobj, conns, drop, what or 'starting')
                now = time.monotonic()
                for sock in [s for s, (_, until) in conns.items() if now >= until]:
                    drop(sock)
        finally:
            for sock in list(conns):
                drop(sock)
            sel.close()

    @staticmethod
    def _read(sock, conns, drop, what):
        try:
            data = sock.recv(4096)
            if data:
                head = conns[sock][0] = conns[sock][0] + data
                if b'\r\n\r\n' not in head and len(head) < MAX_HEAD:
                    return
                sock.sendall(response(head, what))    # fits the socket buffer
        except (BlockingIOError, InterruptedError):
            return
        except OSError:
            pass
        drop(sock)
