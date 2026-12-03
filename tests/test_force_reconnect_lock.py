"""force_reconnect() and the disconnect backoff must not connect in parallel.

Seen on the test server 2026-12-03: force_reconnect gave up waiting after
20 s and released the lock while its connect was still running; the
disconnect handler's backoff connected meanwhile, and the late forced
connect then replaced self.mc and dropped the fresh connection.

Run: python -m pytest tests/test_force_reconnect_lock.py -v
"""

import asyncio
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip('meshcore', reason='app.device_manager needs the meshcore lib')

from app.device_manager import DeviceManager  # noqa: E402


class HangingMC:
    async def disconnect(self):
        await asyncio.sleep(3600)


@pytest.fixture
def dm():
    dm = DeviceManager(config=SimpleNamespace(MC_DEVICE_NAME='auto', use_ble=False),
                       db=None)
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    dm._loop = loop
    yield dm
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


def wait_for(cond, seconds=5.0):
    ev = threading.Event()
    for _ in range(int(seconds / 0.01)):
        if cond():
            return True
        ev.wait(0.01)
    return False


def test_timed_out_force_reconnect_keeps_the_lock_until_it_ends(dm):
    release = threading.Event()
    connects = []

    async def slow_connect():
        connects.append(1)
        while not release.is_set():
            await asyncio.sleep(0.01)
        dm._connected = True
    dm._connect = slow_connect

    assert dm.force_reconnect(timeout=0.1) is False
    assert not dm._reconnect_lock.acquire(blocking=False), \
        'lock released while the forced connect is still running'
    release.set()

    def lock_free():
        if dm._reconnect_lock.acquire(blocking=False):
            dm._reconnect_lock.release()
            return True
        return False
    assert wait_for(lock_free)
    assert dm._connected
    assert connects == [1]


def test_force_reconnect_does_not_hang_on_a_dead_disconnect(dm):
    dm.mc = HangingMC()
    dm._force_disconnect_timeout_sec = 0.05

    async def connect():
        dm._connected = True
    dm._connect = connect

    assert dm.force_reconnect(timeout=5) is True


def test_backoff_skips_while_a_forced_reconnect_holds_the_lock(dm, monkeypatch):
    real_sleep = asyncio.sleep

    async def no_wait(delay, *a, **kw):
        await real_sleep(0)
    monkeypatch.setattr(asyncio, 'sleep', no_wait)
    connects = []

    async def connect():
        connects.append(1)
    dm._connect = connect

    assert dm._reconnect_lock.acquire(blocking=False)
    try:
        asyncio.run_coroutine_threadsafe(dm._on_disconnected(None), dm._loop).result(5)
    finally:
        dm._reconnect_lock.release()
    assert connects == [], 'backoff connected beside the forced reconnect'
