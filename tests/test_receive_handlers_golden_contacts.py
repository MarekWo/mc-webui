"""
Golden tests for the contact-side receive handlers (v3 stage 2, audit T9).

Same method as tests/test_receive_handlers_golden.py: events shaped as
meshcore 2.3.19's reader.py dispatches them, pushed through the real
dispatcher into the real DeviceManager; the tests pin every row written and
every Socket.IO emit (name, namespace, payload, order).

Covered: ADVERTISEMENT (payload is only the key; details come from
mc.contacts / mc.pending_contacts / a refresh) and NEW_CONTACT (manual
approval off/on, already on the device, auto-ignore, ignored/blocked).

The fake radio has no ``contacts_dirty``; ``_on_advertisement`` reads it
first, so every test here sets it explicitly (without it the handler crashes
into its catch-all and writes nothing, which ``no_swallowed_errors`` catches).

Run: python -m pytest tests/test_receive_handlers_golden_contacts.py -v
"""

import logging
import sqlite3

import pytest

pytest.importorskip('meshcore', reason='the handlers consume meshcore events')

from meshcore.events import Event, EventType  # noqa: E402

from tests.fakes import contact  # noqa: E402

pytestmark = pytest.mark.characterization

KEY = 'b1' * 32
NOW = 1764000000                # FakeClock.START
ADVERT_TS = 1763990000          # last_advert carried by the NEW_CONTACT frame

VOLATILE = {'created_at', 'received_at', 'first_seen', 'last_seen', 'lastmod',
            'updated_at'}
TABLES = ('channel_messages', 'direct_messages', 'acks', 'echoes', 'paths',
          'advertisements', 'contacts', 'ignored_contacts', 'blocked_contacts')


@pytest.fixture(autouse=True)
def no_swallowed_errors(caplog):
    """Fail if a handler hit its catch-all ``except Exception`` branch."""
    caplog.set_level(logging.DEBUG, logger='app.device_manager')
    yield caplog
    swallowed = [r.getMessage() for r in caplog.get_records('call')
                 if (r.name == 'app.device_manager' or r.name.startswith('app.services')) and r.levelno >= logging.ERROR
                 and r.getMessage().startswith('Error handling')]
    assert not swallowed, f"handler crashed and swallowed it: {swallowed}"


def rows(db, table, order='rowid'):
    con = sqlite3.connect(db.db_path)
    con.row_factory = sqlite3.Row
    try:
        result = con.execute(f'SELECT * FROM {table} ORDER BY {order}').fetchall()
    finally:
        con.close()
    return [{k: r[k] for k in r.keys() if k not in VOLATILE} for r in result]


def counts(db):
    con = sqlite3.connect(db.db_path)
    try:
        return {t: con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in TABLES}
    finally:
        con.close()


def written(before, after):
    return {t: after[t] - before[t] for t in TABLES if after[t] != before[t]}


def emits(device):
    return [(e.event, e.namespace, e.data) for e in device.socketio.emits]


def advert(public_key=KEY):
    """ADVERTISEMENT as reader.py dispatches it: the key only, payload == attributes."""
    payload = {'public_key': public_key}
    return Event(EventType.ADVERTISEMENT, payload, dict(payload))


def new_contact(**overrides):
    """NEW_CONTACT (PUSH_CODE_NEW_ADVERT) as reader.py builds it: no attributes."""
    c = contact(KEY, name='Kosu', type=2, flags=1, out_path='aabb', out_path_len=2,
                adv_lat=52.1, adv_lon=21.0, last_advert=ADVERT_TS)
    c.update(overrides)
    return Event(EventType.NEW_CONTACT, c)


def contact_row(**overrides):
    row = {'public_key': KEY, 'name': 'Kosu', 'type': 2, 'flags': 0, 'out_path': '',
           'out_path_len': 0, 'last_advert': str(ADVERT_TS), 'adv_lat': 52.1,
           'adv_lon': 21.0, 'source': 'advert', 'is_protected': 0, 'no_auto_flood': 0}
    row.update(overrides)
    return row


@pytest.fixture
def manual(db):
    db.set_setting_json('manual_add_contacts', True)


# ----------------------------------------------------------------------------
# ADVERTISEMENT
# ----------------------------------------------------------------------------

