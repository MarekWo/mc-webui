"""G4, J9: changing contacts and the pending contacts in /api/v1."""

import struct
import threading

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.services import contact_admin  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402
from tests.fakes import LOST, OK, SELF_PUBKEY, contact  # noqa: E402
from tests.test_api_v1_contract import matches_schema  # noqa: E402
from tests.v1_cases_contacts import (BUSY, CACHED, GUARDED, NOT_FOUND, PENDING, PK,  # noqa: E402
                                     fill)

V1 = '/api/v1'
NEW = 'ab' * 32
OTHER_RADIO = 'cd' * 32


@pytest.fixture
def radio(device, db):
    db.set_device_info(SELF_PUBKEY, 'Me')
    _, radio = fill(db, device)
    return radio


@pytest.fixture
def api(make_app, device, radio):
    app = make_app(manager=device.dm)
    client = signed_in_client(app)
    client.mc_app = app
    return client


def call(api, method, url, status=200, **kw):
    r = api.open(f'{V1}{url}', method=method, **kw)
    assert r.status_code == status, r.get_json()
    body = r.get_json()
    return body['error'] if status >= 400 else body


def get(api, key):
    return call(api, 'GET', f'/contacts/{key}')['contact']


def events(db, since):
    return [(e['type'], e['id']) for e in db.read_events(since).events]


# -- reading ------------------------------------------------------------------------------

def test_where_a_contact_is(api, db):
    listed = {c['public_key']: c for c in call(api, 'GET', '/contacts')['contacts']}
    assert {k: (c['on_device'], c['pending'], c['path'], c['hash_size'])
            for k, c in listed.items()} == {
        PK: (True, False, 'a1b2', 1), GUARDED: (True, False, '', None),
        CACHED: (False, False, None, None), PENDING: (False, True, None, None)}
    for key, c in listed.items():
        assert get(api, key) == c


def test_a_pending_contact_stored_as_device_is_not_on_the_radio(api, db, device):
    """The radio asks for approval, the stored setting says auto (J9)."""
    device.mc.pending_contacts[NEW] = contact(NEW, 'Anna')
    device.receive(Event(EventType.NEW_CONTACT, contact(NEW, 'Anna')))
    c = get(api, NEW)
    assert (c['source'], c['on_device'], c['pending']) == ('device', False, True)
    device.mc.contacts.clear()                  # no list of the radio: the rows decide
    assert get(api, NEW)['on_device'] is False and get(api, PK)['on_device'] is True


def test_the_list_takes_the_same_few_queries_however_long(api, db, monkeypatch):
    def queries():
        count, real = [0], db._provider.transaction

        def counting():
            count[0] += 1
            return real()
        with monkeypatch.context() as m:
            m.setattr(db._provider, 'transaction', counting)
            assert api.get(f'{V1}/contacts').status_code == 200
        return count[0]
    few = queries()
    for i in range(60):
        db.upsert_contact(f'{i:064x}', f'n{i}')
    assert queries() == few


# -- adding -------------------------------------------------------------------------------

def test_add_to_the_radio(api, db, device, radio):
    start = db.event_cursor()
    c = call(api, 'POST', '/contacts', 201,
             json={'public_key': NEW.upper(), 'name': ' Anna ', 'flags': 1})['contact']
    assert (c['name'], c['type'], c['flags'], c['on_device'], c['path'], c['source']) == \
        ('Anna', 1, 1, True, None, 'device')
    assert radio.table[NEW]['adv_name'] == 'Anna' and device.mc.contacts[NEW]['flags'] == 1
    assert events(db, start) == [('contact.changed', NEW)]
    again = call(api, 'POST', '/contacts', 409, json={'public_key': NEW, 'name': 'Anna'})
    assert again['code'] == 'contact_exists'


def test_a_cached_contact_goes_to_the_radio(api, radio):
    assert call(api, 'POST', '/contacts', 409, json={
        'public_key': CACHED, 'name': 'C', 'target': 'cache'})['code'] == 'contact_exists'
    c = call(api, 'POST', '/contacts', 201, json={'public_key': CACHED, 'name': 'C'})['contact']
    assert c['on_device'] and c['name'] == 'C'


