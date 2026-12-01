"""G6: the region registry and the default region in /api/v1."""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.domain.ids import channel_id  # noqa: E402
from app.services.regions import RegionsService  # noqa: E402
from app.services.sends import Expected, RadioChanged  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402
from tests.fakes import REFUSED, SELF_PUBKEY  # noqa: E402

V1 = '/api/v1'
KEY = 'aa' * 16
CID = channel_id(KEY, '')


@pytest.fixture
def api(make_app, device, db):
    db.upsert_channel(1, '#test', KEY)
    db.upsert_channel(2, '#two', 'ab' * 16)
    db.upsert_channel(3, '#three', 'ac' * 16)
    db.set_device_info(SELF_PUBKEY, 'Me')
    return signed_in_client(make_app(manager=device.dm))


def add(api, name, status=201):
    r = api.post(f'{V1}/regions', json={'name': name})
    assert r.status_code == status, r.get_json()
    return r.get_json()


def events(db, since):
    return [(e['type'], e['id']) for e in db.read_events(since).events]


def test_create_and_list_without_keys(api, db):
    start = db.event_cursor()
    region = add(api, 'pl')['region']
    assert set(region) == {'id', 'name', 'is_default'}
    body = api.get(f'{V1}/regions')
    assert body.get_json() == {'regions': [region]}
    assert db.get_region(region['id'])['key_hex'] not in body.get_data(as_text=True)
    assert events(db, start) == [('region.changed', str(region['id']))]
    assert add(api, 'pl', 409)['error']['code'] == 'conflict'


@pytest.mark.parametrize('name', ['', '  ', 'a b', 'a' * 31, 'ż' * 16, None, 5, ['pl'], '\ud800'])
def test_bad_names(api, db, name):
    add(api, name, 400)
    assert db.list_regions() == []


def test_delete_tells_every_affected_channel(api, db):
    pl, waw = add(api, 'pl')['region']['id'], add(api, 'waw')['region']['id']
    db.set_channel_scope(1, pl)
    db.set_channel_scope(2, pl)
    db.set_channel_scope(3, waw)
    start = db.event_cursor()
    r = api.delete(f'{V1}/regions/{pl}')
    assert r.status_code == 200 and [x['name'] for x in r.get_json()['regions']] == ['waw']
    assert sorted(events(db, start)) == sorted([
        ('channel.prefs_changed', CID), ('channel.prefs_changed', channel_id('ab' * 16, '')),
        ('region.removed', str(pl))])
    channels = {c['id']: c['region'] for c in api.get(f'{V1}/channels').get_json()['channels']}
    assert channels[CID] is None and channels[channel_id('ac' * 16, '')] == 'waw'
    assert api.delete(f'{V1}/regions/{pl}').status_code == 404
    assert api.delete(f'{V1}/regions/{2 ** 63}').status_code == 404


def test_default_goes_to_the_radio(api, db, device):
    pl = add(api, 'pl')['region']['id']
    start = db.event_cursor()
    r = api.put(f'{V1}/regions/default', json={'id': pl})
    assert r.get_json() == {'regions': [{'id': pl, 'name': 'pl', 'is_default': True}],
                            'warning': None}
    frame = device.commands.called('send')[0].args[0]
    assert frame[0] == 63 and frame[1:3] == b'pl'
    assert events(db, start) == [('region.changed', 'default')]
    r = api.delete(f'{V1}/regions/default')
    assert r.get_json() == {'regions': [{'id': pl, 'name': 'pl', 'is_default': False}],
                            'warning': None}
    assert device.commands.called('send')[1].args[0] == bytes([63])


def test_a_radio_that_does_not_take_it_is_a_warning(api, db, device):
    pl = add(api, 'pl')['region']['id']
    device.commands.reply('send', REFUSED)
    r = api.put(f'{V1}/regions/default', json={'id': pl})
    assert r.status_code == 200 and 'saved locally' in r.get_json()['warning']
    device.dm._connected = False
    r = api.delete(f'{V1}/regions/default')
    assert r.status_code == 200 and r.get_json()['warning']
    assert db.get_default_region() is None


@pytest.mark.parametrize('body, status', [({}, 400), ({'id': None}, 400), ({'id': True}, 400),
                                          ({'id': 1.0}, 400), ({'id': 0}, 404),
                                          ({'id': 2 ** 70}, 404), ([], 400)])
