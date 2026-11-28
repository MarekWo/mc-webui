"""app.radio.gateway: loop thread, bridge and shutdown (R3)."""
import asyncio
import threading

import pytest

from app.radio.gateway import RadioGateway


class RecordingMC:
    def __init__(self):
        self.disconnects = 0

    async def disconnect(self):
        self.disconnects += 1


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
    gw.disconnect_and_stop()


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
    gateway.disconnect_and_stop()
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
    RadioGateway().disconnect_and_stop()
