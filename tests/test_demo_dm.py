"""
Demo visitors (and every viewer) and DMs to non-chat contacts (dev 0969b2e on
the v3 viewer role).

The hole: a demo visitor could send DMs, and repeater firmware runs a
plain-text DM from a client that is admin on it as a CLI command
(simple_repeater MyMesh.cpp: PAYLOAD_TYPE_TXT_MSG && client->isAdmin() ->
handleCommand). If the radio is admin on a repeater, a visitor could DM it
`reboot` or `password x`, and the reply landed in a DM thread every other
visitor could read. Room servers and sensors read DMs the same way.

So a non-owner may DM chat contacts only (type 1, the radio's contact type,
else the stored one), and the DM threads with any other type are not shown on
the 2.x routes: conversation list, message read, unread badges, search and the
live Socket.IO push. The owner, and an instance with auth off, keep full
access. The v1 side is covered by test_viewer_dm_limits.py.

Run: python -m pytest tests/test_demo_dm.py -v
"""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.config import config  # noqa: E402
from app.web.socketio_bridge import OWNER_ROOM  # noqa: E402
from tests.fakes import contact  # noqa: E402

PASSWORD = 'owner password 1'
CHAT = 'a1' * 32
REPEATER = 'b2' * 32
ROOM = 'c3' * 32
SENSOR = 'd4' * 32
UNTYPED = 'e5' * 32

CONTACTS = {
    CHAT: ('Alice', 1),
    REPEATER: ('Hilltop', 2),
    ROOM: ('Clubroom', 3),
    SENSOR: ('Weather', 4),
    UNTYPED: ('Mystery', None),
}


# ================================================================
# Fixtures
# ================================================================

def _seed(db, device):
    for key, (name, ctype) in CONTACTS.items():
        db.upsert_contact(key, name=name, type=ctype or 0, source='device')
        c = contact(key, name, type=ctype or 0)
        if ctype is None:
            del c['type']                   # the radio knows no type
        device.mc.add(c)
        db.insert_direct_message(key, 'out', f'cmd to {name}', 100)
        db.insert_direct_message(key, 'in', f'reply from {name}', 101)


@pytest.fixture
def demo_app(make_app, device, db, monkeypatch):
    """MC_DEMO with auth on: an anonymous visitor is a viewer who may send."""
    monkeypatch.setattr(config, 'MC_DEMO', True)
    app = make_app(manager=device.dm, auth='on')
    app.auth.reset_password(PASSWORD)
    _seed(db, device)
    yield app
    for task in list(device.dm.direct._retry_tasks.values()):
        task.cancel()


@pytest.fixture
def visitor(demo_app):
    with demo_app.test_client() as c:
        yield c


@pytest.fixture
def owner(demo_app):
    c = demo_app.test_client()
    sid = demo_app.auth.create_session('127.0.0.1', 'pytest')
    c.set_cookie(demo_app.auth_guard.cookie_name, sid)
    c.environ_base['HTTP_X_CSRF_TOKEN'] = demo_app.auth.csrf_token(sid)
    return c


def send(client, recipient, text='reboot'):
    return client.post('/api/dm/messages', json={'recipient': recipient, 'text': text})


def sent(device):
    return [(c.args[0]['public_key'], c.args[1]) for c in device.commands.called('send_msg')]


# ================================================================
# 1. Sending: a visitor may DM chat contacts only
# ================================================================

