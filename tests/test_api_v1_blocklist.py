"""G4: the block list by name in /api/v1."""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from tests.conftest import signed_in_client  # noqa: E402

V1 = '/api/v1'
PK = 'c1' * 32
ADD, REMOVE = f'{V1}/blocklist/names', f'{V1}/blocklist/names/remove'


@pytest.fixture
def api(make_app, db):
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.insert_channel_message(1, 'Bot/1', 'spam', 1000)
    db.insert_channel_message(1, 'Kosu', 'hello', 1001)
    return signed_in_client(make_app())


def names(r):
    assert r.status_code == 200, r.get_json()
    return [n['name'] for n in r.get_json()['names']]


def texts(api):
    conv = next(c for c in api.get(f'{V1}/conversations').get_json()['conversations']
                if c['kind'] == 'channel')
    return [m['text'] for m in api.get(
        f"{V1}/conversations/{conv['id']}/messages").get_json()['messages']]


def events(db, since):
    return [(e['type'], e['id']) for e in db.read_events(since).events]


def test_block_and_unblock(api, db):
    start = db.event_cursor()
    for _ in range(2):
        r = api.post(ADD, json={'name': 'Bot/1'})
        assert names(r) == ['Bot/1']
    assert r.get_json()['names'][0]['since'] > 1_600_000_000
    assert events(db, start) == [('blocklist.changed', 'names')]
    assert texts(api) == ['hello']
    for _ in range(2):
        assert names(api.post(REMOVE, json={'name': 'Bot/1'})) == []
    assert texts(api) == ['spam', 'hello']


@pytest.mark.parametrize('name', ['/x', 'x/', '//', '/', '../x', 'remove', 'a/b'])
def test_slashes_are_part_of_the_name(api, name):
    assert names(api.post(ADD, json={'name': name})) == [name]
    assert names(api.post(REMOVE, json={'name': name})) == []


def test_blanks_do_not_count_and_the_rest_does(api):
    assert names(api.post(ADD, json={'name': ' Ala ma '})) == ['Ala ma']
    assert names(api.get(f'{V1}/blocklist')) == ['Ala ma']
    assert names(api.post(REMOVE, json={'name': 'ala ma'})) == ['Ala ma']
    assert names(api.post(REMOVE, json={'name': ' Ala ma '})) == []


@pytest.mark.parametrize('name', [' ', '', None, 5, 'x' * 65, 'a\x00b', '\ud800'])
def test_bad_names(api, db, name):
    start = db.event_cursor()
    assert api.post(ADD, json={'name': name}).status_code == 400
    if name in ('', None, 5, '\ud800'):
        assert api.post(REMOVE, json={'name': name}).status_code == 400
    for url in (ADD, REMOVE):
        assert api.post(url, json={}).status_code == 400
    assert events(db, start) == []


@pytest.mark.parametrize('name', ['x' * 200, ' spaced '])
def test_whatever_2x_listed_can_be_removed(api, db, name):
    db.set_name_blocked(name, True)
    assert names(api.post(REMOVE, json={'name': name})) == []


def test_blocked_contacts_are_listed(api, db):
    db.upsert_contact(PK, 'Kosu', type=1)
    assert api.patch(f'{V1}/contacts/{PK}', json={'blocked': True}).status_code == 200
    body = api.get(f'{V1}/blocklist').get_json()
    assert body['contacts'] == [{'public_key': PK, 'name': 'Kosu'}] and body['names'] == []
    assert texts(api) == ['spam']                 # its channel messages too


def test_the_2x_route_and_this_are_one_list(api):
    api.post('/api/contacts/block-name', json={'name': 'Kosu'})
    assert names(api.get(f'{V1}/blocklist')) == ['Kosu']
