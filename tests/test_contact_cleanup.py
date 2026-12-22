"""T30: contact cleanup on a database and the fake radio: what is kept back,
delete by key, the backup, cancel, the nightly job and its settings."""
import sqlite3
import time

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.domain.contact_cleanup import HOLDS  # noqa: E402
from app.services import contact_cleanup as service  # noqa: E402
from tests.fakes import LOST, contact  # noqa: E402
from tests.v1_cases_contacts import Radio  # noqa: E402

PREVIEW, DELETE = '/api/v1/contacts/cleanup/preview', '/api/v1/contacts/cleanup'


def key(n):
    return f'{n:04x}' * 16


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(service, 'BATCH_PAUSE', 0)
    monkeypatch.setattr(service, 'RADIO_PAUSE', 0)


def add(db, n, name=None, days=100, first_days=None, **kw):
    kw.setdefault('type', 1)
    db.upsert_contact(key(n), name or f'N{n}', **kw)

    def dates():
        with db._provider.transaction() as conn:
            conn.execute("UPDATE contacts SET last_seen = datetime('now', ?), "
                         "first_seen = datetime('now', ?) WHERE public_key = ?",
                         (f'-{days} days', f'-{days if first_days is None else first_days} days', key(n)))
    db.submit(dates).result()
    return key(n)


@pytest.fixture
def web(make_app, device, db):
    app = make_app(manager=device.dm, auth='off')
    app.device = device
    return app.test_client()


def preview(web, scope='cache', status=200, **filters):
    resp = web.post(PREVIEW, json={'scope': scope, 'filters': filters})
    assert resp.status_code == status, resp.get_json()
    return resp.get_json() if status == 200 else resp.get_json()['error']


def delete(web, scope, keys):
    resp = web.post(DELETE, json={'scope': scope, 'public_keys': keys})
    assert resp.status_code == 202, resp.get_json()
    op = resp.get_json()['operation']
    web.application.device.dm.operations.wait(op['id'], 20)
    return web.get(f"/api/v1/operations/{op['id']}").get_json()['operation']


def backups(db):
    return sorted(p.name for p in db.backup_dir.glob('*.pre-cleanup.db')) \
        if db.backup_dir.exists() else []


# -- preview ------------------------------------------------------------------------

def test_preview_says_why_how_far_and_since_when(web, db):
    db.set_device_info(public_key='ee' * 32, name='Me',
                       self_info='{"adv_lat": 50.06, "adv_lon": 19.94}')
    far = add(db, 1, 'Far', adv_lat=52.23, adv_lon=21.01)
    add(db, 2, 'Near', adv_lat=50.0, adv_lon=20.0)
    add(db, 3, 'Nowhere', adv_lat=0.0, adv_lon=0.0)
    body = preview(web, farther_than_km=200, not_heard_days=30)
    assert body['total'] == 1 and body['scope'] == 'cache'
    c = body['contacts'][0]
    assert c['public_key'] == far and 250 < c['distance_km'] < 256
    assert c['reasons'] == ['not_heard_days', 'farther_than_km']
    assert abs(c['last_seen'] - (time.time() - 100 * 86400)) < 60
    assert c['newer'] is None and c['on_device'] is False and c['ignored'] is False
    assert body['kept_back'] == {'total': 0, 'reasons': dict.fromkeys(HOLDS, 0)}
    assert [c['name'] for c in preview(web, no_position=True)['contacts']] == ['Nowhere']


@pytest.mark.parametrize('info', [None, '{"adv_lat": 0, "adv_lon": 0}', '{"adv_lat": 999, "adv_lon": 1}',
                                  '[]', 'x'])
def test_distance_without_an_own_position(web, db, info):
    if info:
        db.set_device_info(public_key='ee' * 32, name='Me', self_info=info)
    add(db, 1, adv_lat=52.23, adv_lon=21.01)
    assert preview(web, status=409, farther_than_km=1)['code'] == 'own_position_unknown'