class TestVisitorSend:

    @pytest.mark.parametrize('recipient', [
        REPEATER, REPEATER[:12], 'Hilltop',       # full key, prefix, name
        ROOM, 'Clubroom', SENSOR, 'Weather',
        UNTYPED, 'Mystery',                       # no type known: refused
    ])
    def test_non_chat_recipient_is_refused_before_anything_goes_on_air(
            self, visitor, device, recipient):
        response = send(visitor, recipient)

        assert response.status_code == 403
        body = response.get_json()
        assert body['success'] is False and body['error_kind'] == 'forbidden'
        assert device.commands.called('send_msg') == []
        assert device.dm.direct._retry_tasks == {}

    def test_stored_type_does_not_override_the_device(self, visitor, device, db):
        """An old DB row may say chat for a repeater; the radio decides."""
        db.upsert_contact(REPEATER, name='Hilltop', type=1, source='device')

        assert send(visitor, REPEATER).status_code == 403
        assert device.commands.called('send_msg') == []

    def test_stored_type_fills_in_when_the_device_has_none(self, visitor, db):
        db.upsert_contact(UNTYPED, name='Mystery', type=1, source='device')

        assert send(visitor, UNTYPED, 'hi').status_code == 200

    @pytest.mark.parametrize('recipient', [CHAT, CHAT[:12], 'Alice'])
    def test_chat_contact_is_still_allowed(self, visitor, device, recipient):
        response = send(visitor, recipient, 'hello')

        assert response.status_code == 200, response.get_json()
        assert sent(device) == [(CHAT, 'hello')]

    def test_console_is_owner_only(self, visitor):
        assert visitor.get('/api/console/history').status_code in (403, 404)


class TestOwnerSend:

    @pytest.mark.parametrize('recipient', [REPEATER, 'Hilltop', ROOM, SENSOR, UNTYPED])
    def test_owner_may_dm_any_contact(self, owner, device, recipient):
        assert send(owner, recipient).status_code == 200
        assert len(device.commands.called('send_msg')) == 1

    def test_auth_off_changes_nothing(self, make_app, device, db):
        _seed(db, device)
        app = make_app(manager=device.dm, auth='off')
        with app.test_client() as c:
            assert send(c, REPEATER).status_code == 200
        assert sent(device) == [(REPEATER, 'reboot')]
        for task in list(device.dm.direct._retry_tasks.values()):
            task.cancel()

    def test_send_dm_itself_is_unrestricted(self, demo_app, device):
        """Callers below the route (console, retries) are unchanged."""
        assert device.dm.send_dm(REPEATER, 'ver')['success'] is True


# ================================================================
# 2. Reading: non-chat DM threads are hidden from a visitor
# ================================================================

def conversation_keys(client):
    data = client.get('/api/dm/conversations').get_json()
    return {c['pubkey_prefix'] for c in data['conversations']}


def unread_keys(client):
    data = client.get('/api/dm/updates?last_seen={}').get_json()
    return {c['conversation_id'] for c in data['conversations']}


def search_dm_keys(client, q='reply'):
    data = client.get(f'/api/messages/search?q={q}').get_json()
    return {r['contact_pubkey'] for r in data['results'] if r['source'] == 'dm'}


class TestVisitorRead:

    def test_conversation_list_shows_chat_threads_only(self, visitor):
        assert conversation_keys(visitor) == {CHAT[:12]}

    @pytest.mark.parametrize('conv', [
        'pk_' + REPEATER, 'pk_' + REPEATER[:12], 'name_Hilltop',
        'pk_' + ROOM, 'pk_' + SENSOR, 'pk_' + UNTYPED,
        'pk_', 'name_Nobody',
    ])
    def test_non_chat_thread_cannot_be_read(self, visitor, conv):
        response = visitor.get(f'/api/dm/messages?conversation_id={conv}')

        assert response.status_code == 403
        assert response.get_json()['error_kind'] == 'forbidden'
        assert b'reply from' not in response.data
        assert b'cmd to' not in response.data

    def test_chat_thread_can_be_read(self, visitor):
        data = visitor.get(f'/api/dm/messages?conversation_id=pk_{CHAT}').get_json()

        assert [m['content'] for m in data['messages']] == ['cmd to Alice', 'reply from Alice']

    def test_prefix_shared_by_a_chat_and_a_repeater_is_refused(self, visitor, device, db):
        """get_dm_messages matches a prefix with LIKE, so it could mix threads."""
        twin = CHAT[:10] + 'ff' * 27
        device.mc.add(contact(twin, 'Twin', type=2))
        db.upsert_contact(twin, name='Twin', type=2, source='device')

        response = visitor.get(f'/api/dm/messages?conversation_id=pk_{CHAT[:10]}')

        assert response.status_code == 403

    def test_unread_badges_show_chat_threads_only(self, visitor):
        assert unread_keys(visitor) == {'pk_' + CHAT}

    def test_search_returns_chat_threads_only(self, visitor):
        assert search_dm_keys(visitor) == {CHAT}