def test_an_ignored_contact_stays_ignored(api, db):
    db.set_contact_ignored(CACHED, True)
    c = call(api, 'POST', '/contacts', 201, json={'public_key': CACHED, 'name': 'C'})['contact']
    assert c['on_device'] and c['ignored']


@pytest.mark.parametrize('body', [
    {}, [], {'public_key': NEW}, {'public_key': 'zz', 'name': 'x'}, {'public_key': NEW, 'name': ''},
    {'public_key': NEW, 'name': 'x' * 32}, {'public_key': NEW, 'name': 'a\nb'},
    {'public_key': NEW, 'name': 'x', 'type': 0}, {'public_key': NEW, 'name': 'x', 'type': True},
    {'public_key': NEW, 'name': 'x', 'flags': 256}, {'public_key': NEW, 'name': 'x', 'path': 'a'},
    {'public_key': NEW, 'name': 'x', 'path': 'aabb', 'hash_size': 4},
    {'public_key': NEW, 'name': 'x', 'hash_size': 1},
    {'public_key': NEW, 'name': 'x', 'target': 'moon'},
    {'public_key': NEW, 'name': 'x', 'target': 'cache', 'path': 'aa'},
    {'uri': 'meshcore://contact/add?name=x'}, {'uri': 'meshcore://zz'}, {'uri': 'x' * 2000},
    {'uri': 5}, {'uri': 'meshcore://1100', 'name': 'x'},
])
def test_a_bad_contact_changes_nothing(api, db, device, body):
    before = len(device.commands.calls)
    call(api, 'POST', '/contacts', 400, json=body)
    assert len(device.commands.calls) == before and db.get_contact(NEW) is None


def advert(name='Anna', kind=2, forge=False, lat=52.1, transport=False):
    from Crypto.PublicKey import ECC
    from Crypto.Signature import eddsa
    key = ECC.generate(curve='Ed25519')
    pub = key.public_key().export_key(format='raw')
    data = bytes([0x90 | kind]) + struct.pack('<ii', int(lat * 1e6), int(21.0 * 1e6)) \
        + name.encode()
    stamp = struct.pack('<I', 1764000000)
    signature = eddsa.new(key, 'rfc8032').sign(pub + stamp + data)
    if forge:
        data = data[:-1] + b'x'
    head = bytes([0x10]) + b'\x01\x02\x03\x04' if transport else bytes([0x11])
    return pub.hex(), 'meshcore://' + (head + b'\x00' + pub + stamp + signature + data).hex()


@pytest.mark.parametrize('transport', [False, True])
@pytest.mark.parametrize('target', ['device', 'cache'])
def test_a_signed_advert(api, target, transport):
    key, uri = advert(transport=transport)
    c = call(api, 'POST', '/contacts', 201, json={'uri': uri, 'target': target})['contact']
    assert (c['public_key'], c['name'], c['type'], c['lat'], c['lon'], c['last_advert']) == \
        (key, 'Anna', 2, 52.1, 21.0, 1764000000)
    assert c['on_device'] is (target == 'device')


def test_a_forged_or_cut_advert_is_refused(api):
    key, uri = advert(forge=True)
    assert 'signed' in call(api, 'POST', '/contacts', 400, json={'uri': uri})['message']
    for bad in (uri[:100], 'meshcore://11ff' + uri[15:], 'meshcore://2100' + '00' * 110):
        call(api, 'POST', '/contacts', 400, json={'uri': bad})


def test_a_lost_reply_is_settled_by_the_radio_itself(api, device, radio):
    real = radio._add_contact

    def lost(call):
        real(call)
        return LOST
    device.commands.reply('add_contact', lost)
    assert call(api, 'POST', '/contacts', 201, json={'public_key': NEW, 'name': 'A'})
    device.commands.reply('add_contact', OK)            # an OK of another command
    error = call(api, 'POST', '/contacts', 502, json={'public_key': 'ac' * 32, 'name': 'B'})
    assert error['code'] == 'radio_rejected'


