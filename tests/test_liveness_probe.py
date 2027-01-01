"""The liveness watcher asks a silent radio before it reconnects (T38)."""
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest
from meshcore import EventType
from meshcore.events import Event

import app.radio.gateway as gateway_module
from app.radio.gateway import RadioGateway

ANSWER = Event(EventType.CURRENT_TIME, {'time': 1})
REFUSED = Event(EventType.ERROR, {'error_code': 1})
LOST = Event(EventType.ERROR, {'reason': 'no_event_received'})


class Radio:
    """One watcher over a connection whose answers to get_time are scripted;
    the last one repeats. 'hang' never answers."""

    def __init__(self, monkeypatch, *answers, silent=60, ble=False):
        self.answers, self.asked, self.reconnects = list(answers), 0, 0
        self.lock = threading.Lock()
        self.gw = RadioGateway(config_source=lambda: SimpleNamespace(use_ble=ble),
                               send_lock=self.lock)
        self.gw.mc = SimpleNamespace(commands=SimpleNamespace(get_time=self.get_time))
        self.gw.connected = True
        self.heard = self.gw._last_rx_at = time.time() - silent
        self.gw.force_reconnect = self.reconnect
        self.on_ask = None
        monkeypatch.setattr(gateway_module, 'PROBE_TIMEOUT_SEC', 0.02)
        monkeypatch.setattr(gateway_module, 'CHECK_INTERVAL_SEC', 0.01)

    def reconnect(self):
        self.reconnects += 1

    async def get_time(self):
        assert self.lock.locked(), 'asked without the send lock'
        self.asked += 1
        if self.on_ask:
            self.on_ask()
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if answer == 'hang':
            await asyncio.sleep(3600)
        return answer

    def watch(self, until, seconds=3.0):
        async def scenario():
            task = asyncio.ensure_future(self.gw._liveness_watcher_loop())
            end = time.time() + seconds
            while not until() and time.time() < end:
                await asyncio.sleep(0.005)
            task.cancel()
        asyncio.run(scenario())
        assert not self.lock.locked()


@pytest.mark.parametrize('answer', ['hang', LOST, None], ids=['hang', 'lost', 'none'])
def test_a_silent_link_is_reconnected(monkeypatch, answer):
    radio = Radio(monkeypatch, answer)
    radio.watch(lambda: radio.reconnects)
    assert radio.reconnects >= 1 and radio.asked >= 2


@pytest.mark.parametrize('answer', [ANSWER, REFUSED], ids=['time', 'refused'])
def test_a_quiet_mesh_is_left_alone(monkeypatch, answer):
    radio = Radio(monkeypatch, answer, silent=1000)     # far over the 300 s rule
    radio.watch(lambda: radio.asked >= 3)
    assert radio.asked >= 3 and radio.reconnects == 0
    assert radio.gw._last_rx_at == radio.heard          # /health/strict sees the silence


def test_one_lost_answer_is_not_enough(monkeypatch):
    radio = Radio(monkeypatch, LOST, ANSWER)
    radio.watch(lambda: radio.asked >= 3)
    assert radio.reconnects == 0


def test_an_event_meanwhile_counts_as_an_answer(monkeypatch):
    radio = Radio(monkeypatch, LOST)
    radio.on_ask = lambda: setattr(radio.gw, '_last_rx_at', time.time())
    radio.watch(lambda: radio.asked, seconds=1)
    assert radio.asked == 1 and radio.reconnects == 0


def test_a_radio_just_heard_is_not_asked(monkeypatch):
    radio = Radio(monkeypatch, LOST, silent=5)
    radio.watch(lambda: False, seconds=0.2)
    assert radio.asked == 0 and radio.reconnects == 0


@pytest.mark.parametrize('silent, reconnects', [(60, False), (1000, True)])
def test_a_running_command_is_not_disturbed(monkeypatch, silent, reconnects):
    """Not asked; the old rule of 300 s is what is left."""
    radio = Radio(monkeypatch, LOST, silent=silent)
    radio.lock.acquire()

    async def scenario():
        task = asyncio.ensure_future(radio.gw._liveness_watcher_loop())
        await asyncio.sleep(0.2)
        task.cancel()
    asyncio.run(scenario())
    assert radio.asked == 0 and bool(radio.reconnects) is reconnects


def test_ble_has_its_own_keepalive(monkeypatch):
    radio = Radio(monkeypatch, LOST, silent=1000, ble=True)
    radio.watch(lambda: False, seconds=0.2)
    assert radio.asked == 0 and radio.reconnects == 0


def test_the_device_manager_shares_its_send_lock(device):
    assert device.dm._gateway._send_lock is device.dm._send_lock
