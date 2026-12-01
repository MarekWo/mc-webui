"""G7: notification profiles can be changed through /api/v1."""

import threading

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.domain.ids import channel_id  # noqa: E402
from app.services.notify_profiles import MAX_PROFILES, ProfilesService  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402

V1 = '/api/v1'
URL = f'{V1}/notification-profiles'
CID = channel_id('aa' * 16, '#test')
RULES = [{'type': 'text', 'value': 'ping'}]


@pytest.fixture
def api(make_app, db):
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.upsert_channel(2, '#other', 'bb' * 16)
    return signed_in_client(make_app())


def make(api, name, status=201, **extra):
    r = api.post(URL, json={'name': name, 'rules': RULES, **extra})
    assert r.status_code == status, r.get_json()
    return r.get_json()


def names(api):
    v1 = [p['name'] for p in api.get(URL).get_json()['profiles']]
    old = [p['name'] for p in api.get('/api/notification-profiles').get_json()['profiles']]
    assert v1 == old
    return v1


def events(db, since):
    return [(e['type'], e['id']) for e in db.read_events(since).events]


CHANGED = ('setting.changed', 'notification_profiles')


def test_create_replace_delete(api, db):
    start = db.event_cursor()
    a = make(api, ' A ')['profile']
    b = make(api, 'B', match='all')['profile']
    assert a == {'id': a['id'], 'name': 'A', 'match': 'any', 'rules': RULES}
    assert b['match'] == 'all' and names(api) == ['A', 'B']
    assert events(db, start) == [CHANGED]                   # coalesced
    r = api.put(f"{URL}/{a['id']}", json={'name': 'A2', 'rules': [{'type': 'mention'}]})
    assert r.status_code == 200 and r.get_json()['profile'] == {
        'id': a['id'], 'name': 'A2', 'match': 'any', 'rules': [{'type': 'mention'}]}
    assert names(api) == ['A2', 'B']                        # it keeps its place
    assert api.delete(f"{URL}/{a['id']}").get_json() == {'deleted': a['id'], 'channels': []}
    assert names(api) == ['B']
    assert api.delete(f"{URL}/{a['id']}").status_code == 404


def test_names_are_unique_whatever_the_case(api):
    a = make(api, 'Straße')['profile']
    assert make(api, 'STRASSE', 409)['error']['code'] == 'profile_exists'
    b = make(api, 'B')['profile']
    assert api.put(f"{URL}/{b['id']}", json={'name': 'straße', 'rules': RULES}).status_code == 409
    assert api.put(f"{URL}/{a['id']}", json={'name': 'straSSe', 'rules': RULES}).status_code == 200


@pytest.mark.parametrize('body', [
    None, [], 'x', {}, {'name': 'x'}, {'name': 'x', 'rules': []}, {'name': '', 'rules': RULES},
    {'name': 'x' * 61, 'rules': RULES}, {'name': 5, 'rules': RULES},
    {'name': ['x'], 'rules': RULES}, {'name': 'x', 'rules': {}}, {'name': 'x', 'rules': ['a']},
    {'name': 'x', 'rules': RULES, 'match': 'some'}, {'name': 'x', 'rules': RULES, 'match': []},
    {'name': 'x', 'rules': RULES * 21}, {'name': 'x', 'rules': [{'type': 'text'}]},
    {'name': 'x', 'rules': [{'type': 'text', 'value': 'v' * 101}]},
    {'name': 'x', 'rules': [{'type': 'text', 'value': 5}]},
    {'name': 'x', 'rules': [{'type': ['text'], 'value': 'v'}]},
    {'name': 'x', 'rules': [{'type': 'nope', 'value': 'v'}]},
    {'name': '\ud800', 'rules': RULES}, {'name': 'x', 'rules': [{'type': 'text', 'value': '\udfff'}]},
])
def test_bad_bodies_change_nothing(api, db, body):
    a = make(api, 'A')['profile']
    start = db.event_cursor()
    assert api.post(URL, json=body).status_code == 400
    assert api.put(f"{URL}/{a['id']}", json=body).status_code == 400
    assert names(api) == ['A'] and events(db, start) == []


def test_an_unknown_profile_is_404(api):
    body = {'name': 'x', 'rules': RULES}
    for pid in ('nope', '0' * 300, '%00', "' OR 1"):
        assert api.put(f'{URL}/{pid}', json=body).status_code == 404
        assert api.delete(f'{URL}/{pid}').status_code == 404


def test_there_is_room_for_fifty(api, db):
    for i in range(MAX_PROFILES):
        make(api, f'n{i}')
    assert make(api, 'one more', 409)['error']['code'] == 'too_many_profiles'
    # 2.x knows no limit, and one can still be replaced
    r = api.post('/api/notification-profiles', json={'name': 'old', 'rules': RULES})
    assert r.status_code == 201
    pid = api.get(URL).get_json()['profiles'][0]['id']
    assert api.put(f'{URL}/{pid}', json={'name': 'again', 'rules': RULES}).status_code == 200


