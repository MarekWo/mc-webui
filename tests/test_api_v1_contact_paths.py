"""G4, J5, J8, J10: the saved paths of a contact and its path on the radio."""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from tests.conftest import signed_in_client  # noqa: E402
from tests.fakes import LOST, REFUSED, SELF_PUBKEY, contact, path_update  # noqa: E402
from tests.v1_cases_contacts import BUSY, CACHED, PK, fill  # noqa: E402

V1 = '/api/v1'
KOSU = f'{V1}/contacts/{PK}'


@pytest.fixture
def filled(device, db):
    db.set_device_info(SELF_PUBKEY, 'Me')
    return fill(db, device)


@pytest.fixture
def ids(filled):
    return filled[0]


@pytest.fixture
def radio(filled):
    return filled[1]


@pytest.fixture
def api(make_app, device, filled):
    return signed_in_client(make_app(manager=device.dm))


def call(api, method, url, status=200, **kw):
    r = api.open(url, method=method, **kw)
    assert r.status_code == status, r.get_json()
    body = r.get_json()
    return body['error'] if status >= 400 else body


def events(db, since):
    return [(e['type'], e['kind'], e['id']) for e in db.read_events(since).events]


CHANGED = ('contact.paths_changed', 'contact', PK)


# -- saved paths --------------------------------------------------------------------------

def test_every_change_names_the_contact(api, db, ids):
    def after(method, url, status=200, **kw):
        start = db.event_cursor()
        call(api, method, url, status, **kw)
        return events(db, start)
    assert after('POST', f'{KOSU}/paths', 201, json={'path': 'dd'}) == [CHANGED]
    assert after('PATCH', f"{KOSU}/paths/{ids['p1']}", json={'label': 'x'}) == [CHANGED]
    assert after('PUT', f'{KOSU}/paths/order', json={
        'ids': [p['id'] for p in reversed(db.get_contact_paths(PK))]}) == [CHANGED]
    assert after('DELETE', f"{KOSU}/paths/{ids['p1']}") == [CHANGED]
    assert after('DELETE', f'{KOSU}/paths') == [CHANGED]
    assert after('DELETE', f'{KOSU}/paths') == []           # nothing to delete


def test_the_2x_routes_name_it_too(api, db, ids):
    start = db.event_cursor()
    url = f"/api/contacts/{PK}/paths/{ids['p2']}"
    assert api.put(url, json={'label': 'x'}).status_code == 200
    assert api.delete(url).status_code == 200
    assert events(db, start) == [CHANGED]                    # coalesced


def test_a_path_of_another_contact_is_not_there(api, db, ids):
    foreign = f"{KOSU}/paths/{ids['foreign']}"
    start = db.event_cursor()
    call(api, 'PATCH', foreign, 404, json={'label': 'x', 'primary': True})
    call(api, 'DELETE', foreign, 404)
    call(api, 'POST', f'{foreign}/apply', 404)
    call(api, 'DELETE', f'{KOSU}/paths/{2 ** 70}', 404)
    call(api, 'DELETE', f'{KOSU}/paths/0', 404)
    assert events(db, start) == [] and len(db.get_contact_paths(CACHED)) == 1
    assert db.get_contact_paths(PK)[0]['is_primary']


BAD = [{'path': ''}, {'path': 'abc'}, {'path': 'zz'}, {'path': 5}, {'path': 'aa' * 64, 'hash_size': 1},
       {'path': 'aabb', 'hash_size': 3}, {'path': 'aa', 'hash_size': 0},
       {'path': 'aa', 'hash_size': True}, {'path': 'aa' * 66, 'hash_size': 2},
       {'path': 'dd', 'label': 'x' * 51}, {'path': 'dd', 'label': 5}, {'path': 'dd', 'primary': 1},
       {'path': 'a a'}, {'path': 'dd', 'label': '\ud800'}]


@pytest.mark.parametrize('body', BAD + [{}, []])
def test_bad_paths(api, db, ids, body):
    start = db.event_cursor()
    call(api, 'POST', f'{KOSU}/paths', 400, json=body)
    call(api, 'PATCH', f"{KOSU}/paths/{ids['p2']}", 400, json=body)
    assert events(db, start) == []


def test_patch(api, db, ids):
    url = f"{KOSU}/paths/{ids['p2']}"
    assert call(api, 'PATCH', url, json={'path': 'DDEE', 'hash_size': 1})['path']['path'] == 'ddee'
    call(api, 'PATCH', url, json={'hash_size': 2})            # its own route is no duplicate
    call(api, 'PATCH', url, json={'path': None, 'hash_size': None, 'label': None}, status=200)
    assert call(api, 'PATCH', url, json={'primary': True})['path']['primary']
    assert [p['is_primary'] for p in db.get_contact_paths(PK)] == [0, 1]
    assert not call(api, 'PATCH', url, json={'primary': False})['path']['primary']
    error = call(api, 'PATCH', url, 409, json={'path': 'a1b2', 'hash_size': 1})
    assert error['code'] == 'duplicate_path'


def test_a_duplicate_from_elsewhere_meanwhile(api, db, monkeypatch):
    monkeypatch.setattr(db, 'find_contact_path', lambda *a, **k: None)
    assert call(api, 'POST', f'{KOSU}/paths', 409, json={'path': 'a1b2'})['code'] == 'duplicate_path'


@pytest.mark.parametrize('body', [{}, {'ids': 5}, {'ids': ['1']}, {'ids': [True]}, {'ids': []}])
def test_a_bad_order(api, body):
    call(api, 'PUT', f'{KOSU}/paths/order', 400, json=body)


