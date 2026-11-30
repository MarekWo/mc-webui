"""gunicorn gthread worker that gives a thread only to a request it has read.

gunicorn's own gthread hands a connection to a thread at its first byte, and
that thread then waits for the rest with no time limit: as many unfinished
requests as there are threads stop the server. A connection that sends nothing
is never closed either, and at ``worker_connections`` the worker stops polling.

Here the main loop reads, without blocking, the request head and a body of up
to PREREAD_BODY bytes; only then does a thread get the request. A connection
has REQUEST_SECONDS for that. When too many connections wait, the one waiting
longest is closed, so a flood of silent connections pushes out itself, not a
client that sends its request at once. A dispatched connection has a socket
timeout, and is closed after the answer when part of its body was not read.
Pipelined requests are not supported (no browser or proxy sends them): the
connection is closed after the first answer.

Written against gunicorn 23.0.0 (pinned); plain HTTP only (a proxy does TLS).
"""

import errno
import selectors
import time
from collections import OrderedDict
from concurrent import futures
from functools import partial

from gunicorn import http
from gunicorn.workers.gthread import TConn, ThreadWorker

from app.web.connections import PREREAD_BODY
from app.web.startup import StartupResponder

REQUEST_SECONDS = 20.0           # head and pre-read body must arrive within this
IO_SECONDS = 120.0               # one blocking read or write of a dispatched request
MAX_HEAD = 64 * 1024
MAX_PENDING = 512                # connections waiting for a (complete) request
MAX_BUFFERED = 16 * 1024 * 1024  # bytes held for them in all
MAX_QUEUED = 256                 # complete requests waiting for a thread
MIN_FILES = 4096                 # open-file limit asked for (512 + 192 + 256 sockets, SQLite)

WAIT, READY = 'wait', 'ready'


def _headers(head: bytes):
    for line in head.split(b'\r\n')[1:]:
        name, _, value = line.partition(b':')
        yield name.strip().lower(), value.strip().lower()


class Conn(TConn):
    def __init__(self, *args):
        super().__init__(*args)
        self.buf = bytearray()
        self.deadline = 0.0
        self.whole = True           # the request was read completely
        self._scanned = 0
        self._need = None           # bytes of head + pre-read body, once known

    def init(self):
        self.initialized = True
        self.sock.settimeout(IO_SECONDS)
        if self.parser is None:
            self.parser = http.RequestParser(self.cfg, self.sock, self.client)
        self.parser.unreader.unread(bytes(self.buf))
        self.buf = bytearray()
        self._scanned, self._need = 0, None

    def assess(self):
        """WAIT, READY or an HTTP status to refuse with."""
        if self._need is None:
            end = self.buf.find(b'\r\n\r\n', max(0, self._scanned - 3))
            self._scanned = len(self.buf)
            if end < 0:
                return WAIT if len(self.buf) <= MAX_HEAD else '431 Request Header Fields Too Large'
            self._plan(bytes(self.buf[:end]), end + 4)
        return READY if len(self.buf) >= self._need else WAIT

    def _plan(self, head: bytes, head_len: int):
        """How much to wait for. Anything unusual goes to gunicorn's own,
        strict parser at once, as a request not read completely."""
        self._need, self.whole = head_len, True
        length, seen, expects = 0, False, False
        for name, value in _headers(head):
            if name == b'transfer-encoding':
                self.whole = False
            elif name == b'content-length':
                if seen or not value.isdigit() or len(value) > 15:
                    self.whole = False
                else:
                    length, seen = int(value), True
            elif name == b'expect':
                expects = value == b'100-continue'
        if length > PREREAD_BODY:
            self.whole = False
        if not self.whole:
            return
        self._need += length
        if expects and len(self.buf) < self._need:
            try:
                self.sock.send(b'HTTP/1.1 100 Continue\r\n\r\n')
            except OSError:
                pass

    def unread_rest(self) -> bool:
        """After the answer to a completely read request: is there more?"""
        body = self.parser.mesg.body
        while body.read(8192):
            pass
        return bool(self.parser.unreader.buf.getvalue())


