"""app/storage/writer.py: one writer thread per database (R6)."""
import sqlite3
import threading
import time

import pytest

from app.storage.connection import ConnectionProvider
from app.storage.writer import DatabaseWriter, stop_all


@pytest.fixture
def writer(tmp_path):
    path = tmp_path / 'x.db'
    holder = {}
    provider = ConnectionProvider(lambda: path)
    w = DatabaseWriter('test-writer', provider.open)
    provider.writer = w
    holder['provider'] = provider
    with provider.transaction() as conn:
        conn.execute('CREATE TABLE t (a)')
    yield w, provider
    w.stop()


def test_jobs_run_in_order_on_one_thread(writer):
    w, _ = writer
    seen = []
    futs = [w.submit(lambda i=i: seen.append((i, threading.current_thread().name))) for i in range(20)]
    for f in futs:
        f.result(2)
    assert [i for i, _ in seen] == list(range(20))
    assert {name for _, name in seen} == {'test-writer'}


def test_jobs_share_the_long_lived_connection_and_see_their_writes(writer):
    w, provider = writer

    def write_then_read():
        with provider.transaction() as conn:
            conn.execute('INSERT INTO t VALUES (1)')
            first = id(conn)
        with provider.transaction() as conn:
            return first == id(conn), conn.execute('SELECT count(*) FROM t').fetchone()[0]
    assert w.call(write_then_read) == (True, 1)


def test_reads_elsewhere_use_their_own_connection(writer):
    w, provider = writer
    w.call(lambda: provider.transaction().__enter__())   # opens the writer's connection
    with provider.transaction() as conn:
        assert conn is not w._conn


def test_errors_reach_the_caller_and_the_writer_survives(writer):
    w, provider = writer

    def bad():
        with provider.transaction() as conn:
            conn.execute('INSERT INTO t VALUES (1)')
            raise sqlite3.IntegrityError('nope')
    with pytest.raises(sqlite3.IntegrityError, match='nope'):
        w.call(bad)
    with provider.transaction() as conn:                 # rolled back
        assert conn.execute('SELECT count(*) FROM t').fetchone()[0] == 0
    assert w.call(lambda: 'alive') == 'alive'


def test_call_from_a_job_runs_inline(writer):
    w, _ = writer
    assert w.call(lambda: w.call(lambda: threading.current_thread().name)) == 'test-writer'


def test_a_cancelled_job_is_skipped(writer):
    w, _ = writer
    gate = threading.Event()
    ran = []
    first = w.submit(gate.wait, 2)
    second = w.submit(lambda: ran.append(1))
    assert second.cancel()
    gate.set()
    first.result(2)
    w.call(lambda: None)
    assert ran == []


def test_stop_finishes_queued_jobs_and_a_later_job_restarts(writer):
    w, _ = writer
    done = []
    w.submit(lambda: (time.sleep(0.05), done.append(1)))
    assert w.stop() is True
    assert done == [1] and w._conn is None
    assert w.call(lambda: threading.current_thread().name) == 'test-writer'


def test_reset_closes_the_connection_after_queued_jobs(writer):
    w, provider = writer
    w.call(lambda: provider.transaction().__enter__())
    assert w._conn is not None
    provider.reset()
    assert w._conn is None


def test_stop_all(tmp_path):
    ws = [DatabaseWriter(f'w{i}', lambda: sqlite3.connect(':memory:')) for i in range(3)]
    for w in ws:
        w.call(lambda: None)
    threads = [w._thread for w in ws]
    stop_all()
    assert all(not t.is_alive() for t in threads)


def test_a_job_submitted_while_stopping_still_runs(writer):
    w, _ = writer
    gate = threading.Event()
    w.submit(gate.wait, 2)
    stopper = threading.Thread(target=w.stop, args=(5,))
    stopper.start()
    time.sleep(0.05)                     # stop() has queued its sentinel
    late = w.submit(lambda: 'ran')
    gate.set()
    assert late.result(5) == 'ran'
    stopper.join(5)