class TestAdvertisement:
    def test_golden_known_contact_dirty_list(self, device, db):
        device.mc.contacts_dirty = True
        device.mc.add(contact(KEY, name='Kosu', type=2, adv_lat=52.1, adv_lon=21.0))
        before = counts(db)
        device.receive(advert())

        assert device.mc.ensure_contacts_calls == [{'follow': True}]
        assert written(before, counts(db)) == {'advertisements': 1, 'contacts': 1}
        assert rows(db, 'advertisements', 'id') == [{
            'id': 1, 'public_key': KEY, 'name': 'Kosu', 'type': 2, 'lat': 52.1,
            'lon': 21.0, 'timestamp': NOW, 'snr': None, 'raw_payload': None,
        }]
        assert rows(db, 'contacts') == [contact_row(last_advert=str(NOW))]
        assert emits(device) == []
        assert device.mc.pending_contacts == {}

    def test_clean_list_is_not_refreshed(self, device, db):
        device.mc.contacts_dirty = False
        device.mc.add(contact(KEY, name='Kosu'))
        device.receive(advert())
        assert device.mc.ensure_contacts_calls == []
        assert rows(db, 'advertisements', 'id')[0]['name'] == 'Kosu'

    def test_unknown_key_triggers_a_refresh(self, device, db, monkeypatch):
        device.mc.contacts_dirty = False
        calls = []

        async def refresh(follow=False):
            calls.append(follow)
            device.mc.add(contact(KEY, name='Fresh', type=1, adv_lat=50.0, adv_lon=19.9))
        monkeypatch.setattr(device.mc, 'ensure_contacts', refresh)
        device.receive(advert())

        assert calls == [True]
        assert rows(db, 'advertisements', 'id')[0]['name'] == 'Fresh'
        c = rows(db, 'contacts')[0]
        assert (c['name'], c['type'], c['adv_lat']) == ('Fresh', 1, 50.0)

    def test_unknown_key_still_unknown_after_refresh(self, device, db):
        device.mc.contacts_dirty = False
        device.receive(advert())
        assert device.mc.ensure_contacts_calls == [{'follow': True}]
        assert rows(db, 'advertisements', 'id')[0] == {
            'id': 1, 'public_key': KEY, 'name': '', 'type': 0, 'lat': None,
            'lon': None, 'timestamp': NOW, 'snr': None, 'raw_payload': None}
        assert rows(db, 'contacts') == [contact_row(
            name='', type=0, adv_lat=None, adv_lon=None, last_advert=str(NOW))]
        assert emits(device) == []      # manual approval is off

    def test_details_from_the_pending_list(self, device, db, manual):
        device.mc.contacts_dirty = False
        device.mc.pending_contacts[KEY] = contact(KEY, name='Waiting', type=3,
                                                  adv_lat=49.5, adv_lon=20.1)
        device.receive(advert())
        assert device.mc.ensure_contacts_calls == []
        assert rows(db, 'advertisements', 'id')[0]['name'] == 'Waiting'
        assert rows(db, 'contacts')[0]['type'] == 3
        assert emits(device) == []      # already pending: no second announcement

    @pytest.mark.pinned_bug('new-advert-pending-nameless')
    def test_manual_mode_puts_a_cache_only_contact_on_the_pending_list(
            self, device, db, manual):
        device.mc.contacts_dirty = False
        before = counts(db)
        device.receive(advert())

        assert written(before, counts(db)) == {'advertisements': 1, 'contacts': 1}
        # Possible bug (not in the audit): this branch only runs when the key
        # is in neither mc.contacts nor mc.pending_contacts, i.e. exactly when
        # no name is known, and the DB cache is not consulted: the pending
        # entry and the emit are always nameless with type 0.
        assert device.mc.pending_contacts == {KEY: {
            'public_key': KEY, 'adv_name': '', 'name': '', 'type': 0,
            'adv_lat': None, 'adv_lon': None, 'last_advert': NOW}}
        assert emits(device) == [('pending_contact', '/chat', {
            'public_key': KEY, 'name': '', 'type': 0})]

    @pytest.mark.parametrize('flag', ['ignored', 'blocked'])
    def test_manual_mode_skips_ignored_and_blocked(self, device, db, manual, flag):
        device.mc.contacts_dirty = False
        db.upsert_contact(KEY, name='Kosu')     # ignore/block lists need the row (FK)
        if flag == 'ignored':
            db.set_contact_ignored(KEY, True)
        else:
            db.set_contact_blocked(KEY, True)
        before = counts(db)
        device.receive(advert())
        assert written(before, counts(db)) == {'advertisements': 1}
        assert device.mc.pending_contacts == {}
        assert emits(device) == []

    def test_manual_mode_device_contact_is_not_pending(self, device, db, manual):
        device.mc.contacts_dirty = False
        device.mc.add(contact(KEY, name='Kosu'))
        device.receive(advert())
        assert device.mc.pending_contacts == {}
        assert emits(device) == []

    def test_upsert_over_a_synced_device_contact(self, device, db):
        db.upsert_contact(KEY, name='Kosu', type=2, flags=1, out_path='aabb',
                          out_path_len=2, last_advert='1700000000', source='device',
                          is_protected=1)
        device.mc.contacts_dirty = False
        device.mc.add(contact(KEY, name='Kosu v2', type=2, flags=1, out_path='aabb',
                              out_path_len=2))
        device.receive(advert())
        # Was pinned_bug new-advert-resets-flags (fixed on dev, 3f998da): the
        # advert upsert passes no flags and upsert_contact now keeps the
        # stored ones. Path, source and protection survive as before.
        assert rows(db, 'contacts') == [contact_row(
            name='Kosu v2', flags=1, out_path='aabb', out_path_len=2,
            last_advert=str(NOW), adv_lat=0.0, adv_lon=0.0, source='device',
            is_protected=1)]

    def test_corrupted_coordinates_stay_in_the_advert_log(self, device, db):
        device.mc.contacts_dirty = False
        device.mc.add(contact(KEY, name='Kosu', adv_lat=1642.0, adv_lon=-1768.0))
        device.receive(advert())
        a = rows(db, 'advertisements', 'id')[0]
        c = rows(db, 'contacts')[0]
        # the raw advert log keeps what arrived; only the contact is sanitized
        assert (a['lat'], a['lon']) == (1642.0, -1768.0)
        assert (c['adv_lat'], c['adv_lon']) == (None, None)