def test_an_error_stores_nothing_and_a_repeat_works(api, db, device):
    device.commands.reply('add_contact', LOST)
    assert call(api, 'POST', '/contacts', 504, json={'public_key': NEW, 'name': 'A'})
    assert db.get_contact(NEW) is None and NEW not in device.mc.contacts
    call(api, 'POST', '/contacts', 201, json={'public_key': NEW, 'name': 'A'})


def swap_on(monkeypatch, db, method, action):
    """Run ``action`` inside the first ``db.<method>`` of the request."""
    real, done = getattr(db, method), []

    def wrapped(*a, **k):
        out = real(*a, **k)
        if not done:
            done.append(1)
            action()
        return out
    monkeypatch.setattr(db, method, wrapped)


@pytest.mark.parametrize('method,url,body', [
    ('POST', '/contacts', {'public_key': CACHED, 'name': 'C'}),
    ('POST', f'/contacts/{CACHED}/push', None),
    ('DELETE', f'/contacts/{PK}?scope=all', None),
    ('POST', f'/contacts/{PK}/share', None),
    ('PUT', f'/contacts/{PK}/path', {'path': 'aa'}),
    ('DELETE', f'/contacts/{PK}/path', None),
])
@pytest.mark.parametrize('what', ['radio', 'database'])
def test_another_radio_meanwhile(api, db, device, radio, tmp_path, monkeypatch, method, url,
                                 body, what):
    before = len(device.commands.calls)

    def swap():
        if what == 'radio':
            device.dm._self_info = {'public_key': OTHER_RADIO}
        else:
            db.db_path = tmp_path / 'other.db'
            db._init_db()
    swap_on(monkeypatch, db, 'get_contact', swap)
    assert call(api, method, url, 409, json=body)['code'] == 'radio_changed'
    assert len(device.commands.calls) == before


def test_a_swap_while_the_radio_answers_stores_nothing_in_the_other_file(
        api, db, device, tmp_path, monkeypatch):
    real = device.dm.execute

    def execute(coro, timeout=30):
        event = real(coro, timeout)
        if 'remove_contact' in device.commands.names() and db.db_path.name != 'other.db':
            db.db_path = tmp_path / 'other.db'
            db._init_db()
            db.upsert_contact(PK, 'Kosu', source='device')
        return event
    monkeypatch.setattr(device.dm, 'execute', execute)
    assert call(api, 'DELETE', f'/contacts/{PK}?scope=all', 409)['code'] == 'radio_changed'
    assert db.get_contact(PK)['source'] == 'device'


def test_the_send_lock_is_held(api, device, radio):
    held = []
    device.commands.reply('add_contact', lambda c: (
        held.append(device.dm._send_lock.locked()), radio._add_contact(c))[1])
    call(api, 'POST', '/contacts', 201, json={'public_key': NEW, 'name': 'A'})
    assert held == [True]


# -- the switches ---------------------------------------------------------------------------

def test_flags_are_one_change(api, db):
    start = db.event_cursor()
    c = call(api, 'PATCH', f'/contacts/{CACHED}',
             json={'protected': True, 'no_auto_flood': True})['contact']
    assert c['protected'] and c['no_auto_flood']
    assert events(db, start) == [('contact.changed', CACHED)]
    start = db.event_cursor()
    call(api, 'PATCH', f'/contacts/{CACHED}', json={'protected': True})
    assert events(db, start) == []


def test_ignored_and_blocked_exclude_each_other(api, db):
    url = f'/contacts/{CACHED}'
    assert call(api, 'PATCH', url, 400, json={'ignored': True, 'blocked': True})
    for field, other in (('ignored', 'blocked'), ('blocked', 'ignored'), ('ignored', 'blocked')):
        c = call(api, 'PATCH', url, json={field: True})['contact']
        assert c[field] and not c[other]
    c = call(api, 'PATCH', url, json={'ignored': False, 'blocked': False})['contact']
    assert not c['ignored'] and not c['blocked']