# -- the path on the radio (J5) -------------------------------------------------------------

def test_set_reset_apply(api, db, device, radio, ids):
    start = db.event_cursor()
    c = call(api, 'PUT', f'{KOSU}/path', json={'path': 'DDEEFF', 'hash_size': 3})['contact']
    assert (c['path'], c['hash_size'], c['out_path_len']) == ('ddeeff', 3, 1)
    assert events(db, start) == [('contact.changed', 'contact', PK)]
    assert radio.table[PK]['out_path'] == 'ddeeff' and device.mc.contacts[PK]['out_path_len'] == 1
    c = call(api, 'PUT', f'{KOSU}/path', json={'path': ''})['contact']
    assert (c['path'], c['hash_size'], c['out_path_len']) == ('', None, 0)
    c = call(api, 'DELETE', f'{KOSU}/path')['contact']
    assert (c['path'], c['out_path_len']) == (None, -1)
    c = call(api, 'POST', f"{KOSU}/paths/{ids['p1']}/apply")['contact']
    assert (c['path'], c['hash_size']) == ('a1b2', 1)
    assert call(api, 'GET', KOSU)['contact'] == c


def test_what_else_the_radio_stores_stays(api, device, radio):
    """The whole contact is written: from the radio's own record, not the memory."""
    radio.table[PK].update(flags=0x13, adv_name='Kosu 2')
    call(api, 'PUT', f'{KOSU}/path', json={'path': 'aa'})
    assert (radio.table[PK]['flags'], radio.table[PK]['adv_name']) == (0x13, 'Kosu 2')


def test_a_lost_reply_is_settled_by_the_radio_itself(api, db, device, radio):
    real = radio._change_contact_path
    device.commands.reply('change_contact_path', lambda c: (real(c), LOST)[1])
    assert call(api, 'PUT', f'{KOSU}/path', json={'path': 'aa'})['contact']['path'] == 'aa'
    device.commands.reply('change_contact_path', Event(EventType.OK, {}))    # of another command
    assert call(api, 'PUT', f'{KOSU}/path', 502, json={'path': 'bb'})
    assert db.get_contact(PK)['out_path'] == 'aa'


@pytest.mark.parametrize('method,body', [('PUT', {'path': 'bb'}), ('DELETE', None)])
def test_a_refusal_changes_nothing(api, db, device, radio, method, body):
    start = db.event_cursor()
    command = 'change_contact_path' if method == 'PUT' else 'reset_path'

    def refuse(c):
        device.mc.contacts[PK].update(out_path='', out_path_len=-1)      # the library, beforehand
        return BUSY
    device.commands.reply(command, refuse)
    assert call(api, method, f'{KOSU}/path', 502, json=body)['code'] == 'radio_rejected'
    assert events(db, start) == [] and device.mc.contacts[PK]['out_path'] == 'a1b2'
    assert call(api, 'GET', KOSU)['contact']['path'] == 'a1b2'


def test_gone_from_the_radio(api, device, radio):
    del radio.table[PK]
    assert call(api, 'PUT', f'{KOSU}/path', 409, json={'path': 'aa'})['code'] == 'not_on_device'
    assert device.commands.called('change_contact_path') == []


@pytest.mark.parametrize('body', [{}, {'path': None}, {'path': 'abc'}, {'path': 'aa' * 64},
                                  {'path': 'aa', 'hash_size': 2}, {'path': '', 'hash_size': 9}])
def test_bad_device_paths(api, device, body):
    call(api, 'PUT', f'{KOSU}/path', 400, json=body)
    assert device.commands.calls == []


def test_the_2x_routes_store_it_too(api, db, device, ids):
    def after(url):
        start = db.event_cursor()
        assert api.post(f'/api/contacts/{PK}/paths/{url}').status_code == 200
        row = db.get_contact(PK)
        return (row['out_path'], row['out_path_len']), events(db, start)
    changed = [('contact.changed', 'contact', PK)]
    assert after('reset_flood') == (('', -1), changed)
    assert after(f"{ids['p2']}/apply") == (('c3d4e5f6', 2), changed)
    assert after('set_direct') == (('', 0), changed)
    device.commands.reply('reset_path', REFUSED)             # 2.x does not look at the reply
    assert after('reset_flood') == (('', 0), [])


def test_a_path_update_of_the_radio_is_stored(api, db, device):
    start = db.event_cursor()
    device.mc.contacts[PK].update(out_path='c3d4', out_path_len=1, out_path_hash_mode=1)
    device.receive(path_update(PK))
    c = call(api, 'GET', KOSU)['contact']
    assert (c['path'], c['hash_size']) == ('c3d4', 2)
    assert ('contact.changed', 'contact', PK) in events(db, start)


def test_retries_that_change_the_path_store_it(db, device, radio):
    from tests.test_dm_retry_characterization import path_changes
    device.commands.default('send_msg', device.commands._builtin_default)
    assert device.dm.send_dm(PK, 'hi')['success']
    device.settle()
    assert path_changes(device)[-1] == ('a1b2', 0)           # the primary path is back
    assert db.get_contact(PK)['out_path'] == 'a1b2'


def test_a_sync_of_the_radio_brings_flood_and_direct(db, device):
    device.mc.add(contact(PK, 'Kosu', out_path='', out_path_len=0))
    device.dm._sync_contacts_to_db()
    assert (db.get_contact(PK)['out_path'], db.get_contact(PK)['out_path_len']) == ('', 0)
