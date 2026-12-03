"""app.radio.gateway: loop thread, bridge and shutdown (R3)."""
import asyncio
import threading

import pytest

from app.radio.gateway import RadioGateway


class RecordingMC:
    def __init__(self, hang=False):
        self.disconnects = 0
        self.hang = hang

    async def disconnect(self):
        self.disconnects += 1
        if self.hang:
            await asyncio.sleep(3600)


@pytest.fixture
def gateway():
    started = threading.Event()

    async def connect():
        gw.mc = RecordingMC()
        gw.connected = True
        started.set()

    gw = RadioGateway(on_loop_start=connect)
    gw.start()
    assert started.wait(5)
    yield gw
    gw.stop()


def test_loop_runs_in_its_own_named_thread(gateway):
    async def where():
        return threading.current_thread().name
    assert gateway.execute(where()) == 'device-manager'
    assert gateway.thread.name == 'device-manager'


def test_execute_returns_the_result_and_raises_its_exception(gateway):
    async def ok():
        return 42

    async def bad():
        raise ValueError('boom')
    assert gateway.execute(ok()) == 42
    with pytest.raises(ValueError):
        gateway.execute(bad())


def test_start_twice_keeps_one_thread(gateway):
    first = gateway.thread
    gateway.start()
    assert gateway.thread is first


def test_stop_disconnects_once_and_ends_the_thread(gateway):
    mc = gateway.mc
    thread = gateway.thread
    gateway.stop()
    assert mc.disconnects == 1
    assert not thread.is_alive()
    assert gateway.mc is None and gateway.connected is False


def test_execute_without_a_running_loop_raises():
    gw = RadioGateway()

    async def noop():
        pass
    coro = noop()
    with pytest.raises(RuntimeError, match='event loop not running'):
        gw.execute(coro)
    coro.close()


def test_stop_without_start_is_a_no_op():
    assert RadioGateway().stop() is True


def test_stop_is_bounded_when_disconnect_hangs():
    import time
    started = threading.Event()

    async def connect():
        gw.mc = RecordingMC(hang=True)
        gw.connected = True
        started.set()
    gw = RadioGateway(on_loop_start=connect)
    gw.start()
    assert started.wait(5)
    t0 = time.monotonic()
    gw.stop(timeout=6.0)
    assert time.monotonic() - t0 < 6.5     # disconnect is capped at 3 s
    assert not gw.thread.is_alive()


def test_stop_cancels_tasks_on_the_loop_thread(gateway):
    seen = {}

    async def long_task():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            seen['thread'] = threading.current_thread().name
            raise

    async def spawn():
        return asyncio.ensure_future(long_task())
    task = gateway.execute(spawn())
    assert gateway.stop(extra_tasks=[task]) is True
    assert seen['thread'] == 'device-manager'


def test_stop_twice_disconnects_once(gateway):
    mc = gateway.mc
    assert gateway.stop() is True
    assert gateway.stop() is True
    assert mc.disconnects == 1


def test_execute_after_stop_is_refused_and_the_coroutine_closed(gateway):
    gateway.stop()

    async def noop():
        pass
    coro = noop()
    with pytest.raises(RuntimeError, match='event loop not running'):
        gateway.execute(coro)
    assert coro.cr_frame is None          # closed: no "never awaited" warning


def test_disconnect_during_stop_does_not_reconnect():
    calls = []

    async def connect():
        calls.append(1)

    class Cfg:
        use_ble = False
    gw = RadioGateway(connect=connect, config_source=lambda: Cfg)
    gw.stopping = True
    asyncio.run(gw.on_disconnected(None))
    assert calls == []


def test_stop_during_startup_retries_ends_the_loop():
    started = threading.Event()

    async def retrying():
        started.set()
        while True:
            await asyncio.sleep(0.05)
    gw = RadioGateway(on_loop_start=retrying)
    gw.start()
    assert started.wait(5)
    assert gw.stop(timeout=3) is True
    assert not gw.thread.is_alive()


def test_timed_out_force_reconnect_keeps_the_lock_until_it_ends(gateway):
    """Seen on the test server 2026-12-03: force_reconnect gave up waiting
    after 20 s, released the lock while its connect was still running, and
    the disconnect handler's backoff connected in parallel - the two
    connections then tore each other down."""
    release = threading.Event()
    connects = []

    async def slow_connect():
        connects.append(1)
        while not release.is_set():
            await asyncio.sleep(0.01)
        gateway.mc = RecordingMC()
        gateway.connected = True
    gateway.connect = slow_connect

    assert gateway.force_reconnect(timeout=0.1) is False
    # Still connecting: nobody else may take the lock meanwhile.
    assert not gateway._reconnect_lock.acquire(blocking=False)
    release.set()
    for _ in range(500):
        if gateway._reconnect_lock.acquire(blocking=False):
            gateway._reconnect_lock.release()
            break
        threading.Event().wait(0.01)
    else:
        pytest.fail('lock never released after the forced connect ended')
    assert gateway.connected
    assert connects == [1]


def test_force_reconnect_does_not_hang_on_a_dead_disconnect(gateway):
    gateway.mc = RecordingMC(hang=True)
    gateway._force_disconnect_timeout_sec = 0.05

    async def connect():
        gateway.mc = RecordingMC()
        gateway.connected = True
    gateway.connect = connect

    assert gateway.force_reconnect(timeout=5) is True
    assert gateway._reconnect_lock.acquire(blocking=False)
    gateway._reconnect_lock.release()
