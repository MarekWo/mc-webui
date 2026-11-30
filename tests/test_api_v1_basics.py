"""What a client with a local cache relies on (docs/v3/api-v1-gaps.md J3-J6,
J11, J12): whose data this is, why a resync, paged contacts, what generated
clients can and cannot send, one error shape."""

import json

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.api.v1 import openapi  # noqa: E402
from app.services.sync import SyncService  # noqa: E402
from tests.fakes import SELF_PUBKEY  # noqa: E402

RADIO = 'ab' * 32
OTHER = 'cd' * 32


def keys(n):
    return [f'{i:02x}' * 32 for i in range(1, n + 1)]


# -- J3 radio identity ---------------------------------------------------------

def test_sync_names_the_radio_and_the_reason(db):
    sync = SyncService(lambda: db)
    assert sync.page(None)['radio'] is None
    db.set_device_info(RADIO.upper(), 'Me')
    start = db.event_cursor()
    log, seq = start.rsplit('.', 1)
    assert sync.page(None) == {
        'events': [], 'cursor': start, 'more': False, 'resync_required': True,
        'resync_reason': 'no_cursor', 'radio': RADIO}
    assert sync.page('ffff.1')['resync_reason'] == 'log_changed'
    assert sync.page(f'{log}.{int(seq) + 9}')['resync_reason'] == 'ahead'
    ok = sync.page(start)
    assert ok['resync_reason'] is None and ok['radio'] == RADIO
    db.mark_read('chan_0', 5)
    with db._connect() as conn:
        conn.execute("INSERT OR REPLACE INTO sync_state (key, value) VALUES ('pruned_through', ?)",
                     (str(int(seq) + 1),))
    assert sync.page(start)['resync_reason'] == 'expired'


def _client(make_app, device, db, radio=SELF_PUBKEY):
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.set_device_info(radio, 'Me')
    app = make_app(manager=device.dm, auth='off')
    client = app.test_client()
    conv = client.get('/api/v1/conversations').get_json()['conversations'][0]['id']
    return client, f'/api/v1/conversations/{conv}/messages'


def test_a_write_for_another_radio_is_refused(make_app, device, db):
    client, url = _client(make_app, device, db)
    refused = client.post(url, json={'text': 'hi'}, headers={'X-MC-Radio': OTHER})
    assert refused.status_code == 409 and refused.get_json()['error']['code'] == 'radio_changed'
    assert device.commands.called('send_chan_msg') == []
    assert client.post(url, json={'text': 'hi'},
                       headers={'X-MC-Radio': SELF_PUBKEY.upper()}).status_code == 201
    # reads never are
    assert client.get('/api/v1/contacts', headers={'X-MC-Radio': OTHER}).status_code == 200


def test_during_a_swap_no_write_that_names_a_radio_passes(make_app, device, db):
    # the database is still the old radio's, the radio on the line is another
    client, url = _client(make_app, device, db, radio=OTHER)
    for named in (OTHER, SELF_PUBKEY):
        assert client.post(url, json={'text': 'hi'},
                           headers={'X-MC-Radio': named}).status_code == 409
    assert device.commands.called('send_chan_msg') == []


# -- J4 versions -----------------------------------------------------------------

def test_server_declares_revision_and_oldest_app(client):
    body = client.get('/api/v1/server').get_json()
    assert body['api_revision'] >= 2 and body['min_app'] is None
    assert {'radio_identity', 'contacts.paged'} <= set(body['features'])


# -- J6 contacts -----------------------------------------------------------------

def test_contacts_by_pages(client, db):
    for i, k in enumerate(keys(5)):
        db.upsert_contact(k, f'n{i}', type=1 + i % 2, source='device' if i < 3 else 'advert')

    def get(q):
        return client.get('/api/v1/contacts' + q)
    everything = get('').get_json()
    assert len(everything['contacts']) == 5 and everything['has_more'] is False
    seen, after = [], ''
    while True:
        page = get(f'?limit=2{after}').get_json()
        seen += [c['public_key'] for c in page['contacts']]
        if not page['has_more']:
            break
        after = f'&after={seen[-1]}'
    assert seen == keys(5)
    assert len(get('?type=2').get_json()['contacts']) == 2
    assert len(get('?source=device&limit=10').get_json()['contacts']) == 3
    for bad in ('?limit=0', '?limit=1001', '?limit=x', '?after=zz&limit=2', f'?after={keys(1)[0]}',
                '?type=x', '?type=-1'):
        assert get(bad).status_code == 400, bad


# -- J11 the document ----------------------------------------------------------------

def walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v)


def test_the_document_is_precise_enough_for_generators():
    for node in walk(openapi.build()):
        if node.get('nullable') is True:
            if 'allOf' in node:
                assert node.get('type') == 'object', node
            if 'enum' in node:
                assert None in node['enum'], node
        if isinstance(node.get('enum'), list):
            assert len([v for v in node['enum'] if v is not None]) > 1 or node['enum'] == ['owner'], node
        if node.get('additionalProperties') is True:
            assert 'openapi' in node.get('required', []), node     # the document itself


def test_empty_string_clears_the_profile(client, db):
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.set_setting_json('notification_profiles', [
        {'id': 'p1', 'name': 'P', 'match': 'any', 'rules': [{'type': 'text', 'value': 'x'}]}])
    cid = client.get('/api/v1/channels').get_json()['channels'][0]['id']

    def patch(v):
        return client.patch(f'/api/v1/channels/{cid}', json={'notify_profile': v}).get_json()
    assert patch('p1')['conversation']['notify_profile'] == 'p1'
    assert patch('')['conversation']['notify_profile'] is None


# -- J3 in the document

def test_every_write_about_the_radio_takes_the_header():
    for path, item in openapi.build()['paths'].items():
        for method, o in item.items():
            header = [p for p in o.get('parameters', []) if p['name'] == 'X-MC-Radio']
            covered = method not in openapi.SAFE and not path.startswith('/api/v1/auth/')
            assert len(header) == covered, (method, path)
            if covered:
                assert header[0]['in'] == 'header' and not header[0]['required']
                assert '409' in o['responses']


def test_an_anonymous_request_for_the_bare_prefix(make_app):
    app = make_app(auth='on')
    app.auth.reset_password('owner password 1')
    body = app.test_client().get('/api/v1').get_json()
    assert isinstance(body['error'], dict)


# -- J12 one error shape ----------------------------------------------------------------

@pytest.mark.parametrize('path,shape', [
    ('/api/v1/auth/token', {'error': {'code': 'length_required', 'message': 'length required'}}),
    ('/api/v1', {'error': {'code': 'length_required', 'message': 'length required'}}),
    ('/api/v1x', {'success': False, 'error': 'length_required'}),
    ('/login', {'success': False, 'error': 'length_required'}),
])
def test_refusals_before_the_app_have_the_shape_of_their_api(path, shape):
    from app.web import gate
    got = {}
    body = gate._refuse({'PATH_INFO': path}, lambda s, h: got.update(status=s), 411,
                        'length_required')
    assert got['status'].startswith('411') and json.loads(b''.join(body)) == shape


@pytest.mark.parametrize('path', [b'/api/v1/server', b'/api/v1', b'/api/v1?x=1'])
def test_startup_answer_in_the_v1_shape(path):
    from app.web import startup
    raw = startup.response(b'GET ' + path + b' HTTP/1.1\r\n\r\n', 'x')
    assert b' 503 ' in raw.split(b'\r\n', 1)[0] + b' '
    assert json.loads(raw.split(b'\r\n\r\n', 1)[1])['error']['code'] == 'upgrading'