def test_deleting_clears_it_from_the_channels(api, db):
    a = make(api, 'A')['profile']['id']
    b = make(api, 'B')['profile']['id']
    db.set_channel_notify(1, False, a)
    db.set_channel_notify(2, False, b)
    db.set_channel_notify(7, False, a)              # a slot without a channel
    start = db.event_cursor()
    assert api.delete(f'{URL}/{a}').get_json() == {'deleted': a, 'channels': [CID]}
    assert events(db, start) == [CHANGED, ('channel.prefs_changed', CID)]
    conv = api.get(f'{V1}/conversations/c:{CID}').get_json()['conversation']
    assert conv['notify_profile'] is None
    assert db.get_channel_notify_profiles() == {2: b}


def test_2x_deletes_the_same_way(api, db):
    a = make(api, 'A')['profile']['id']
    db.set_channel_notify(1, False, a)
    start = db.event_cursor()
    r = api.delete(f'/api/notification-profiles/{a}')
    assert (r.status_code, r.get_json()) == (200, {'success': True, 'cleared_channels': [1]})
    assert events(db, start) == [CHANGED, ('channel.prefs_changed', CID)]


def test_2x_answers_as_before(api):
    old = '/api/notification-profiles'
    body = {'name': 'A', 'rules': RULES}
    r = api.post(old, json=body)
    pid = r.get_json()['profile']['id']
    assert (r.status_code, r.get_json()) == (201, {'success': True, 'profile': {
        'id': pid, 'name': 'A', 'match': 'any', 'rules': RULES}})
    taken = {'success': False, 'error': 'Profile "a" already exists'}
    r = api.post(old, json={**body, 'name': 'a'})
    assert (r.status_code, r.get_json()) == (409, taken)
    api.post(old, json={**body, 'name': 'B'})
    r = api.put(f'{old}/{pid}', json={**body, 'name': 'B'})
    assert (r.status_code, r.get_json()['error']) == (409, 'Profile "B" already exists')
    r = api.put(f'{old}/{pid}', json={'name': 'A'})
    assert (r.status_code, r.get_json()['error']) == (400, 'At least one rule is required')
    r = api.put(f'{old}/nope', json={'name': 'A'})
    assert (r.status_code, r.get_json()) == (404, {'success': False, 'error': 'Profile not found'})
    r = api.delete(f'{old}/nope')
    assert (r.status_code, r.get_json()) == (404, {'success': False, 'error': 'Profile not found'})
    r = api.put(f'{old}/{pid}', json={**body, 'match': 'all'})
    assert r.get_json() == {'success': True, 'profile': {
        'id': pid, 'name': 'A', 'match': 'all', 'rules': RULES}}


def test_2x_says_so_when_it_cannot_save(api, db, monkeypatch):
    def broken(change):
        raise OSError('disk full')
    monkeypatch.setattr(db, 'edit_notification_profiles', broken)
    r = api.post('/api/notification-profiles', json={'name': 'A', 'rules': RULES})
    assert (r.status_code, r.get_json()) == (500, {'success': False, 'error': 'Failed to save'})


def test_changes_at_once_lose_nothing(db):
    service = ProfilesService(lambda: db)
    threads = [threading.Thread(target=service.create, args=({'name': f'n{i}', 'rules': RULES},))
               for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    stored = db.get_notification_profiles()
    assert sorted(p['name'] for p in stored) == sorted(f'n{i}' for i in range(12))
    assert len({p['id'] for p in stored}) == 12


def test_a_new_profile_works_at_once(api, db):
    pid = make(api, 'A')['profile']['id']
    r = api.patch(f'{V1}/channels/{CID}', json={'notify_profile': pid})
    assert r.status_code == 200
    db.insert_channel_message(1, 'Kosu', 'a ping', 1000)
    db.insert_channel_message(1, 'Kosu', 'nothing', 1001)

    def attention():
        return api.get(f'{V1}/conversations/c:{CID}').get_json()['conversation']['attention_count']
    assert attention() == 1
    api.put(f'{URL}/{pid}', json={'name': 'A', 'rules': [{'type': 'text', 'value': 'no such'}]})
    assert attention() == 0


def test_a_hand_edited_setting_is_no_obstacle(api, db):
    db.set_setting_json('notification_profiles', {'not': 'a list'})
    make(api, 'A')
    stored = db.get_setting_json('notification_profiles')
    db.set_setting_json('notification_profiles', ['x', {'name': 'no id'}, {'id': ['l']}] + stored)
    make(api, 'B')
    assert [p['name'] for p in api.get(URL).get_json()['profiles']] == ['A', 'B']


def test_another_database_meanwhile(api, db, monkeypatch):
    from app.services import notify_profiles as module
    from app.services.sends import DatabaseSwapped

    def swapped(*a, **k):
        raise DatabaseSwapped('x')
    monkeypatch.setattr(module, 'in_database', swapped)
    assert make(api, 'A', 409)['error']['code'] == 'radio_changed'