def test_blocking_takes_it_off_the_radio_and_hides_its_messages(api, db, device, radio):
    db.insert_direct_message(PK, 'in', 'psst', 1000)
    assert call(api, 'GET', f'/conversations/d:{PK}')
    c = call(api, 'PATCH', f'/contacts/{PK}', json={'blocked': True})['contact']
    assert c['blocked'] and not c['on_device'] and PK not in radio.table
    assert PK not in device.mc.contacts
    call(api, 'GET', f'/conversations/d:{PK}', 404)
    call(api, 'PATCH', f'/contacts/{PK}', json={'blocked': False})
    assert call(api, 'GET', f'/conversations/d:{PK}')


def test_a_radio_failure_leaves_the_switches_and_a_repeat_finishes(api, db, device, radio):
    radio.readable = False
    device.commands.reply('remove_contact', BUSY)
    error = call(api, 'PATCH', f'/contacts/{PK}', 502, json={'blocked': True})
    assert error['stored'] is True
    c = get(api, PK)
    assert c['blocked'] and c['on_device']
    c = call(api, 'PATCH', f'/contacts/{PK}', json={'blocked': True})['contact']
    assert c['blocked'] and not c['on_device'] and PK not in radio.table


def test_the_switches_work_without_the_radio(api, device):
    device.dm._connected = False
    assert call(api, 'PATCH', f'/contacts/{CACHED}', json={'blocked': True})['contact']['blocked']
    assert call(api, 'PATCH', f'/contacts/{PK}', json={'no_auto_flood': True})
    error = call(api, 'PATCH', f'/contacts/{PK}', 503, json={'ignored': True})
    assert (error['code'], error['stored']) == ('not_connected', True)


def test_a_protected_contact(api, db, radio):
    url = f'/contacts/{GUARDED}'
    for method, path, body in (('PATCH', url, {'blocked': True}),
                               ('PATCH', url, {'ignored': True}),
                               ('DELETE', f'{url}?scope=device', None),
                               ('DELETE', f'{url}?scope=cache', None),
                               ('DELETE', f'{url}?scope=all', None),
                               ('POST', f'{url}/move-to-cache', None)):
        assert call(api, method, path, 409, json=body)['code'] == 'protected'
    assert GUARDED in radio.table and not db.is_contact_blocked(GUARDED)
    c = call(api, 'PATCH', url, json={'protected': False, 'blocked': True})['contact']
    assert c['blocked'] and GUARDED not in radio.table
    assert call(api, 'PATCH', f'/contacts/{CACHED}', 409,
                json={'protected': True, 'ignored': True})['code'] == 'protected'
    assert not db.get_contact(CACHED)['is_protected']


@pytest.mark.parametrize('body', [{}, [], {'blocked': None}, {'blocked': 'yes'}, {'ignored': 1},
                                  {'name': 'x'}])
def test_a_bad_switch(api, db, body):
    start = db.event_cursor()
    call(api, 'PATCH', f'/contacts/{PK}', 400, json=body)
    assert events(db, start) == []


# -- removing ----------------------------------------------------------------------------------

def test_delete_scopes(api, db, radio):
    start = db.event_cursor()
    body = call(api, 'DELETE', f'/contacts/{PK}?scope=device')
    assert body['contact']['source'] == 'advert' and PK not in radio.table
    assert events(db, start) == [('contact.changed', PK)]
    assert call(api, 'DELETE', f'/contacts/{PK}?scope=device')      # a repeat is no error
    db.set_contact_blocked(PK, True)
    start = db.event_cursor()
    assert call(api, 'DELETE', f'/contacts/{PK}?scope=cache') == {
        'deleted': PK, 'scope': 'cache', 'contact': None}
    assert events(db, start) == [('contact.deleted', PK)]
    assert not db.is_contact_blocked(PK)
    call(api, 'DELETE', f'/contacts/{PK}?scope=cache', 404)
    call(api, 'DELETE', f'/contacts/{CACHED}', 400)


def test_gone_from_the_radio_already(api, db, radio):
    del radio.table[PK]                                # another app removed it
    call(api, 'DELETE', f'/contacts/{PK}?scope=all')
    assert db.get_contact(PK) is None


