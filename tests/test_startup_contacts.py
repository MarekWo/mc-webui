"""
Regression tests for the startup contact fetch (seen on the BLE demo box).

After a restart the first get_contacts over BLE came back with nothing (the
library waits 5 s for the first frame and then gives up), the app carried on
with an empty mc.contacts, and:
- /api/contacts/detailed cached that empty list for its whole 60 s TTL, so the
  contacts page was empty after every restart;
- the first advert's refetch filled mc.contacts, but the DB was never synced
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


class FlakyMC:
    """get_contacts fills the contacts only from the n-th call on."""

    def __init__(self, fill_on_call):
        self.contacts = {}
        self.contacts_dirty = True
        self.calls = []
        self.fill_on_call = fill_on_call
        self.commands = SimpleNamespace(get_contacts=self._get_contacts)

    async def _get_contacts(self, lastmod=0, timeout=5):
        self.calls.append(timeout)
        if len(self.calls) >= self.fill_on_call:
            self.contacts[PUB] = dict(CONTACT)
            self.contacts_dirty = False

    async def ensure_contacts(self, follow=False):
        if not self.contacts or (follow and self.contacts_dirty):
            await self._get_contacts()


def make_manager(tmp_path, mc):
    db = Database(tmp_path / 'test.db')
    manager = DeviceManager(config=SimpleNamespace(MC_DEVICE_NAME='auto'),
                            db=db, socketio=None)
    manager.mc = mc
    return manager


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


class TestStartupFetch:

    def test_first_fetch_works_no_retry(self, tmp_path):
        dm = make_manager(tmp_path, FlakyMC(fill_on_call=1))

        run(dm._load_initial_contacts())

        assert dm.mc.calls == [5]
        assert dm.db.get_contact(PUB)['name'] == 'Alice'

    def test_empty_first_fetch_is_retried_with_a_longer_timeout(self, tmp_path):
        dm = make_manager(tmp_path, FlakyMC(fill_on_call=2))

        run(dm._load_initial_contacts())

        assert dm.mc.calls == [5, DeviceManager._INITIAL_CONTACTS_TIMEOUT]
        assert PUB in dm.mc.contacts
        assert dm.db.get_contact(PUB)['name'] == 'Alice'

    def test_retries_are_bounded(self, tmp_path):
        dm = make_manager(tmp_path, FlakyMC(fill_on_call=99))

        run(dm._load_initial_contacts())

        assert len(dm.mc.calls) == DeviceManager._INITIAL_CONTACTS_ATTEMPTS
        assert dm.db.get_contact(PUB) is None

    def test_a_failing_retry_does_not_abort_the_connect(self, tmp_path):
        mc = FlakyMC(fill_on_call=99)

        async def boom(lastmod=0, timeout=5):
            mc.calls.append(timeout)
            raise RuntimeError('link dropped')

        mc.commands = SimpleNamespace(get_contacts=boom)
        dm = make_manager(tmp_path, mc)

        run(dm._load_initial_contacts())     # must not raise


class TestLateFetch:

    def test_refetch_that_fills_empty_contacts_syncs_the_db(self, tmp_path):
        dm = make_manager(tmp_path, FlakyMC(fill_on_call=1))

        run(dm._refresh_contacts())

        assert dm.db.get_contact(PUB)['name'] == 'Alice'

    def test_refetch_with_contacts_already_loaded_does_not_resync(self, tmp_path, monkeypatch):
        mc = FlakyMC(fill_on_call=1)
        mc.contacts[PUB] = dict(CONTACT)
        dm = make_manager(tmp_path, mc)
        synced = []
        monkeypatch.setattr(dm, '_sync_contacts_to_db', lambda: synced.append(1))

        run(dm._refresh_contacts())

        assert synced == []


class TestDetailedCache:

    @pytest.fixture
    def api(self, monkeypatch):
        from app.meshcore import cli
        from app.routes import api as api_module
        result = {'contacts': {}}
        monkeypatch.setattr(cli, 'get_contacts_with_last_seen',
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
