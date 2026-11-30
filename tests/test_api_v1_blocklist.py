"""G4: the block list by name in /api/v1."""

from urllib.parse import quote

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from tests.conftest import signed_in_client  # noqa: E402

V1 = '/api/v1'
PK = 'c1' * 32


@pytest.fixture
def api(make_app, db):
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.insert_channel_message(1, 'Bot/1', 'spam', 1000)
    db.insert_channel_message(1, 'Kosu', 'hello', 1001)
    return signed_in_client(make_app())


def names(body):
    return [n['name'] for n in body['names']]


def texts(api):
    conv = next(c for c in api.get(f'{V1}/conversations').get_json()['conversations']
                if c['kind'] == 'channel')
    return [m['text'] for m in api.get(
        f"{V1}/conversations/{conv['id']}/messages").get_json()['messages']]


def events(db, since):
    return [(e['type'], e['id']) for e in db.read_events(since).events]


def test_block_and_unblock(api, db):
    start = db.event_cursor()
    url = f'{V1}/blocklist/names/{quote("Bot/1", safe="")}'
    for _ in range(2):
        r = api.put(url)
        assert r.status_code == 200 and names(r.get_json()) == ['Bot/1']
    assert r.get_json()['names'][0]['since'] > 1_600_000_000
    assert events(db, start) == [('blocklist.changed', 'names')]
    assert texts(api) == ['hello']
    for _ in range(2):
        r = api.delete(url)
        assert r.status_code == 200 and names(r.get_json()) == []
    assert texts(api) == ['spam', 'hello']


def test_blanks_do_not_count_and_the_rest_does(api):
    assert names(api.put(f'{V1}/blocklist/names/%20Ala%20ma%20').get_json()) == ['Ala ma']
    assert names(api.get(f'{V1}/blocklist').get_json()) == ['Ala ma']
    assert names(api.delete(f'{V1}/blocklist/names/ala%20ma').get_json()) == ['Ala ma']


@pytest.mark.parametrize('name', ['%20', 'x' * 65, 'a%00b'])
def test_bad_names(api, db, name):
    start = db.event_cursor()
    assert api.put(f'{V1}/blocklist/names/{name}').status_code == 400
    assert api.delete(f'{V1}/blocklist/names/{name}').status_code == 400
    assert events(db, start) == []


def test_blocked_contacts_are_listed(api, db):
    db.upsert_contact(PK, 'Kosu', type=1)
    assert api.patch(f'{V1}/contacts/{PK}', json={'blocked': True}).status_code == 200
    body = api.get(f'{V1}/blocklist').get_json()
    assert body['contacts'] == [{'public_key': PK, 'name': 'Kosu'}] and body['names'] == []
    assert texts(api) == ['spam']                 # its channel messages too


def test_the_2x_route_and_this_are_one_list(api):
    api.post('/api/contacts/block-name', json={'name': 'Kosu'})
    assert names(api.get(f'{V1}/blocklist').get_json()) == ['Kosu']
