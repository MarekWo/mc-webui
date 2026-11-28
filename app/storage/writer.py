"""One writer thread per database (ADR-006, R6).

Every write to a database runs as a job on its writer thread, on one
long-lived connection, in submission order. Callers get a
concurrent.futures.Future: the radio loop awaits it (asyncio.wrap_future), a
route thread may block on .result(). The thread starts on the first job and
can be stopped and started again.

Rules for a job (a callable run on the writer thread):
- no await and no radio access (it must never wait on the radio loop);
- never take a lock that a thread waiting on this writer may hold;
- a job may publish on the event bus: subscribers then run on the writer
  thread, so they must not touch this database's writer themselves through
  a blocking call from a different thread (call() from inside a job runs
  inline, which is safe).
"""

import concurrent.futures
import logging
import queue
import threading
from typing import Callable, Optional, Set

logger = logging.getLogger(__name__)

_ALL: Set['DatabaseWriter'] = set()
_ALL_LOCK = threading.Lock()


class DatabaseWriter:
    def __init__(self, name: str, connect: Callable):
        """``connect()`` opens the long-lived connection, on the writer thread."""
        self.name = name
        self._connect = connect
        self._conn = None
        self._queue: Optional[queue.Queue] = None
        self._thread: Optional[threading.Thread] = None
        self._stopping: Optional[threading.Thread] = None   # draining after stop()
        self._lock = threading.Lock()

    # -- thread ----------------------------------------------------------

    def _ensure_started(self) -> queue.Queue:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                old = self._stopping
                if old is not None and old.is_alive() and old is not threading.current_thread():
                    old.join()          # let a stopping writer finish its queue first
                self._stopping = None
                self._queue = queue.Queue()
                self._thread = threading.Thread(target=self._run, args=(self._queue,),
                                                name=self.name, daemon=True)
                self._thread.start()
                with _ALL_LOCK:
                    _ALL.add(self)
            return self._queue

    def _run(self, q: queue.Queue) -> None:
        while True:
            item = q.get()
            if item is None:
                self._close_connection()
                return
            fn, args, kwargs, fut = item
            if not fut.set_running_or_notify_cancel():
                continue
            try:
                fut.set_result(fn(*args, **kwargs))
            except BaseException as e:  # noqa: B902 - handed to the caller
                fut.set_exception(e)

    def in_writer_thread(self) -> bool:
        me = threading.current_thread()
        return me is self._thread or (self._stopping is not None and me is self._stopping)

    # -- jobs ------------------------------------------------------------

    def submit(self, fn, *args, **kwargs) -> concurrent.futures.Future:
        fut = concurrent.futures.Future()
        if self.in_writer_thread():
            # Re-entry from a job: run now, the queue would deadlock.
            try:
                fut.set_result(fn(*args, **kwargs))
            except BaseException as e:  # noqa: B902
                fut.set_exception(e)
            return fut
        self._ensure_started().put((fn, args, kwargs, fut))
        return fut

    def call(self, fn, *args, **kwargs):
        """Run ``fn`` as a job and wait for it (inline when already on the writer)."""
        if self.in_writer_thread():
            return fn(*args, **kwargs)
        from app.storage.connection import guard_loop
        guard_loop('wait for the writer')
        return self.submit(fn, *args, **kwargs).result()

    # -- the long-lived connection -------------------------------------------

    def connection(self):
        """The writer's connection; only valid on the writer thread."""
        if not self.in_writer_thread():
            raise RuntimeError(f'{self.name}: connection() outside the writer thread')
        if self._conn is None:
            self._conn = self._connect()
        return self._conn

    def drop_connection(self) -> None:
        """Forget a connection left in a bad state; the next job reopens it."""
        self._close_connection()

    def _close_connection(self) -> None:
        conn, self._conn = self._conn, None
        if conn is not None:
            try:
                conn.close()
            except Exception as e:
                logger.warning(f'{self.name}: closing the connection failed: {e}')

    def reset(self) -> None:
        """Close the connection (e.g. the file is about to be renamed or re-pointed).

        Runs as a job, so everything queued before it finishes on the old file.
        """
        if self._thread is None or not self._thread.is_alive():
            return
        self.call(self._close_connection)

    def stop(self, timeout: float = 2.0) -> bool:
        """Finish the queued jobs, close the connection, end the thread."""
        with self._lock:
            thread, q = self._thread, self._queue
            if thread is None or not thread.is_alive():
                return True
            q.put(None)
            # Detach at once: a job submitted from now on starts a new thread
            # (after this one drained), instead of landing behind the stop.
            self._thread, self._queue, self._stopping = None, None, thread
        if thread is not threading.current_thread():
            thread.join(timeout)
        with _ALL_LOCK:
            _ALL.discard(self)
        return not thread.is_alive()


def stop_all(timeout: float = 2.0) -> None:
    with _ALL_LOCK:
        writers = list(_ALL)
    for w in writers:
        w.stop(timeout)