def test_bad_default(api, device, body, status):
    assert api.put(f'{V1}/regions/default', json=body).status_code == status
    assert device.commands.called('send') == []


def test_another_radio(api, db, device):
    service = RegionsService(device.dm, lambda: db)
    pl = add(api, 'pl')['region']['id']
    db.set_default_region(pl)
    other = Expected(radio='dd' * 32, db_path=str(db.db_path))
    for change in (lambda: service.create('x', expect=other),
                   lambda: service.delete(pl, expect=other),
                   lambda: service.set_default(pl, expect=other),
                   lambda: service.clear_default(expect=other)):
        with pytest.raises(RadioChanged):
            change()
    assert [r['name'] for r in db.list_regions()] == ['pl'] and db.get_default_region()
    r = api.post(f'{V1}/regions', json={'name': 'x'}, headers={'X-MC-Radio': 'dd' * 32})
    assert r.status_code == 409


def test_a_swap_after_the_choice_is_stored_stays_off_the_other_radio(api, db, device, monkeypatch):
    pl = add(api, 'pl')['region']['id']
    service = RegionsService(device.dm, lambda: db)
    store = db.set_default_region

    def swap(region_id):
        store(region_id)
        device.dm._self_info = {'public_key': 'dd' * 32}
    with monkeypatch.context() as m:
        m.setattr(db, 'set_default_region', swap)
        _, warning = service.set_default(pl, expect=Expected(SELF_PUBKEY, str(db.db_path)))
    assert 'radio changed' in warning and device.commands.called('send') == []


def test_viewers_read_only(make_app, device, db):
    app = make_app(manager=device.dm, auth='on')
    app.auth.reset_password('owner password 1')
    rid = db.create_region('$secret', 'bb' * 16)
    viewer = app.test_client()
    viewer.environ_base['HTTP_X_MC_TOKEN'] = app.auth.pair_with_password(
        'owner password 1', 'phone', role='viewer')['token']
    r = viewer.get(f'{V1}/regions')
    assert r.status_code == 200 and 'bb' * 16 not in r.get_data(as_text=True)
    for r in (viewer.post(f'{V1}/regions', json={'name': 'x'}),
              viewer.delete(f'{V1}/regions/{rid}'),
              viewer.put(f'{V1}/regions/default', json={'id': rid}),
              viewer.delete(f'{V1}/regions/default')):
        assert r.status_code == 403


# -- security review of 4ea738f ------------------------------------------------------------

def test_a_failed_clear_can_be_repeated(api, db, device):
    pl = add(api, 'pl')['region']['id']
    api.put(f'{V1}/regions/default', json={'id': pl})
    device.commands.reply('send', REFUSED)
    assert api.delete(f'{V1}/regions/default').get_json()['warning']
    sent = len(device.commands.called('send'))
    assert api.delete(f'{V1}/regions/default').get_json()['warning'] is None
    assert device.commands.called('send')[sent:][0].args[0] == bytes([63])


def test_a_deleted_default_that_stayed_on_the_radio_can_be_cleared(api, db, device):
    pl = add(api, 'pl')['region']['id']
    api.put(f'{V1}/regions/default', json={'id': pl})
    device.commands.reply('send', REFUSED)
    assert api.delete(f'{V1}/regions/{pl}').get_json()['warning']
    sent = len(device.commands.called('send'))
    assert api.delete(f'{V1}/regions/default').get_json()['warning'] is None
    assert len(device.commands.called('send')) == sent + 1


def test_without_the_radio_the_answer_warns(api, db, device):
    pl = add(api, 'pl')['region']['id']
    api.put(f'{V1}/regions/default', json={'id': pl})
    device.dm._connected = False
    assert api.delete(f'{V1}/regions/{pl}').get_json()['warning']
    assert api.delete(f'{V1}/regions/default').get_json()['warning']


def test_a_refused_clear_with_no_reason_is_a_warning_too(api, db, device):
    """A refusal comes with an error code, not a reason."""
    from tests.fakes import LOST
    device.commands.reply('send', LOST)
    assert api.delete(f'{V1}/regions/default').get_json()['warning']