class TestOwnerRead:

    def test_owner_sees_every_thread(self, owner):
        assert conversation_keys(owner) == {k[:12] for k in CONTACTS}
        assert unread_keys(owner) == {'pk_' + k for k in CONTACTS}
        assert search_dm_keys(owner) == set(CONTACTS)
        response = owner.get(f'/api/dm/messages?conversation_id=pk_{REPEATER}')
        assert response.status_code == 200
        assert b'reply from Hilltop' in response.data

    def test_auth_off_shows_every_thread(self, make_app, device, db):
        _seed(db, device)
        app = make_app(manager=device.dm, auth='off')
        with app.test_client() as c:
            assert conversation_keys(c) == {k[:12] for k in CONTACTS}
            assert c.get(f'/api/dm/messages?conversation_id=pk_{ROOM}').status_code == 200


# ================================================================
# 3. Live push: a non-chat DM reaches the owners' room only
# ================================================================

def receive(device, sender, text):
    device.receive(Event(EventType.CONTACT_MSG_RECV, {
        'type': 'PRIV', 'pubkey_prefix': sender[:12], 'text': text, 'txt_type': 0,
        'sender_timestamp': 200, 'path_len': 1, 'SNR': 5.0,
    }))


def dm_pushes(device):
    return [(e.data['content'], e.kwargs.get('to'), 'owner_only' in e.data)
            for e in device.socketio.emits
            if e.event == 'new_message' and e.data.get('type') == 'dm']


class TestLivePush:

    @pytest.fixture(autouse=True)
    def seeded(self, device, db):
        _seed(db, device)

    def test_repeater_reply_goes_to_the_owner_room_only(self, device):
        receive(device, REPEATER, 'OK - reboot')

        assert dm_pushes(device) == [('OK - reboot', OWNER_ROOM, False)]

    def test_untyped_sender_goes_to_the_owner_room_only(self, device):
        receive(device, UNTYPED, 'hm')

        assert dm_pushes(device) == [('hm', OWNER_ROOM, False)]

    def test_chat_dm_is_broadcast(self, device):
        receive(device, CHAT, 'hi all')

        assert dm_pushes(device) == [('hi all', None, False)]


def _socket(app, http_client, **kwargs):
    from app.main import socketio
    return socketio.test_client(app, namespace='/chat', flask_test_client=http_client,
                                **kwargs)


def test_real_socketio_delivers_a_room_push_to_owners_only(demo_app):
    """End to end through Flask-SocketIO and the bus bridge: the anonymous
    visitor's socket gets the chat DM only, the owner's both."""
    from app.web.socketio_bridge import SocketIOBridge
    from app.main import socketio

    token = demo_app.auth.pair_with_password(PASSWORD, 'owner', role='owner')['token']
    with demo_app.test_client() as v_http, demo_app.test_client() as o_http:
        visitor = _socket(demo_app, v_http)
        owner = _socket(demo_app, o_http, headers={'X-MC-Token': token})
        assert visitor.is_connected('/chat') and owner.is_connected('/chat')
        for c in (visitor, owner):
            c.get_received('/chat')

        bridge = SocketIOBridge(socketio)
        bridge('new_message', {'type': 'dm', 'content': 'OK - reboot', 'owner_only': True})
        bridge('new_message', {'type': 'dm', 'content': 'hi all', 'owner_only': False})

        def received(c):
            return [r['args'][0] for r in c.get_received('/chat')
                    if r['name'] == 'new_message']

        assert received(owner) == [{'type': 'dm', 'content': 'OK - reboot'},
                                   {'type': 'dm', 'content': 'hi all'}]
        assert received(visitor) == [{'type': 'dm', 'content': 'hi all'}]
        visitor.disconnect(namespace='/chat')
        owner.disconnect(namespace='/chat')


