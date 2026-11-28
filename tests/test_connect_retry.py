"""
Unit tests for connecting to a radio that is down when the app starts.

The app tries 10 times at startup. It used to give up after that, and only
the liveness watcher (started on the first successful connection) retries
later on. A TCP radio that was silent when the container started therefore
stayed disconnected until the next container restart, even once it was back.
Serial and TCP now hand over to the liveness watcher and keep trying; BLE
keeps its permanent-failure path, which gets the container restarted.

Run: python -m pytest tests/test_connect_retry.py -v
"""

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip('meshcore', reason='app.device_manager needs the meshcore lib')

from app.device_manager import DeviceManager  # noqa: E402

REAL_SLEEP = asyncio.sleep


def make_dm(use_ble=False):
    dm = DeviceManager(config=SimpleNamespace(MC_DEVICE_NAME='auto', use_ble=use_ble),
                       db=None, events=None)
    dm.attempts = 0

    async def failing_connect():
        dm.attempts += 1
    dm._connect = failing_connect
    return dm


@pytest.fixture
def fast_sleep(monkeypatch):
    async def no_wait(delay, *args, **kwargs):
        await REAL_SLEEP(0)
    monkeypatch.setattr(asyncio, 'sleep', no_wait)


def test_tcp_keeps_trying_after_the_startup_attempts(fast_sleep):
    dm = make_dm()
    calls = []

    def force_reconnect():
        calls.append(1)
        if len(calls) == 3:
            dm._connected = True   # the radio is back
        return dm._connected
    dm._gateway.force_reconnect = force_reconnect   # the watcher's own (R3)

    async def scenario():
        await dm._connect_with_retry(max_retries=3)
        assert dm.attempts == 3
        assert dm._liveness_task is not None, 'nothing would retry any more'
        for _ in range(500):  # force_reconnect runs in an executor thread
            if dm._connected:
                break
            await REAL_SLEEP(0.01)
        dm._liveness_task.cancel()

    asyncio.run(scenario())
    assert dm._connected
    assert len(calls) == 3
    assert not dm._ble_permanently_failed


def test_ble_still_gives_up_for_a_container_restart(fast_sleep):
    dm = make_dm(use_ble=True)

    async def scenario():
        await dm._connect_with_retry(max_retries=3)

    asyncio.run(scenario())
    assert dm._ble_permanently_failed
    assert dm._liveness_task is None


def test_successful_start_does_not_start_an_extra_watcher(fast_sleep):
    dm = make_dm()

    async def connect():
        dm._connected = True
    dm._connect = connect

    asyncio.run(dm._connect_with_retry(max_retries=3))
    assert dm._liveness_task is None  # _connect starts its own on success
