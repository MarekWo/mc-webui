"""
Regression tests for the startup contact fetch (seen on the BLE demo box).
Ported from dev 7c6a510 / 6e2489a onto v3 (DeviceManager(config, db), the
route's _device_contacts seam instead of the deleted meshcore/cli.py).

After a restart the first get_contacts over BLE came back with nothing while
the radio was still streaming the list (meshcore stops waiting at the first
ERROR event), a second request during the stream got ERR_CODE_BAD_STATE, the
app carried on with an empty mc.contacts, and:
- /api/contacts/detailed cached that empty list for its whole 60 s TTL, so the
  contacts page was empty after every restart;
- the list arrived later and filled mc.contacts, but the DB was never synced
  on that boot.

Run: python -m pytest tests/test_startup_contacts.py -v
"""

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip('meshcore', reason='app.device_manager needs the meshcore lib')

from app.database import Database  # noqa: E402
from app.device_manager import DeviceManager  # noqa: E402

PUB = 'a1' * 32
CONTACT = {'public_key': PUB, 'adv_name': 'Alice', 'type': 1, 'flags': 0,
           'out_path_len': -1, 'out_path': '', 'last_advert': 1700000000}


class FakeMC:
    """
    A radio whose first fetch may come back empty, the way the BLE demo did:
    - first_fetch_fills: the first get_contacts returns the list (normal case);
    - list_in_flight: the list is still streaming and arrives while the app
      waits for the CONTACTS event; a new request meanwhile gets BAD_STATE;
    - later fetches fill only if refetch_fills.
    """

    def __init__(self, first_fetch_fills=True, list_in_flight=False, refetch_fills=False):
        self.contacts = {}
        self.contacts_dirty = True
        self.requests = []
        self.waited = []
        self.first_fetch_fills = first_fetch_fills
        self.list_in_flight = list_in_flight
        self.refetch_fills = refetch_fills
        self.commands = SimpleNamespace(get_contacts=self._get_contacts)

    def _fill(self):
        self.contacts[PUB] = dict(CONTACT)
        self.contacts_dirty = False

    async def _get_contacts(self, lastmod=0, timeout=5):
        self.requests.append(timeout)
        first = len(self.requests) == 1
        if (first and self.first_fetch_fills) or (not first and self.refetch_fills):
            self._fill()

    async def ensure_contacts(self, follow=False):
        if not self.contacts or (follow and self.contacts_dirty):
            await self._get_contacts()

    async def wait_for_event(self, event_type, attribute_filters=None, timeout=None):
        self.waited.append((event_type, timeout))
        if self.list_in_flight:
            self._fill()
            return SimpleNamespace(type=event_type, payload=dict(self.contacts))
        return None


