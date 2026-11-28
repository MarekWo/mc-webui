"""
Contact type and flags survive the handlers that do not know them.

upsert_contact used to overwrite type and flags with 0 whenever a caller
left them out, so every advert cleared a device contact's flags and a DM
turned a repeater into a plain contact. NEW_CONTACT in auto mode also
dropped the flags and path of the frame the firmware had just stored.

Run: python -m pytest tests/test_contact_type_flags.py -v
"""

import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes import bus_for

pytest.importorskip('meshcore', reason='app.device_manager needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.database import Database  # noqa: E402
from app.device_manager import DeviceManager  # noqa: E402

KEY = 'c0' * 32


@pytest.fixture
def db():
    with tempfile.TemporaryDirectory() as tmp:
        yield Database(Path(tmp) / 'test.db')


@pytest.fixture
def dm(db):
    manager = DeviceManager(config=SimpleNamespace(MC_DEVICE_NAME='auto'), db=db)

    async def ensure_contacts(follow=False):
        return None

    manager.mc = SimpleNamespace(contacts={}, pending_contacts={}, contacts_dirty=False,
                                 ensure_contacts=ensure_contacts)
    manager._connected = True
    return manager


def run(coro):
    asyncio.run(coro)


def stored(db):
    c = db.get_contact(KEY)
    return c['type'], c['flags'], c['out_path'], c['out_path_len']


class TestAdvertisement:
    def advert(self):
        return Event(EventType.ADVERTISEMENT, {'public_key': KEY})

    def test_advert_from_a_device_contact_keeps_its_flags(self, dm, db):
        db.upsert_contact(KEY, name='Hill', type=2, flags=1, out_path='aabb',
                          out_path_len=2, source='device')
        dm.mc.contacts[KEY] = {'public_key': KEY, 'adv_name': 'Hill', 'type': 2, 'flags': 1}

        run(dm._on_advertisement(self.advert()))

        assert stored(db) == (2, 1, 'aabb', 2)

    def test_advert_from_a_cache_only_contact_keeps_type_and_flags(self, dm, db):
        """The advert payload names no type: the stored repeater stays one."""
        db.upsert_contact(KEY, name='Hill', type=2, flags=1, source='advert')

        run(dm._on_advertisement(self.advert()))

        assert stored(db)[:2] == (2, 1)
        assert db.get_advertisements()[0]['type'] == 0

    def test_unknown_type_is_still_0_on_the_pending_list(self, dm, db):
        """Only the contact upsert leaves an unknown type out; the pending
        entry and its emit keep reporting 0."""
        db.set_setting_json('manual_add_contacts', True)
        emitted = []
        dm.events = bus_for(SimpleNamespace(emit=lambda event, data, namespace=None:
                                            emitted.append((event, data))))

        run(dm._on_advertisement(self.advert()))

        assert dm.mc.pending_contacts[KEY]['type'] == 0
        assert emitted == [('pending_contact', {'public_key': KEY, 'name': '', 'type': 0})]


class TestNewContactAutoMode:
    def test_frame_flags_and_path_are_stored(self, dm, db):
        run(dm._on_new_contact(Event(EventType.NEW_CONTACT, {
            'public_key': KEY, 'adv_name': 'Hill', 'type': 2, 'flags': 1,
            'out_path': 'aabb', 'out_path_len': 2, 'last_advert': 1795000000,
            'adv_lat': 50.1, 'adv_lon': 19.9,
        })))

        assert stored(db) == (2, 1, 'aabb', 2)
        assert db.get_contact(KEY)['source'] == 'device'


class TestNewContactManualMode:
    def test_contact_already_on_the_device_keeps_its_flags_and_path(self, dm, db):
        """In manual mode the frame is built from the advert; the device's own
        record holds the flags and the path."""
        db.set_setting_json('manual_add_contacts', True)
        dm.mc.contacts[KEY] = {'public_key': KEY, 'adv_name': 'Hill', 'type': 2,
                               'flags': 1, 'out_path': 'aabb', 'out_path_len': 2}

        run(dm._on_new_contact(Event(EventType.NEW_CONTACT, {
            'public_key': KEY, 'adv_name': 'Hill', 'type': 2, 'flags': 0,
            'out_path': '', 'out_path_len': -1, 'last_advert': 1795000000,
        })))

        assert stored(db) == (2, 1, 'aabb', 2)
        assert db.get_contact(KEY)['source'] == 'device'