def test_a_failed_removal_forgets_nothing(api, db, device, radio):
    device.commands.reply('remove_contact', BUSY)
    assert call(api, 'DELETE', f'/contacts/{PK}?scope=all', 502)['code'] == 'radio_rejected'
    assert db.get_contact(PK)['source'] == 'device' and PK in device.mc.contacts
    assert get(api, PK)['on_device']


def test_push_and_move(api, db, device, radio):
    db.set_contact_flags(CACHED, 0x13)
    for _ in range(2):
        c = call(api, 'POST', f'/contacts/{CACHED}/push')['contact']
        assert c['on_device'] and c['flags'] == 0 and c['type'] == 2
    assert len(device.commands.called('add_contact')) == 1
    for _ in range(2):
        c = call(api, 'POST', f'/contacts/{CACHED}/move-to-cache')['contact']
        assert not c['on_device']
    assert len(device.commands.called('remove_contact')) == 1


def test_the_2x_contact_list_follows(api, device):
    names = [c['name'] for c in api.get('/api/contacts/detailed').get_json()['contacts']]
    assert 'Kosu' in names
    call(api, 'DELETE', f'/contacts/{PK}?scope=device')
    names = [c['name'] for c in api.get('/api/contacts/detailed').get_json()['contacts']]
    assert 'Kosu' not in names


# -- sharing ------------------------------------------------------------------------------------

def test_share_errors(api, device):
    device.commands.reply('share_contact', NOT_FOUND)
    assert call(api, 'POST', f'/contacts/{PK}/share', 409)['code'] == 'not_on_device'
    device.commands.reply('share_contact', Event(EventType.ERROR, {'error_code': 3}))
    assert call(api, 'POST', f'/contacts/{PK}/share', 502)['code'] == 'radio_rejected'


def test_the_link_needs_no_radio(api, db, device):
    device.dm._connected = False
    db.upsert_contact(NEW, 'A & B >ż', type=3)
    assert call(api, 'GET', f'/contacts/{NEW}/uri') == {
        'uri': f'meshcore://contact/add?name=A%20%26%20B%20%3E%C5%BC&public_key={NEW}&type=3',
        'card': f'<{NEW}:3:A & B ż>'}
    db.upsert_contact('ac' * 32)
    assert call(api, 'GET', f'/contacts/{"ac" * 32}/uri')['card'] is None
    from app.domain.contacts import parse_meshcore_uri
    uri = call(api, 'GET', f'/contacts/{NEW}/uri')['uri']
    assert parse_meshcore_uri(uri) == {'name': 'A & B >ż', 'public_key': NEW, 'type': 3}


# -- pending contacts ---------------------------------------------------------------------------

def hear(device, key=NEW, name='Anna', **kw):
    """NEW_CONTACT as the library and the app get it."""
    c = contact(key, name, **kw)
    device.mc.pending_contacts[key] = c
    device.receive(Event(EventType.NEW_CONTACT, c))


@pytest.mark.parametrize('manual', [True, False])
def test_becoming_pending_is_an_event_once(api, db, device, manual):
    db.set_setting_json('manual_add_contacts', manual)
    start = db.event_cursor()
    hear(device)
    assert ('contact.pending_changed', NEW) in events(db, start)
    start = db.event_cursor()
    hear(device)
    assert events(db, start) == []
    assert [c['public_key'] for c in call(api, 'GET', '/contacts/pending')['contacts']] == \
        [PENDING, NEW]


def test_ignored_and_known_contacts_are_not_pending(api, db, device):
    db.set_setting_json('manual_add_contacts', True)
    db.set_contact_ignored(CACHED, True)
    start = db.event_cursor()
    hear(device, CACHED, 'Cached')
    hear(device, PK, 'Kosu')
    db.set_setting_json('auto_ignore_new_adverts', True)
    hear(device, NEW)
    assert 'contact.pending_changed' not in [t for t, _ in events(db, start)]
    assert [c['public_key'] for c in call(api, 'GET', '/contacts/pending')['contacts']] == [PENDING]
    assert not get(api, CACHED)['pending'] and not get(api, NEW)['pending']