@pytest.mark.parametrize('filters, field, reason', [
    ({}, 'filters', 'no_filter'),
    ({'types': [1, 2, 3, 4]}, 'filters', 'no_filter'),
    ({'name_contains': '', 'same_name': False, 'not_heard_days': None}, 'filters', 'no_filter'),
    ({'no_position': True, 'farther_than_km': 5}, 'filters.no_position', 'exclusive'),
    ({'not_herd_days': 5, 'types': [1]}, 'filters.not_herd_days', 'unknown'),
    ({'advert_days': 5}, 'filters.advert_days', 'unknown'),
    ({'not_heard_days': 0}, 'filters.not_heard_days', 'invalid'),
    ({'not_heard_days': True}, 'filters.not_heard_days', 'invalid'),
    ({'types': []}, 'filters.types', 'invalid'),
    ({'types': [5]}, 'filters.types', 'invalid'),
    ({'types': [[1]]}, 'filters.types', 'invalid'),
    ({'farther_than_km': -1}, 'filters.farther_than_km', 'invalid'),
    ({'same_name': 1}, 'filters.same_name', 'invalid'),
    ({'name_contains': ' '}, 'filters.name_contains', 'invalid')])
def test_bad_filters(web, filters, field, reason):
    err = preview(web, status=400, **filters)
    assert (err['field'], err['reason']) == (field, reason)


def test_bad_scope(web):
    for scope in (None, 'both', ['cache']):
        resp = web.post(PREVIEW, json={'scope': scope, 'filters': {'types': [1]}})
        assert resp.status_code == 400 and resp.get_json()['error']['field'] == 'scope'


def test_a_contact_first_heard_today_is_not_heard_on_one_day_only(web, db):
    add(db, 1, 'Today', days=0)
    add(db, 2, 'Once', days=5)
    add(db, 3, 'Often', days=5, first_days=9)
    assert [c['name'] for c in preview(web, heard_one_day=True)['contacts']] == ['Once']


def test_an_unreadable_date_never_matches(web, db):
    add(db, 1)

    def spoil():
        with db._provider.transaction() as conn:
            conn.execute("UPDATE contacts SET last_seen = ''")
    db.submit(spoil).result()
    assert preview(web, not_heard_days=1)['total'] == 0
    assert preview(web, heard_one_day=True)['total'] == 0


# -- what is never deleted --------------------------------------------------------------

def held(db):
    """One contact per reason, and Plain."""
    add(db, 1, 'protected', is_protected=1)
    add(db, 2, 'direct_messages')
    db.insert_direct_message(key(2), 'in', 'hi', 100)
    add(db, 3, 'my_repeater', type=2)
    db.add_repeater(key(3))
    add(db, 0xab04, 'saved_path', type=2)
    add(db, 0xbb05, 'Plain')
    db.add_contact_path(key(2), 'ab04', 2)
    add(db, 6, 'room', type=3)
    db.update_room_login(key(6), 100, 'guest', None)
    add(db, 7, 'blocked')
    db.set_contact_blocked(key(7), True)
    add(db, 8, 'favourite', flags=0x05)
    add(db, 10, 'own_paths', flags=0x04)
    db.add_contact_path(key(10), 'ffff', 2)
    return {'protected': key(1), 'direct_messages': key(2), 'my_repeater': key(3),
            'saved_path': key(0xab04), 'room': key(6), 'blocked': key(7),
            'favourite': key(8), 'own_paths': key(10)}


def test_kept_back_in_the_preview_and_again_at_the_delete(web, db):
    kept = held(db)
    assert set(kept) == set(HOLDS)
    body = preview(web, not_heard_days=1)
    assert [c['name'] for c in body['contacts']] == ['Plain']
    assert body['kept_back'] == {'total': 8, 'reasons': {**dict.fromkeys(HOLDS, 1), 'own_paths': 2}}
    done = delete(web, 'cache', [*kept.values(), key(0xbb05), key(9)])
    result = done['result']
    assert done['state'] == 'succeeded' and result['deleted'] == 1 and result['failed'] == 9
    assert {f['public_key']: f['outcome'] for f in result['failures']} == {
        **{k: reason for reason, k in kept.items()}, key(9): 'not_found'}
    assert {c['public_key'] for c in db.get_contacts()} == set(kept.values())