def test_observer_status_reaches_owners_only(demo_app):
    """Broker names, their errors and the radio's key never reach a viewer."""
    from app.web.socketio_bridge import SocketIOBridge
    from app.main import socketio

    token = demo_app.auth.pair_with_password(PASSWORD, 'owner', role='owner')['token']
    with demo_app.test_client() as v_http, demo_app.test_client() as o_http:
        visitor = _socket(demo_app, v_http)
        owner = _socket(demo_app, o_http, headers={'X-MC-Token': token})
        for c in (visitor, owner):
            c.get_received('/chat')
        status = {'enabled': True, 'brokers': [{'id': 1, 'name': 'Home', 'connected': False,
                                                'last_error': 'login refused'}]}
        SocketIOBridge(socketio)('observer_status', status)

        def received(c):
            return [r['args'][0] for r in c.get_received('/chat')
                    if r['name'] == 'observer_status']

        assert received(owner) == [status]
        assert received(visitor) == []
        visitor.disconnect(namespace='/chat')
        owner.disconnect(namespace='/chat')


def test_auth_off_socket_joins_the_owner_room(make_app):
    from app.main import socketio
    app = make_app(auth='off')
    with app.test_client() as http:
        sc = _socket(app, http)
        sc.get_received('/chat')
        socketio.emit('new_message', {'content': 'x'}, namespace='/chat', to=OWNER_ROOM)
        assert [r['args'][0] for r in sc.get_received('/chat')] == [{'content': 'x'}]
        sc.disconnect(namespace='/chat')


# ================================================================
# 4. CLI commands and replies (txt_type 1-3) from a chat contact
# ================================================================

class TestCliTextFromAChatContact:
    """A chat contact can send a CLI command (txt_type 3) or get one; viewers
    see neither on 2.x (the v1 read model already hid them)."""

    @pytest.fixture
    def cli_dm(self, demo_app, db):
        db.insert_direct_message(CHAT, 'in', 'password secret-cli', 300, txt_type=3)
        return demo_app

    def test_viewer_does_not_get_cli_texts(self, cli_dm, visitor):
        msgs = visitor.get(f'/api/dm/messages?conversation_id=pk_{CHAT}').get_json()['messages']
        assert msgs and all('secret-cli' not in (m.get('content') or '') for m in msgs)
        convs = visitor.get('/api/dm/conversations').get_json()['conversations']
        chat = [c for c in convs if c['conversation_id'] == f'pk_{CHAT}'][0]
        assert 'secret-cli' not in chat['last_message_preview']
        hits = visitor.get('/api/messages/search?q=secret').get_json().get('results', [])
        assert not [h for h in hits if 'secret-cli' in str(h)]

    def test_owner_still_gets_them(self, cli_dm, owner):
        msgs = owner.get(f'/api/dm/messages?conversation_id=pk_{CHAT}').get_json()['messages']
        assert any('secret-cli' in (m.get('content') or '') for m in msgs)

    def test_cli_text_from_a_chat_contact_is_pushed_to_owners_only(self, device, db):
        _seed(db, device)
        device.receive(Event(EventType.CONTACT_MSG_RECV, {
            'type': 'PRIV', 'pubkey_prefix': CHAT[:12], 'text': 'reboot', 'txt_type': 3,
            'sender_timestamp': 400, 'path_len': 1, 'SNR': 5.0,
        }))
        assert dm_pushes(device) == [('reboot', OWNER_ROOM, False)]