def approve(api, keys, status=202):
    body = call(api, 'POST', '/contacts/pending/approve', status, json={'public_keys': keys})
    if status != 202:
        return body
    op = api.mc_app.device_manager.operations.wait(body['operation']['id'], 10)
    return {o['public_key']: o['outcome'] for o in op.result['outcomes']}


def test_approve_tells_what_happened_to_each(api, db, device, radio):
    db.set_setting_json('manual_add_contacts', True)
    hear(device, 'a1' * 32, 'One')
    hear(device, 'a2' * 32, 'Two')
    hear(device, 'a3' * 32, 'Three', flags=0x10, out_path='aabb', out_path_len=2)
    device.commands.reply('add_contact', BUSY)
    start = db.event_cursor()
    got = approve(api, ['a1' * 32, 'a2' * 32, 'a3' * 32, PK, 'a9' * 32, 'a2' * 32])
    assert got == {'a1' * 32: 'radio_rejected', 'a2' * 32: 'approved', 'a3' * 32: 'approved',
                   PK: 'on_device', 'a9' * 32: 'not_pending'}
    log = events(db, start)
    assert ('contact.pending_changed', 'a2' * 32) in log and \
        ('contact.changed', 'a3' * 32) in log and ('contact.pending_changed', 'a1' * 32) not in log
    assert get(api, 'a3' * 32)['path'] == 'aabb' and radio.table['a3' * 32]['flags'] == 0
    assert get(api, 'a2' * 32)['on_device']
    assert get(api, 'a1' * 32)['pending']


def test_approve_stops_when_the_radio_is_full(api, device, radio):
    radio.room = 3
    keys = [f'a{i}' * 32 for i in range(4)]
    for i, key in enumerate(keys):
        hear(device, key, f'n{i}')
    assert list(approve(api, keys).values()) == ['approved'] + ['contacts_full'] * 3
    assert len(device.commands.called('add_contact')) == 2


def test_approve_stops_on_another_radio_or_none(api, device, radio):
    keys = [f'a{i}' * 32 for i in range(3)]
    for i, key in enumerate(keys):
        hear(device, key, f'n{i}')

    def leave(call_):
        out = radio._add_contact(call_)
        device.dm._self_info = {'public_key': OTHER_RADIO}
        return out
    device.commands.reply('add_contact', leave)
    assert list(approve(api, keys).values()) == ['approved', 'radio_changed', 'radio_changed']


def test_approve_reports_progress_and_can_be_cancelled(api, device, radio):
    frames = []
    device.bus.subscribe(lambda t, p: frames.append(p), topics=['operation.progress'])
    keys = [f'a{i}' * 32 for i in range(3)]
    for i, key in enumerate(keys):
        hear(device, key, f'n{i}')
    seen, gate, inside = [], threading.Event(), threading.Event()
    ops = api.mc_app.device_manager.operations
    real = ops.progress

    def progress(op, **info):
        seen.append((info['done'], info['total'], info['outcome']))
        inside.set()
        gate.wait(5)
        real(op, **info)
    ops.progress = progress
    op_id = call(api, 'POST', '/contacts/pending/approve', 202,
                 json={'public_keys': keys})['operation']['id']
    assert inside.wait(5)
    call(api, 'POST', f'/operations/{op_id}/cancel')
    gate.set()
    assert ops.wait(op_id, 10).state == 'cancelled'
    matches_schema('OperationProgress', frames[0])
    assert seen == [(1, 3, 'approved')] and keys[0] in radio.table and keys[1] not in radio.table


def test_reject(api, db, device):
    start = db.event_cursor()
    body = call(api, 'POST', '/contacts/pending/reject',
                json={'public_keys': [PENDING, PENDING.upper(), CACHED]})
    assert [o['outcome'] for o in body['outcomes']] == ['rejected', 'not_pending']
    assert events(db, start) == [('contact.pending_changed', PENDING)]
    assert PENDING not in device.mc.pending_contacts and db.get_contact(CACHED)
    assert device.commands.calls == []