def test_a_favourite_stays_one_after_it_left_the_radio(web, db, device):
    fav = add(db, 1, source='device', flags=1)
    Radio(device, contact(fav, flags=1))
    assert web.post(f'/api/v1/contacts/{fav}/move-to-cache').status_code == 200
    assert preview(web, not_heard_days=1)['kept_back']['reasons']['favourite'] == 1


def test_kept_back_also_on_the_radio(web, db, device):
    kept = held(db)
    radio = Radio(device, *(contact(k) for k in kept.values()))
    result = delete(web, 'all', list(kept.values()))['result']
    assert result['deleted'] == 0 and result['backup'] is None
    assert set(radio.table) == set(kept.values()) and backups(db) == []


def test_kept_back_when_it_changes_during_the_delete(web, db, monkeypatch):
    """The look at the exclusions and the delete are one transaction."""
    keys = [add(db, n) for n in (1, 2)]
    real = db.pre_cleanup_backup

    def backup():
        db.set_contact_protected(keys[0], True)
        return real()
    monkeypatch.setattr(db, 'pre_cleanup_backup', backup)
    assert delete(web, 'cache', keys)['result']['outcomes'] == {'protected': 1, 'deleted': 1}
    assert db.get_contact(keys[0]) is not None


# -- delete -----------------------------------------------------------------------------

def test_only_the_given_keys_go_after_a_backup(web, db):
    keys = [add(db, n) for n in range(1, 6)]
    start = db.event_cursor()
    done = delete(web, 'cache', keys[:3] + keys[:1])
    result = done['result']
    assert result['outcomes'] == {'deleted': 3} and result['failures'] == []
    assert {c['public_key'] for c in db.get_contacts()} == set(keys[3:])
    assert backups(db) == [result['backup']]
    with sqlite3.connect(db.backup_dir / result['backup']) as conn:
        assert conn.execute('SELECT count(*) FROM contacts').fetchone()[0] == 5
    assert [(e['type'], e['id']) for e in db.read_events(start).events
            if e['type'].startswith('contact')] == [('contact.deleted', k) for k in keys[:3]]
    assert done['progress'] == {'phase': 'delete', 'done': 3, 'total': 3, 'deleted': 3, 'failed': 0}


def test_a_failed_backup_deletes_nothing(web, db, monkeypatch):
    keys = [add(db, 1)]

    def full():
        raise OSError('disk full')
    monkeypatch.setattr(db, 'pre_cleanup_backup', full)
    done = delete(web, 'cache', keys)
    assert done['state'] == 'failed' and 'disk full' in done['error']
    assert db.get_contact(keys[0]) is not None


def test_scope_decides_what_happens(web, db, device):
    on, off = add(db, 1, source='device'), add(db, 2)
    radio = Radio(device, contact(on))
    assert delete(web, 'cache', [on])['result']['outcomes'] == {'on_device': 1}
    assert delete(web, 'device', [off])['result']['outcomes'] == {'not_on_device': 1}
    assert on in radio.table and db.get_contact(off)
    assert delete(web, 'device', [on])['result']['deleted'] == 1
    assert radio.table == {} and db.get_contact(on)['source'] == 'advert'
    radio._add_contact(type('C', (), {'args': [contact(on)]}))
    device.mc.add(contact(on))
    assert delete(web, 'all', [on, off])['result']['deleted'] == 2
    assert radio.table == {} and db.get_contacts() == []


def test_a_radio_that_stops_answering(web, db, device, monkeypatch):
    monkeypatch.setattr(service, 'MAX_TIMEOUTS', 2)
    keys = [add(db, n, source='device') for n in range(1, 6)]
    radio = Radio(device, *(contact(k) for k in keys))
    radio.readable = False
    device.commands.default('remove_contact', LOST)
    result = delete(web, 'device', keys)['result']
    assert result['outcomes'] == {'radio_timeout': 5} and len(radio.table) == 5
    assert len(device.commands.called('remove_contact')) == 2


