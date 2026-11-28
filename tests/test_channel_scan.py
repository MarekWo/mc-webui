"""
Unit tests for the channel scan that runs at connect.

The scan reads every channel slot from the device, caches the secrets and
removes database channels the device no longer has. It used to stop after
three empty slots and then delete every channel it had not reached.

Run: python -m pytest tests/test_channel_scan.py -v
"""

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip('meshcore', reason='app.device_manager needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.database import Database  # noqa: E402
from app.device_manager import DeviceManager  # noqa: E402

SECRET = '5c' * 16
LOST = Event(EventType.ERROR, {'reason': 'no_event_received'})


class FakeFirmware:
    """Channel slots as the companion firmware reports them.

    An empty slot inside the table answers CHANNEL_INFO with an empty name;
    only a slot outside the table answers ERROR.
    """

    def __init__(self, slots, max_channels=40):
        self.slots = slots            # idx -> (name, secret hex)
        self.max_channels = max_channels
        self.failing = set()          # idx whose reply is lost
        self.raising = set()          # idx whose read raises
        self.asked = []

    async def get_channel(self, idx):
        self.asked.append(idx)
        if idx in self.raising:
            raise RuntimeError('link down')
        if idx in self.failing:
            return LOST
        if idx >= self.max_channels:
            return Event(EventType.ERROR, {'error_code': 2})
        name, secret = self.slots.get(idx, ('', '00' * 16))
        return Event(EventType.CHANNEL_INFO, {
            'channel_idx': idx,
            'channel_name': name,
            'channel_secret': bytes.fromhex(secret),
        })


@pytest.fixture
def db():
    with tempfile.TemporaryDirectory() as tmp:
        yield Database(Path(tmp) / 'test.db')


def scan(db, firmware):
    manager = DeviceManager(config=SimpleNamespace(MC_DEVICE_NAME='auto'), db=db)
    manager.mc = SimpleNamespace(commands=firmware)
    manager._max_channels = firmware.max_channels
    asyncio.run(manager._load_channel_secrets())
    return manager


def stored(db):
    return {ch['idx']: ch['name'] for ch in db.get_channels()}


def test_channel_behind_a_gap_of_empty_slots_survives(db):
    """Regression: removing channels 1-3 left #far alone behind three empty
    slots. The scan gave up before reaching it and deleted it from the DB."""
    db.upsert_channel(0, 'Public', None)
    db.upsert_channel(7, '#far', SECRET)
    firmware = FakeFirmware({0: ('Public', '8b' * 16), 7: ('#far', SECRET)})

    manager = scan(db, firmware)

    assert stored(db) == {0: 'Public', 7: '#far'}
    assert manager._channel_secrets[7] == SECRET
    assert firmware.asked == list(range(40))


def test_channel_removed_on_the_device_is_pruned(db):
    db.upsert_channel(0, 'Public', None)
    db.upsert_channel(2, '#gone', SECRET)
    firmware = FakeFirmware({0: ('Public', '8b' * 16)})

    scan(db, firmware)

    assert stored(db) == {0: 'Public'}


def test_slot_whose_read_failed_is_not_pruned(db):
    """A lost reply says nothing about the slot."""
    db.upsert_channel(0, 'Public', None)
    db.upsert_channel(2, '#unread', SECRET)
    firmware = FakeFirmware({0: ('Public', '8b' * 16), 2: ('#unread', SECRET)})
    firmware.failing = {2}

    scan(db, firmware)

    assert stored(db) == {0: 'Public', 2: '#unread'}


def test_scan_stops_after_three_failed_reads_and_prunes_nothing_beyond(db):
    db.upsert_channel(0, 'Public', None)
    db.upsert_channel(1, '#gone', SECRET)
    db.upsert_channel(9, '#unreached', SECRET)
    firmware = FakeFirmware({0: ('Public', '8b' * 16), 9: ('#unreached', SECRET)})
    firmware.failing = {3}
    firmware.raising = {4, 5}

    scan(db, firmware)

    assert firmware.asked == [0, 1, 2, 3, 4, 5]
    assert stored(db) == {0: 'Public', 9: '#unreached'}


def test_nothing_is_pruned_when_the_device_reports_no_channel_at_all(db):
    """An all-empty answer is more likely a bad read than a wiped radio."""
    db.upsert_channel(0, 'Public', None)
    db.upsert_channel(2, '#kept', SECRET)

    scan(db, FakeFirmware({}))

    assert stored(db) == {0: 'Public', 2: '#kept'}


# ----------------------------------------------------------------------------
# Single-slot re-read after a send (_refresh_channel_secret)
# ----------------------------------------------------------------------------

def rereader(db, reply):
    """A connected manager whose get_channel re-read gets ``reply``
    (an exception is raised, anything else returned)."""
    manager = DeviceManager(config=SimpleNamespace(MC_DEVICE_NAME='auto'), db=db)
    manager.mc = SimpleNamespace(commands=SimpleNamespace(get_channel=lambda idx: None))
    manager._connected = True

    def execute(command, timeout=None):
        if isinstance(reply, Exception):
            raise reply
        return reply
    manager.execute = execute
    db.upsert_channel(3, '#test', SECRET)
    manager._channel_secrets[3] = SECRET
    return manager


@pytest.mark.parametrize('reply', [TimeoutError(), None, Event(EventType.OK, {})],
                         ids=['timeout', 'none', 'empty_payload'])
def test_failed_reread_keeps_the_channel_and_its_secret(db, reply):
    """A re-read that gets no answer used to be read as "slot is empty":
    the cached secret was dropped and the channels row deleted."""
    manager = rereader(db, reply)

    assert manager._refresh_channel_secret(3) == SECRET
    assert manager._channel_secrets == {3: SECRET}
    assert stored(db) == {3: '#test'}


def test_reread_picks_up_a_changed_secret(db):
    new = '7a' * 16
    manager = rereader(db, Event(EventType.CHANNEL_INFO, {
        'channel_idx': 3, 'channel_name': '#test', 'channel_secret': bytes.fromhex(new),
    }))

    assert manager._refresh_channel_secret(3) == new
    assert manager._channel_secrets == {3: new}
    assert db.get_channels()[0]['secret'] == new
