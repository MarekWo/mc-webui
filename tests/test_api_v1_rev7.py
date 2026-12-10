"""Revision 7 of /api/v1: chat settings, the repeaters of own messages,
sessions of any repeater, and the client address of demo joins."""

import json

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.api.v1.server import API_REVISION, FEATURES  # noqa: E402
from app.auth.guard import forwarded_client, parse_proxies  # noqa: E402
from app.domain.ids import channel_id  # noqa: E402
from app.domain.packets import compute_pkt_payload  # noqa: E402
from app.services.settings import CHAT_DEFAULTS, chat_settings, check_chat  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402
from tests.fakes import SELF_PUBKEY  # noqa: E402
from tests.test_auth_web import token_client  # noqa: E402
from tests.v1_cases_repeaters import CHAT, ROOM, RPT, Node  # noqa: E402

V1 = '/api/v1'
KEY = 'aa' * 16
CID = channel_id(KEY, '#test')


def events(db, since):
    return [(e['type'], e['id']) for e in db.read_events(since).events]


def test_revision_and_features(make_app):
    body = make_app().test_client().get(f'{V1}/server').get_json()
    assert API_REVISION >= 7 and body['api_revision'] == API_REVISION
    for name in ('settings.chat', 'message.repeaters', 'repeaters.sessions'):
        assert name in FEATURES and name in body['features']


# -- chat settings -------------------------------------------------------------------------

def test_chat_settings_defaults_and_2x_share_them(make_app, db):
    api = signed_in_client(make_app())
    assert api.get(f'{V1}/settings/chat').get_json() == {'chat': CHAT_DEFAULTS}
    start = db.event_cursor()
    r = api.patch(f'{V1}/settings/chat', json={'quote_max_bytes': 40})
    assert r.status_code == 200 and r.get_json()['chat']['quote_max_bytes'] == 40
    assert events(db, start) == [('setting.changed', 'chat')]
    old = api.get('/api/chat/settings').get_json()
    assert old['quote_max_bytes'] == 40 and old['path_popup_timeout_sec'] == 8
    # 2.x writes one key: the other one stays (it used to be reset)
    assert api.post('/api/chat/settings', json={'path_popup_timeout_sec': 30}).status_code == 200
    assert api.get(f'{V1}/settings/chat').get_json()['chat'] == {
        'quote_max_bytes': 40, 'path_popup_timeout_sec': 30, 'path_popup_no_autoclose': False}


@pytest.mark.parametrize('body', [
    {}, {'quote_max_bytes': 0}, {'quote_max_bytes': 1001}, {'quote_max_bytes': 2.5},
    {'quote_max_bytes': True}, {'path_popup_timeout_sec': 61}, {'path_popup_no_autoclose': 1},
    {'other': 1}, {'quote_max_bytes': 30, 'other': 1}, ['quote_max_bytes'], 'x'])
def test_chat_settings_bad_values_change_nothing(make_app, db, body):
    api = signed_in_client(make_app())
    r = api.patch(f'{V1}/settings/chat', json=body)
    assert r.status_code == 400, r.get_json()
    assert chat_settings(db) == CHAT_DEFAULTS


def test_2x_chat_route_keeps_its_rules(make_app, db):
    api = signed_in_client(make_app())
    # 2.x took any number from 1 and dropped unknown keys
    r = api.post('/api/chat/settings', json={'quote_max_bytes': 5000.7, 'other': 1})
    assert r.status_code == 200 and r.get_json()['quote_max_bytes'] == 5000
    for bad in ({'path_popup_timeout_sec': 61}, {'other': 1}, {'quote_max_bytes': 'x'}):
        r = api.post('/api/chat/settings', json=bad)
        assert r.status_code == 400 and r.get_json()['success'] is False
    assert api.get(f'{V1}/settings/chat').get_json()['chat']['quote_max_bytes'] == 5000


def test_stored_junk_reads_as_the_defaults(db):
    db.set_setting_json('chat_settings', {'quote_max_bytes': 'x', 'path_popup_no_autoclose': 1,
                                          'path_popup_timeout_sec': 12})
    assert chat_settings(db) == {**CHAT_DEFAULTS, 'path_popup_timeout_sec': 12}
    assert check_chat({'quote_max_bytes': 3}) == {'quote_max_bytes': 3}