# ----------------------------------------------------------------------------
# NEW_CONTACT
# ----------------------------------------------------------------------------

class TestNewContact:
    def test_golden_auto_mode(self, device, db):
        before = counts(db)
        device.receive(new_contact())

        assert written(before, counts(db)) == {'contacts': 1}
        # Was pinned_bug new-new-contact-drops-flags-path (fixed on dev,
        # 3f998da): the frame's flags and out_path are stored.
        assert rows(db, 'contacts') == [contact_row(
            source='device', flags=1, out_path='aabb', out_path_len=2)]
        assert emits(device) == []
        assert device.mc.pending_contacts == {}
        assert device.commands.calls == []

    def test_missing_last_advert_uses_the_server_clock(self, device, db):
        device.receive(new_contact(last_advert=0))
        assert rows(db, 'contacts')[0]['last_advert'] == str(NOW)

    def test_golden_manual_mode_first_seen(self, device, db, manual):
        before = counts(db)
        device.receive(new_contact())

        assert written(before, counts(db)) == {'contacts': 1}
        assert rows(db, 'contacts') == [contact_row(source='advert')]
        assert emits(device) == [('pending_contact', '/chat', {
            'public_key': KEY, 'name': 'Kosu', 'type': 2})]
        # the handler leaves mc.pending_contacts to the library
        assert device.mc.pending_contacts == {}

    def test_manual_mode_previously_known(self, device, db, manual):
        db.upsert_contact(KEY, name='Old name', type=2, source='advert', is_protected=1)
        device.receive(new_contact())
        assert rows(db, 'contacts') == [contact_row(source='advert', is_protected=1)]
        assert [e[0] for e in emits(device)] == ['pending_contact']

    def test_manual_mode_already_on_the_device(self, device, db, manual):
        # Flags and path come from the device's own record, not from the
        # advert frame (dev de044eb; before it the path was reset to empty).
        device.mc.add(contact(KEY, name='Kosu', flags=1, out_path='aabb', out_path_len=2))
        device.receive(new_contact())
        assert rows(db, 'contacts') == [contact_row(
            source='device', flags=1, out_path='aabb', out_path_len=2)]
        assert emits(device) == []

    def test_manual_mode_auto_ignore(self, device, db, manual):
        db.set_setting_json('auto_ignore_new_adverts', True)
        before = counts(db)
        device.receive(new_contact())

        assert written(before, counts(db)) == {'contacts': 1, 'ignored_contacts': 1}
        assert rows(db, 'contacts') == [contact_row(source='advert')]
        assert db.is_contact_ignored(KEY)
        assert emits(device) == []

    def test_auto_ignore_has_no_effect_without_manual_mode(self, device, db):
        db.set_setting_json('auto_ignore_new_adverts', True)
        device.receive(new_contact())
        assert not db.is_contact_ignored(KEY)
        assert rows(db, 'contacts')[0]['source'] == 'device'

    @pytest.mark.parametrize('mode', ['auto', 'manual'])
    @pytest.mark.parametrize('flag', ['ignored', 'blocked'])
    def test_ignored_or_blocked_only_refresh_the_cache(self, device, db, mode, flag):
        if mode == 'manual':
            db.set_setting_json('manual_add_contacts', True)
        db.upsert_contact(KEY, name='Old name', type=1)  # ignore/block lists need the row (FK)
        if flag == 'ignored':
            db.set_contact_ignored(KEY, True)
        else:
            db.set_contact_blocked(KEY, True)
        before = counts(db)
        device.receive(new_contact())

        assert written(before, counts(db)) == {}
        assert rows(db, 'contacts') == [contact_row(source='advert')]
        assert emits(device) == []

    def test_frame_without_key_is_dropped(self, device, db):
        before = counts(db)
        device.receive(new_contact(public_key=''))
        assert written(before, counts(db)) == {}
        assert emits(device) == []