class Worker(ThreadWorker):

    def init_process(self):
        self.pending = OrderedDict()        # Conn -> None, longest waiting first
        self._buffered = 0
        self._next_expiry = 0.0
        self._raise_file_limit()
        super().init_process()

    def load_wsgi(self):
        # create_app() may upgrade a database for minutes
        with StartupResponder(self.sockets):
            super().load_wsgi()

    def _raise_file_limit(self):
        try:
            import resource
            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            want = MIN_FILES if hard == resource.RLIM_INFINITY else min(MIN_FILES, hard)
            if soft != resource.RLIM_INFINITY and soft < want:
                resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
        except (ImportError, ValueError, OSError) as e:
            self.log.warning("open-file limit not raised: %s", e)

    # ------------------------------------------------------------ waiting connections

    def _watch(self, conn, seconds):
        with self._lock:
            conn.deadline = time.monotonic() + seconds
            self.poller.register(conn.sock, selectors.EVENT_READ,
                                 partial(self.on_client_socket_readable, conn))
            self.pending[conn] = None

    def _unwatch(self, conn):
        """Under the lock; False when somebody else took it already."""
        if conn not in self.pending:
            return False
        del self.pending[conn]
        self._buffered -= len(conn.buf)
        try:
            self.poller.unregister(conn.sock)
        except (KeyError, ValueError, OSError):
            pass
        return True

    def _close(self, conn):
        with self._lock:
            self.nr_conns -= 1
        conn.close()

    def _evict_longest_waiting(self):
        with self._lock:
            conn = next(iter(self.pending), None)
            if conn is not None and self._unwatch(conn):
                self._close(conn)
                return True
        return False

    def _evict_largest(self):
        with self._lock:
            conn = max(self.pending, key=lambda c: len(c.buf), default=None)
            if conn is not None and self._unwatch(conn):
                self._close(conn)
                return True
        return False

    def _refuse(self, conn, status):
        try:
            conn.sock.setblocking(False)
            conn.sock.send(('HTTP/1.1 %s\r\nConnection: close\r\nContent-Length: 0\r\n\r\n'
                            % status).encode())
        except OSError:
            pass
        self._close(conn)

    def accept(self, server, listener):
        try:
            sock, client = listener.accept()
        except OSError as e:
            if e.errno in (errno.EMFILE, errno.ENFILE):
                self._evict_longest_waiting()       # never die of a full file table
                time.sleep(0.01)
            elif e.errno not in (errno.EAGAIN, errno.ECONNABORTED, errno.EWOULDBLOCK):
                raise
            return
        conn = Conn(self.cfg, sock, client, server)
        with self._lock:
            self.nr_conns += 1
        while len(self.pending) >= MAX_PENDING and self._evict_longest_waiting():
            pass
        self._watch(conn, REQUEST_SECONDS)

    def on_client_socket_readable(self, conn, client):
        with self._lock:
            if conn not in self.pending:
                return
            try:
                data = conn.sock.recv(65536)
            except (BlockingIOError, InterruptedError):
                return
            except OSError:
                data = b''
            if not data:
                self._unwatch(conn)
                self._close(conn)
                return
            if conn.initialized and not conn.buf:       # first byte on a kept-alive one
                conn.deadline = time.monotonic() + REQUEST_SECONDS
            conn.buf += data
            self._buffered += len(data)
            verdict = conn.assess()
            if verdict is not WAIT:
                self._unwatch(conn)
        if verdict is READY:
            if self.tpool._work_queue.qsize() >= MAX_QUEUED:
                self._refuse(conn, '503 Service Unavailable')
            else:
                try:
                    self.enqueue_req(conn)
                except (RuntimeError, OSError):     # no thread to be had, or the peer is gone
                    self.log.exception("request not dispatched")
                    self._refuse(conn, '503 Service Unavailable')
        elif verdict is not WAIT:
            self._refuse(conn, verdict)
        while self._buffered > MAX_BUFFERED and self._evict_largest():
            pass

    def murder_keepalived(self):
        """Close connections past their deadline (checked twice a second)."""
        now = time.monotonic()
        if now < self._next_expiry:
            return
        self._next_expiry = now + 0.5
        with self._lock:
            for conn in [c for c in self.pending if now >= c.deadline]:
                if self._unwatch(conn):
                    self._close(conn)

    # ------------------------------------------------------------ dispatched requests

    def handle(self, conn):
        keepalive, conn = super().handle(conn)
        if keepalive and (not conn.whole or conn.unread_rest()):
            keepalive = False
        return keepalive, conn

    def handle_request(self, req, conn):
        try:
            return super().handle_request(req, conn)
        except TimeoutError:
            # A peer that stopped reading or sending: gone, not a server error.
            raise BrokenPipeError(errno.EPIPE, 'timed out') from None

    def finish_request(self, fs):
        conn = fs.conn
        try:
            if not fs.cancelled() and fs.result()[0] and self.alive:
                conn.sock.setblocking(False)
                self._watch(conn, self.cfg.keepalive)
                return
        except Exception:
            pass
        self._close(conn)

    def run(self):
        # gunicorn's loop, but it never stops polling: accept() makes room instead.
        for sock in self.sockets:
            sock.setblocking(False)
            self.poller.register(sock, selectors.EVENT_READ,
                                 partial(self.accept, sock.getsockname()))
        while self.alive:
            self.notify()
            for key, _ in self.poller.select(1.0):
                key.data(key.fileobj)
            for fut in futures.wait(self.futures, timeout=0,
                                    return_when=futures.FIRST_COMPLETED).done:
                self.futures.remove(fut)
            if not self.is_parent_alive():
                break
            self.murder_keepalived()
        self.tpool.shutdown(False)
        self.poller.close()
        for s in self.sockets:
            s.close()
        futures.wait(self.futures, timeout=self.cfg.graceful_timeout)