def test_the_2x_routes_leave_the_events_too(api, db, device):
    start = db.event_cursor()
    assert api.post('/api/contacts/pending/reject', json={'public_key': PENDING}).status_code == 200
    hear(device, 'a1' * 32, 'One')
    hear(device, 'a2' * 32, 'Two')
    assert api.post('/api/contacts/pending/approve',
                    json={'public_key': 'a1' * 32}).status_code == 200
    assert api.post('/api/contacts/pending/clear').status_code == 200
    pending = [i for t, i in events(db, start) if t == 'contact.pending_changed']
    assert pending == [PENDING, 'a1' * 32, 'a2' * 32]


def test_clearing_many_is_one_event(api, db, device):
    for i in range(contact_admin.MAX_PENDING):
        device.mc.pending_contacts[f'{i:064x}'] = contact(f'{i:064x}', f'n{i}', last_advert=i)
    listed = call(api, 'GET', '/contacts/pending')['contacts']
    assert len(listed) == contact_admin.MAX_PENDING
    assert listed[0]['public_key'] == PENDING and listed[1]['last_advert'] == 499
    start = db.event_cursor()
    device.dm.clear_pending_contacts()
    assert events(db, start) == [('contact.pending_changed', '*')]


def test_a_reconnect_empties_the_list(api, db, device):
    device.dm.contacts.pending_reset()           # the first connect of this process
    start = db.event_cursor()
    device.dm.contacts.pending_reset()
    assert events(db, start) == []
    hear(device)
    start = db.event_cursor()
    device.dm.contacts.pending_reset()
    assert events(db, start) == [('contact.pending_changed', '*')]


def test_a_reconnect_also_tells_of_one_that_was_ignored_when_heard(api, db, device):
    """Lifting the ignore makes it pending without an event of its own kind
    (live, 2026-12-01: the list emptied at a reconnect and no event said so)."""
    device.dm.contacts.pending_reset()
    db.set_contact_ignored(PENDING, True)
    call(api, 'PATCH', f'/contacts/{PENDING}', json={'ignored': False})
    assert PENDING in [c['public_key'] for c in call(api, 'GET', '/contacts/pending')['contacts']]
    start = db.event_cursor()
    device.mc.pending_contacts.clear()
    device.dm.contacts.pending_reset()
    assert events(db, start) == [('contact.pending_changed', '*')]
    device.dm.contacts.pending_reset()
    assert len(events(db, start)) == 1


@pytest.mark.parametrize('keys', [None, [], 'x', ['zz'], [5], ['ab' * 32] * 101])
def test_bad_key_lists(api, keys):
    call(api, 'POST', '/contacts/pending/reject', 400, json={'public_keys': keys})
    approve(api, keys, 400)


def test_viewers_see_pending_contacts_and_their_events(make_app, device, db, radio):
    app = make_app(manager=device.dm, auth='on')
    app.auth.reset_password('owner password 1')
    token = app.auth.pair_with_password('owner password 1', 'v', role='viewer')['token']
    client = app.test_client()
    client.environ_base['HTTP_X_MC_TOKEN'] = token
    start = db.event_cursor()
    hear(device)
    assert len(client.get(f'{V1}/contacts/pending').get_json()['contacts']) == 2
    page = client.get(f'{V1}/sync?since={start}').get_json()
    assert 'contact.pending_changed' in [e['type'] for e in page['events']]
    assert client.post(f'{V1}/contacts/{PK}/push').status_code == 403


# -- security review of 42d9cb9 ---------------------------------------------------------------

def test_a_settings_change_moves_no_contact_write(api, db, device):
    """2.x forgets its cached SELF_INFO then: the radio is still the same."""
    device.commands.reply('send_appstart', LOST)
    assert device.dm.set_param('tx', '10')['success']
    device.dm._self_info = None
    call(api, 'POST', '/contacts', 201, json={'public_key': NEW, 'name': 'Anna'})


@pytest.mark.parametrize('bad', ['ab' * 15 + gap + 'ab' * 16 for gap in ('%20%20', '++', '%0a%0a')])
def test_a_key_in_a_link_is_checked_as_any_key(api, db, bad):
    uri = f'meshcore://contact/add?name=x&public_key={bad}'
    for target in ('device', 'cache'):
        call(api, 'POST', '/contacts', 400, json={'uri': uri, 'target': target})