def test_viewers_read_the_chat_settings_but_do_not_write(make_app):
    app = make_app(auth='on')
    viewer, _ = token_client(app, 'viewer')
    assert viewer.get(f'{V1}/settings/chat').status_code == 200
    assert viewer.patch(f'{V1}/settings/chat', json={'quote_max_bytes': 3}).status_code == 403
    assert viewer.get(f'{V1}/settings').status_code == 403


# -- repeaters of own messages -------------------------------------------------------------

@pytest.fixture
def channel(db):
    db.upsert_channel(1, '#test', KEY)
    db.set_device_info(SELF_PUBKEY, 'Me')


def own(db, text, ts):
    payload = compute_pkt_payload(KEY, ts, 0, f'Me: {text}')
    mid = db.insert_channel_message(1, 'Me', text, ts, is_own=True, pkt_payload=payload)
    return mid, payload


def messages(client):
    r = client.get(f'{V1}/conversations/c:{CID}/messages', query_string={'limit': 200})
    assert r.status_code == 200
    return {m['id']: m for m in r.get_json()['messages']}


def test_own_messages_carry_their_repeaters(make_app, db, channel):
    heard, p = own(db, 'heard', 1000)
    for path, size in (('a1b2', 2), ('', 2), ('A1B2C3', 2), ('ffee', 2), ('a1', 2)):
        db.insert_echo(p, path=path, snr=1.0, hash_size=size, direction='sent')
    three, p3 = own(db, 'three byte', 1001)
    db.insert_echo(p3, path='0a0b0c0d0e0f', hash_size=3)
    unheard, _ = own(db, 'unheard', 1002)
    theirs = db.insert_channel_message(1, 'Kosu', 'hi', 1003, sender_timestamp=1003,
                                       pkt_payload=compute_pkt_payload(KEY, 1003, 0, 'Kosu: hi'))
    db.insert_echo(compute_pkt_payload(KEY, 1003, 0, 'Kosu: hi'), path='aa')
    got = messages(make_app(auth='off').test_client())
    # distinct first hops, in the order heard, cut to the first copy's hash size
    assert got[f'cm:{heard}']['repeaters'] == ['A1B2', 'FFEE', 'A1']
    assert got[f'cm:{heard}']['echoes'] == 5
    assert got[f'cm:{three}']['repeaters'] == ['0A0B0C']
    assert got[f'cm:{unheard}']['repeaters'] == []
    assert got[f'cm:{theirs}']['repeaters'] is None


def test_repeaters_in_every_read_of_a_message(make_app, db, channel):
    mid, p = own(db, 'heard', 1000)
    db.insert_echo(p, path='c3d4', hash_size=1)
    client = make_app(auth='off').test_client()
    assert client.get(f'{V1}/messages/cm:{mid}').get_json()['message']['repeaters'] == ['C3']
    conv = client.get(f'{V1}/conversations/c:{CID}').get_json()['conversation']
    assert conv['last_message']['repeaters'] == ['C3']


def test_direct_messages_have_no_repeaters(make_app, db):
    db.upsert_contact('c1' * 32, 'Kosu', type=1)
    db.insert_direct_message('c1' * 32, 'out', 'hello', 1000)
    client = make_app(auth='off').test_client()
    convs = client.get(f'{V1}/conversations').get_json()['conversations']
    assert [c['last_message']['repeaters'] for c in convs if c['kind'] == 'direct'] == [None]


def test_the_page_stays_at_four_reads(make_app, db, channel, monkeypatch):
    for i in range(30):
        _, p = own(db, f'm{i}', 1000 + i)
        db.insert_echo(p, path='a1', hash_size=1)
    calls = []
    real = db.echo_summaries
    monkeypatch.setattr(db, 'echo_summaries', lambda *a, **k: calls.append(1) or real(*a, **k))
    monkeypatch.setattr(db, 'get_echoes_for_message',
                        lambda *a, **k: pytest.fail('one read per message'))
    got = messages(make_app(auth='off').test_client())
    assert len(calls) <= 2 and all(m['repeaters'] == ['A1'] for m in got.values())