def test_cancel_between_batches(web, db, device, monkeypatch):
    monkeypatch.setattr(service, 'BATCH', 2)
    keys = [add(db, n) for n in range(1, 8)]
    real = db.forget_contacts

    def forget(part):
        for op in device.dm.operations.active():
            device.dm.operations.cancel(op['id'])
        return real(part)
    monkeypatch.setattr(db, 'forget_contacts', forget)
    done = delete(web, 'cache', keys)
    assert done['state'] == 'cancelled' and done['result'] is None
    assert done['progress']['deleted'] == 2 and len(db.get_contacts()) == 5


def test_one_at_a_time_and_the_radio_when_needed(web, db, device, monkeypatch):
    import threading
    gate = threading.Event()
    real = db.pre_cleanup_backup
    monkeypatch.setattr(db, 'pre_cleanup_backup', lambda: (gate.wait(10), real())[1])
    keys = [add(db, n) for n in (1, 2)]
    first = web.post(DELETE, json={'scope': 'cache', 'public_keys': keys[:1]})
    second = web.post(DELETE, json={'scope': 'cache', 'public_keys': keys[1:]})
    gate.set()
    assert (first.status_code, second.status_code) == (202, 429)
    device.dm.operations.wait(first.get_json()['operation']['id'], 10)
    db.set_device_info(public_key=device.dm.radio_key, name='Me', self_info='{}')
    device.dm._connected = False
    for scope in ('device', 'all'):
        resp = web.post(DELETE, json={'scope': scope, 'public_keys': keys})
        assert resp.status_code == 503, scope
    assert delete(web, 'cache', keys)['result']['outcomes'] == {'not_found': 1, 'deleted': 1}


def test_bad_deletes(web):
    for body in ({}, {'scope': 'cache'}, {'scope': 'cache', 'public_keys': []},
                 {'scope': 'cache', 'public_keys': ['ab']}, {'public_keys': [key(1)]},
                 {'scope': 'cache', 'public_keys': [key(1)] * 10001}):
        assert web.post(DELETE, json=body).status_code == 400, str(body)[:80]


def test_backups_are_few(web, db, monkeypatch):
    from app.storage.backup import pre_cleanup_backup
    db.backup_dir.mkdir(parents=True, exist_ok=True)
    for day in range(1, 5):
        (db.backup_dir / f'{db.db_path.stem}.2026-01-0{day}_010000.pre-cleanup.db').write_bytes(b'x')
    newest = pre_cleanup_backup(db.db_path, db.backup_dir)
    assert len(backups(db)) == 3 and backups(db)[-1] == newest.name


def test_a_large_list_stays_quick(web, db, device):
    def fill():
        with db._provider.transaction() as conn:
            conn.executemany(
                "INSERT INTO contacts (public_key, name, type, adv_lat, adv_lon, last_seen) "
                "VALUES (?, ?, 2, 52.0, 21.0, datetime('now', '-200 days'))",
                [(key(n), f'R{n % 900}') for n in range(6500)])
    db.submit(fill).result()
    db.set_device_info(public_key='ee' * 32, name='Me',
                       self_info='{"adv_lat": 50.06, "adv_lon": 19.94}')
    started = time.monotonic()
    body = preview(web, not_heard_days=180, farther_than_km=10)
    assert body['total'] == 6500 and time.monotonic() - started < 5
    result = delete(web, 'cache', [c['public_key'] for c in body['contacts']])['result']
    assert result['deleted'] == 6500 and db.get_contacts() == []


# -- the nightly job ------------------------------------------------------------------

SETTINGS = '/api/contacts/cleanup-settings'


def test_off_by_default(web, db, device):
    add(db, 1)
    got = web.get(SETTINGS).get_json()
    assert got['settings'] == {'enabled': False, 'hour': 1, 'scope': 'device', 'paused': False,
                               'filters': {'types': [1, 2, 3, 4], 'not_heard_days': 30}}
    assert device.dm.contact_cleanup.nightly() is None and db.get_contact(key(1))