def test_what_the_radio_holds_decides(api, db, device, radio):
    """Another app changed the radio: the list in memory is old."""
    radio.table[CACHED] = contact(CACHED, 'Cached', type=2)           # added there
    e = call(api, 'POST', '/contacts', 409, json={'public_key': CACHED, 'name': 'C'})
    assert e['code'] == 'contact_exists'
    assert call(api, 'DELETE', f'/contacts/{CACHED}?scope=cache', 409)['code'] == 'on_device'
    call(api, 'DELETE', f'/contacts/{CACHED}?scope=all')
    assert CACHED not in radio.table and db.get_contact(CACHED) is None
    del radio.table[PK]                                               # removed there
    call(api, 'POST', f'/contacts/{PK}/push')
    assert PK in radio.table


def test_delete_all_forgets_nothing_it_cannot_check(api, db, device, radio):
    radio.table[CACHED] = contact(CACHED, 'Cached', type=2)
    device.dm._connected = False
    call(api, 'DELETE', f'/contacts/{CACHED}?scope=all', 503)
    device.dm._connected = True
    radio.readable = False
    device.commands.reply('remove_contact', LOST)
    call(api, 'DELETE', f'/contacts/{CACHED}?scope=all', 504)
    assert db.get_contact(CACHED)


def test_a_block_during_a_push_wins(api, db, device, radio):
    """The push is past its check when the contact is blocked."""
    inside, go_on = threading.Event(), threading.Event()

    def slow(call_):
        inside.set()
        go_on.wait(5)
        return radio._add_contact(call_)
    device.commands.reply('add_contact', slow)
    done = {}

    def push():
        done['push'] = signed_in_client(api.mc_app).post(f'{V1}/contacts/{CACHED}/push').status_code

    def block():
        done['block'] = signed_in_client(api.mc_app).patch(
            f'{V1}/contacts/{CACHED}', json={'blocked': True}).status_code
    threads = [threading.Thread(target=push), threading.Thread(target=block)]
    threads[0].start()
    assert inside.wait(5)
    threads[1].start()
    for _ in range(500):
        if db.is_contact_blocked(CACHED):
            break
        threading.Event().wait(0.01)
    threading.Event().wait(0.1)
    go_on.set()
    for t in threads:
        t.join(10)
    assert done == {'push': 200, 'block': 200} and CACHED not in radio.table


@pytest.mark.parametrize('switch', ['blocked', 'ignored'])
def test_a_hidden_contact_is_not_pushed(api, db, radio, switch):
    call(api, 'PATCH', f'/contacts/{CACHED}', json={switch: True})
    assert call(api, 'POST', f'/contacts/{CACHED}/push', 409)['code'] == 'contact_hidden'
    assert CACHED not in radio.table


def test_approve_is_for_the_radio_of_the_request(api, db, device, radio):
    hear(device, 'a1' * 32, 'One')
    ops = api.mc_app.device_manager.operations
    real = ops.submit

    def later(kind, target, fn, **kw):
        device.dm._self_info = {'public_key': OTHER_RADIO}
        return real(kind, target, fn, **kw)
    ops.submit = later
    body = call(api, 'POST', '/contacts/pending/approve', 202,
                json={'public_keys': ['a1' * 32]})
    op = ops.wait(body['operation']['id'], 10)
    assert op.error_type == 'RadioChanged' or op.result == {
        'outcomes': [{'public_key': 'a1' * 32, 'outcome': 'radio_changed'}]}
    assert device.commands.called('add_contact') == []


def test_the_own_key_is_no_contact(api, db, device):
    uri = f'meshcore://contact/add?name=Me&public_key={SELF_PUBKEY}'
    for body in ({'public_key': SELF_PUBKEY.upper(), 'name': 'Me'}, {'uri': uri},
                 {'uri': uri, 'target': 'cache'}):
        assert call(api, 'POST', '/contacts', 409, json=body)['code'] == 'own_key'
    device.dm._connected = False
    assert call(api, 'POST', '/contacts', 409,
                json={'uri': uri, 'target': 'cache'})['code'] == 'own_key'
    assert db.get_contact(SELF_PUBKEY) is None