# -- sessions of any repeater --------------------------------------------------------------

@pytest.fixture
def node(device, db):
    db.set_device_info(SELF_PUBKEY, 'MarWoj')
    device.dm.device.radio_key = SELF_PUBKEY
    return Node(device)        # a repeater contact, not in the list


@pytest.fixture
def api(make_app, device, node):
    return signed_in_client(make_app(manager=device.dm))


def test_a_session_with_a_repeater_not_in_the_list(api, db, node):
    assert db.repeater_summaries() == []
    got = api.get(f'{V1}/repeaters/{RPT}/session').get_json()
    assert got['saved'] is False and got['type'] == 2 and got['name'] == 'Hilltop'
    assert got['session']['logged_in'] is False
    assert api.get(f'{V1}/repeaters/sessions').get_json() == {'sessions': []}
    node.session(admin=True)
    got = api.get(f'{V1}/repeaters/{RPT.upper()}/session').get_json()
    assert got['session']['logged_in'] and got['session']['is_admin']
    listed = api.get(f'{V1}/repeaters/sessions').get_json()['sessions']
    assert [(s['public_key'], s['saved']) for s in listed] == [(RPT, False)]
    assert api.get(f'{V1}/repeaters').get_json() == {'repeaters': []}
    db.add_repeater(RPT)
    assert api.get(f'{V1}/repeaters/sessions').get_json()['sessions'][0]['saved'] is True


def test_rooms_too_and_nothing_else(api, db, device, node):
    Node(device, key=ROOM, type=3, name='Room').session(admin=False)
    assert api.get(f'{V1}/repeaters/{ROOM}/session').get_json()['type'] == 3
    db.upsert_contact(CHAT, 'Kosu', type=1)
    device.dm.repeaters.sessions[CHAT] = {'is_admin': False}       # never a node's
    for key in (CHAT, 'ee' * 32, 'nothex'):
        r = api.get(f'{V1}/repeaters/{key}/session')
        assert r.status_code == 404, key
    assert [s['public_key'] for s in api.get(f'{V1}/repeaters/sessions')
            .get_json()['sessions']] == [ROOM]


def test_a_session_of_another_radio_is_not_shown(api, device, node):
    node.session()
    device.dm.repeaters._session_radio[RPT] = 'cd' * 32
    assert api.get(f'{V1}/repeaters/sessions').get_json() == {'sessions': []}
    assert api.get(f'{V1}/repeaters/{RPT}/session').get_json()['session']['logged_in'] is False


def test_sessions_are_owner_only(make_app, device, node):
    app = make_app(manager=device.dm, auth='on')
    viewer, _ = token_client(app, 'viewer')
    for path in ('/repeaters/sessions', f'/repeaters/{RPT}/session'):
        assert viewer.get(V1 + path).status_code == 403


# -- demo joins behind a proxy -------------------------------------------------------------

PROXY = parse_proxies('192.168.2.1, 10.9.0.0/16, fd00::/8')


@pytest.mark.parametrize('peer, header, value, want', [
    ('192.168.2.1', 'CF-Connecting-IP', '203.0.113.5', '203.0.113.5'),
    ('::ffff:192.168.2.1', 'CF-Connecting-IP', '203.0.113.5', '203.0.113.5'),
    ('10.9.3.4', 'X-Forwarded-For', '198.51.100.1, 203.0.113.5', '203.0.113.5'),
    ('10.9.3.4', 'X-Forwarded-For', '203.0.113.5:4711', '203.0.113.5'),
    ('fd00::1', 'X-Forwarded-For', '[2001:db8::7]:443', '2001:db8::7'),
    ('fd00::1', 'X-Forwarded-For', '2001:db8::7', '2001:db8::7'),
    # not from the proxy: the header is anyone's to write
    ('192.168.2.7', 'CF-Connecting-IP', '203.0.113.5', '192.168.2.7'),
    ('203.0.113.9', 'X-Forwarded-For', '203.0.113.5', '203.0.113.9'),
    # from the proxy, but nothing usable in the header
    ('192.168.2.1', 'CF-Connecting-IP', None, '192.168.2.1'),
    ('192.168.2.1', 'CF-Connecting-IP', 'unknown', '192.168.2.1'),
    ('192.168.2.1', 'CF-Connecting-IP', '', '192.168.2.1'),
    ('192.168.2.1', 'X-Forwarded-For', '203.0.113.5, junk', '192.168.2.1'),
])
def test_forwarded_client(peer, header, value, want):
    headers = {} if value is None else {header: value}
    assert forwarded_client(peer, headers, PROXY, header) == want