def make_manager(tmp_path, mc):
    db = Database(tmp_path / 'test.db')
    manager = DeviceManager(SimpleNamespace(MC_DEVICE_NAME='auto'), db)
    manager.mc = mc
    return manager


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class TestStartupFetch:

    def test_normal_fetch_neither_waits_nor_asks_again(self, tmp_path):
        dm = make_manager(tmp_path, FakeMC())

        run(dm._load_initial_contacts())

        assert dm.mc.requests == [5]
        assert dm.mc.waited == []
        assert dm.db.get_contact(PUB)['name'] == 'Alice'
        assert dm._contacts_sync_pending is False

    def test_list_in_flight_is_awaited_not_requested_again(self, tmp_path):
        """A second request while the radio streams only gets BAD_STATE."""
        from meshcore.events import EventType
        dm = make_manager(tmp_path, FakeMC(first_fetch_fills=False, list_in_flight=True))

        run(dm._load_initial_contacts())

        assert dm.mc.waited == [(EventType.CONTACTS, DeviceManager._INITIAL_CONTACTS_WAIT)]
        assert dm.mc.requests == [5]
        assert dm.db.get_contact(PUB)['name'] == 'Alice'

    def test_nothing_in_flight_asks_once_more(self, tmp_path):
        dm = make_manager(tmp_path, FakeMC(first_fetch_fills=False, refetch_fills=True))

        run(dm._load_initial_contacts())

        assert dm.mc.requests == [5, DeviceManager._INITIAL_CONTACTS_TIMEOUT]
        assert dm.db.get_contact(PUB)['name'] == 'Alice'
        assert dm._contacts_sync_pending is False

    def test_still_nothing_leaves_the_sync_pending(self, tmp_path):
        dm = make_manager(tmp_path, FakeMC(first_fetch_fills=False))

        run(dm._load_initial_contacts())

        assert len(dm.mc.requests) == 2
        assert dm.db.get_contact(PUB) is None
        assert dm._contacts_sync_pending is True

    def test_a_failing_request_does_not_abort_the_connect(self, tmp_path):
        mc = FakeMC(first_fetch_fills=False)

        async def boom(lastmod=0, timeout=5):
            mc.requests.append(timeout)
            raise RuntimeError('link dropped')

        mc.commands = SimpleNamespace(get_contacts=boom)
        dm = make_manager(tmp_path, mc)

        run(dm._load_initial_contacts())     # must not raise
        assert dm._contacts_sync_pending is True


class TestLateList:

    def test_list_arriving_after_startup_syncs_the_db_once(self, tmp_path, monkeypatch):
        mc = FakeMC(first_fetch_fills=False)
        dm = make_manager(tmp_path, mc)
        run(dm._load_initial_contacts())
        synced = []
        real_sync = dm._sync_contacts_to_db
        monkeypatch.setattr(dm, '_sync_contacts_to_db',
                            lambda *a: (synced.append(1), real_sync(*a)))

        mc._fill()                           # what meshcore's own handler does
        run(dm._on_contacts_list(None))
        run(dm._on_contacts_list(None))      # later lists: no resync

        assert synced == [1]
        assert dm.db.get_contact(PUB)['name'] == 'Alice'

    def test_list_after_a_good_startup_does_not_resync(self, tmp_path, monkeypatch):
        dm = make_manager(tmp_path, FakeMC())
        run(dm._load_initial_contacts())
        synced = []
        monkeypatch.setattr(dm, '_sync_contacts_to_db', lambda *a: synced.append(1))

        run(dm._on_contacts_list(None))

        assert synced == []

    def test_handler_is_subscribed(self, tmp_path):
        from meshcore.events import EventType
        subscribed = []
        mc = FakeMC()
        mc.subscribe = lambda event_type, handler: subscribed.append((event_type, handler))
        dm = make_manager(tmp_path, mc)

        run(dm._subscribe_events())

        # v3 wraps every handler but DISCONNECTED in the liveness clock
        assert EventType.CONTACTS in [event_type for event_type, _ in subscribed]


class TestDetailedCache:

    @pytest.fixture
    def api(self, monkeypatch):
        from app.routes import api as api_module
        result = {'contacts': {}}
        # v3: the route reads the device contacts through the contacts service
        monkeypatch.setattr(api_module, '_device_contacts',
                            lambda: (True, result['contacts'], ''))
        api_module.invalidate_contacts_cache()
        yield api_module, result
        api_module.invalidate_contacts_cache()

    def test_empty_list_is_not_cached(self, api):
        api_module, result = api

        assert api_module.get_contacts_detailed_cached()[:2] == (True, {})
        result['contacts'] = {PUB: dict(CONTACT)}

        ok, contacts, _ = api_module.get_contacts_detailed_cached()
        assert list(contacts) == [PUB]

    def test_non_empty_list_is_still_cached(self, api):
        api_module, result = api
        result['contacts'] = {PUB: dict(CONTACT)}
        api_module.get_contacts_detailed_cached()
        result['contacts'] = {}

        ok, contacts, _ = api_module.get_contacts_detailed_cached()
        assert list(contacts) == [PUB]