def test_nightly_uses_the_same_rules(web, db, device):
    kept = held(db)
    resp = web.post(SETTINGS, json={'enabled': True, 'hour': 4, 'scope': 'cache',
                                    'filters': {'not_heard_days': 30}})
    assert resp.status_code == 200, resp.get_json()
    result = device.dm.contact_cleanup.nightly()
    assert result['deleted'] == 1 and len(backups(db)) == 1
    assert {c['public_key'] for c in db.get_contacts()} == set(kept.values())
    assert device.dm.contact_cleanup.nightly()['deleted'] == 0 and len(backups(db)) == 1


@pytest.mark.parametrize('body, reason', [
    ({'enabled': True, 'filters': {'same_name': True}}, 'required'),
    ({'filters': {}}, 'no_filter'), ({'hour': 24}, 'invalid'), ({'scope': 'x'}, 'invalid'),
    ({'enabled': 1}, 'invalid'), ({'enabled': True, 'days': 5, 'date_field': 'last_advert'}, None)])
def test_bad_settings_change_nothing(web, body, reason):
    before = web.get(SETTINGS).get_json()
    resp = web.post(SETTINGS, json=body)
    assert resp.status_code == 400 and resp.get_json()['reason'] == reason
    assert web.get(SETTINGS).get_json() == before


def test_settings_of_2x_by_lastmod_are_paused(web, db, device):
    db.set_setting_json('cleanup_settings', {'enabled': True, 'types': [1, 2, 3, 4], 'days': 1,
                                             'date_field': 'lastmod', 'name_filter': '', 'hour': 5})
    key1 = add(db, 1, source='device')
    Radio(device, contact(key1))
    got = web.get(SETTINGS).get_json()['settings']
    assert got['paused'] is True and got['enabled'] is False and got['hour'] == 5
    assert device.dm.contact_cleanup.nightly() is None
    resp = web.post(SETTINGS, json={'enabled': True})       # the owner looked at it
    assert resp.get_json()['settings']['paused'] is False
    assert db.get_setting_json('cleanup_settings')['enabled'] is False      # for a downgrade
    assert device.dm.contact_cleanup.nightly()['deleted'] == 1


def test_settings_of_2x_by_last_advert_keep_their_condition(web, db, device):
    db.set_setting_json('cleanup_settings', {'enabled': True, 'types': [1], 'days': 30,
                                             'date_field': 'last_advert', 'name_filter': '', 'hour': 5})
    fresh = add(db, 1, source='device', last_advert=str(int(time.time()) + 999999))
    stale = add(db, 2, source='device', last_advert='1600000000')
    radio = Radio(device, contact(fresh), contact(stale))
    assert web.post(SETTINGS, json={'hour': 6}).status_code == 200      # not the filters
    assert device.dm.contact_cleanup.nightly()['deleted'] == 1 and list(radio.table) == [fresh]
    web.post(SETTINGS, json={'filters': {'not_heard_days': 30}})
    assert device.dm.contact_cleanup.nightly()['deleted'] == 1 and radio.table == {}


def test_the_job_runs_the_service(web, db, monkeypatch):
    from app.archiver import manager
    monkeypatch.setattr(manager, '_app', web.application)
    add(db, 1)
    web.post(SETTINGS, json={'enabled': True, 'scope': 'cache'})
    manager._cleanup_job()
    assert db.get_contacts() == []


def test_nightly_settings_on_v1_tell_the_clients(web, db):
    url = '/api/v1/contacts/cleanup/settings'
    assert web.patch(url, json={}).status_code == 400
    start = db.event_cursor()
    assert web.patch(url, json={'hour': 7}).get_json()['settings']['hour'] == 7
    assert [(e['type'], e['id']) for e in db.read_events(start).events] == [
        ('setting.changed', 'contact_cleanup')]
    got = web.get(url).get_json()['settings']
    assert got.pop('timezone') and got == web.get(SETTINGS).get_json()['settings']