def test_forwarded_client_needs_both_settings():
    headers = {'CF-Connecting-IP': '203.0.113.5'}
    assert forwarded_client('192.168.2.1', headers, [], 'CF-Connecting-IP') == '192.168.2.1'
    assert forwarded_client('192.168.2.1', headers, PROXY, '') == '192.168.2.1'
    assert forwarded_client(None, headers, PROXY, 'CF-Connecting-IP') is None
    with pytest.raises(ValueError):
        parse_proxies('192.168.2.1, cloudflare')


@pytest.fixture
def demo(make_app, monkeypatch):
    from app.config import config

    def build(proxies='', header='', trust=False):
        monkeypatch.setattr(config, 'MC_DEMO_PROXIES', proxies)
        monkeypatch.setattr(config, 'MC_DEMO_CLIENT_IP_HEADER', header)
        monkeypatch.setattr(config, 'MC_TRUST_PROXY', trust)
        monkeypatch.setattr(config, 'MC_DEMO', True)
        app = make_app(auth='on')
        app.auth.reset_password('owner password 1')
        return app
    return build


def join(app, addr, **headers):
    with app.test_client() as c:
        return c.post(f'{V1}/auth/demo-device', json={}, headers=headers,
                      environ_base={'REMOTE_ADDR': addr}).status_code


def test_each_visitor_behind_the_proxy_has_their_own_allowance(demo, monkeypatch):
    from app.auth import service
    monkeypatch.setattr(service, 'DEMO_JOINS_PER_ADDRESS', 2)
    app = demo('192.168.2.1', 'CF-Connecting-IP')
    a, b = {'CF-Connecting-IP': '203.0.113.5'}, {'CF-Connecting-IP': '203.0.113.6'}
    assert [join(app, '192.168.2.1', **a) for _ in range(3)] == [201, 201, 429]
    assert join(app, '192.168.2.1', **b) == 201
    # from elsewhere the header does not count: a third allowance, then shared
    assert [join(app, '192.168.2.9', **a) for _ in range(3)] == [201, 201, 429]


def test_without_the_settings_the_proxy_is_one_visitor(demo, monkeypatch):
    from app.auth import service
    monkeypatch.setattr(service, 'DEMO_JOINS_PER_ADDRESS', 2)
    app = demo()
    a, b = {'CF-Connecting-IP': '203.0.113.5'}, {'CF-Connecting-IP': '203.0.113.6'}
    assert [join(app, '192.168.2.1', **a), join(app, '192.168.2.1', **b),
            join(app, '192.168.2.1', **a)] == [201, 201, 429]


def test_the_header_never_reaches_the_login_limit(demo):
    app = demo('192.168.2.1', 'CF-Connecting-IP')
    seen = []
    real = app.auth.pair_with_password

    def spy(*a, **k):
        seen.append(a + tuple(k.values()))
        return real(*a, **k)
    app.auth.pair_with_password = spy
    with app.test_client() as c:
        r = c.post(f'{V1}/auth/token', json={'password': 'wrong'},
                   headers={'CF-Connecting-IP': '203.0.113.5'},
                   environ_base={'REMOTE_ADDR': '192.168.2.1'})
    assert r.status_code == 401 and len(seen) == 1
    assert '192.168.2.1' in seen[0] and '203.0.113.5' not in seen[0]


def test_the_settings_reach_the_container():
    for name in ('docker-compose.yml', 'docker-compose.image.yml'):
        text = open(name, encoding='utf-8').read()
        for var in ('MC_DEMO_PROXIES', 'MC_DEMO_CLIENT_IP_HEADER'):
            assert f'- {var}=${{{var}:-}}' in text, (name, var)
