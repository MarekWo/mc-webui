"""
Regression tests for demo mode and direct messages to non-chat contacts.

The hole: a locked demo visitor could send DMs, and repeater firmware runs a
plain-text DM from a client that is admin on it as a CLI command
(simple_repeater MyMesh.cpp: PAYLOAD_TYPE_TXT_MSG && client->isAdmin() →
handleCommand). If the demo radio is admin on a repeater, a visitor could DM
it `reboot` or `password x`, and the reply landed in a DM thread every other
visitor could read. Room servers and sensors read DMs the same way.

So while locked, a visitor may DM chat contacts only (type 1, checked on the
contact actually addressed), and the DM threads with any other type are not
shown anywhere: conversation list, message read, unread badges, search and the
live Socket.IO push. The unlocked owner, and an instance with demo mode off,
keep full access.

Run: python -m pytest tests/test_demo_dm.py -v
"""

import asyncio
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip('meshcore', reason='app.device_manager needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app import demo_guard  # noqa: E402
from app.config import config  # noqa: E402
from app.database import Database  # noqa: E402
from app.device_manager import DeviceManager  # noqa: E402

CHAT = 'a1' * 32
REPEATER = 'b2' * 32
ROOM = 'c3' * 32
SENSOR = 'd4' * 32
UNTYPED = 'e5' * 32
ACK = 'deadbeef'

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

@pytest.fixture(autouse=True)
def demo_settings():
    """A locked demo with an unlock code; the real config is restored after."""
    saved = (config.MC_DEMO, config.MC_DEMO_TRUSTED_NETS,
             config.MC_DEMO_UNLOCK_CODE, config.MC_TRUST_PROXY)
    config.MC_DEMO = True
    config.MC_DEMO_TRUSTED_NETS = ''
    config.MC_DEMO_UNLOCK_CODE = 'correct horse'
    config.MC_TRUST_PROXY = False
    yield config
    (config.MC_DEMO, config.MC_DEMO_TRUSTED_NETS,
     config.MC_DEMO_UNLOCK_CODE, config.MC_TRUST_PROXY) = saved


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)


class FakeCommands:
    def __init__(self):
        self.sent = []

    def send_msg(self, contact, text, timestamp=None, attempt=0):
        self.sent.append((contact['public_key'], text))
        return Event(EventType.MSG_SENT, {'type': 0, 'expected_ack': bytes.fromhex(ACK),
                                          'suggested_timeout': 10000})


class FakeMC:
    def __init__(self, contacts):
        self.commands = FakeCommands()
        self.contacts = {}
        for key, (name, ctype) in contacts.items():
            c = {'public_key': key, 'adv_name': name}
            if ctype is not None:
                c['type'] = ctype
            self.contacts[key] = c

    def get_contact_by_name(self, name):
        return next((c for c in self.contacts.values() if c['adv_name'] == name), None)

    def get_contact_by_key_prefix(self, prefix):
        prefix = (prefix or '').lower()
        return next((c for c in self.contacts.values()
                     if c['public_key'].startswith(prefix)), None)


@pytest.fixture
def radio(loop, tmp_path):
    """A real DeviceManager over a fake radio, with a DM thread per contact."""
    db = Database(tmp_path / 'test.db')
    for key, (name, ctype) in CONTACTS.items():
        db.upsert_contact(key, name=name, type=ctype or 0, source='device')
        db.insert_direct_message(key, 'out', f'cmd to {name}', 100)
        db.insert_direct_message(key, 'in', f'reply from {name}', 101)

    emitted = []
    manager = DeviceManager(
        config=SimpleNamespace(MC_DEVICE_NAME='auto'), db=db,
        socketio=SimpleNamespace(emit=lambda *a, **k: emitted.append((a, k))))
    manager.mc = FakeMC(CONTACTS)
    manager._connected = True
    manager._loop = loop
    manager.execute = lambda coro, timeout=None: coro   # send_msg is sync here
    manager.emitted = emitted

    async def retry_task(*args):
        return None

    manager._dm_retry_task = retry_task
    return manager


@pytest.fixture
def client(radio, monkeypatch):
    from flask import Flask

    from app.meshcore import cli
    from app.routes import api as api_module

    monkeypatch.setattr(cli, '_get_dm', lambda: radio)
    # The ACK lookup in GET /dm/messages goes through cli too; keep it local.
    monkeypatch.setattr(cli, 'check_dm_delivery', lambda codes: (True, {}, ''))

    app = Flask(__name__)
    app.register_blueprint(api_module.api_bp)
    app.db = radio.db
    app.device_manager = radio
    with app.test_client() as test_client:
        test_client.radio = radio
        yield test_client


def unlock(client):
    client.set_cookie(demo_guard.UNLOCK_COOKIE, demo_guard.unlock_token())


def send(client, recipient, text='reboot'):
    return client.post('/api/dm/messages', json={'recipient': recipient, 'text': text})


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
            self, client, recipient):
        response = send(client, recipient)

        assert response.status_code == 403
        assert response.get_json()['success'] is False
        assert client.radio.mc.commands.sent == []
        assert client.radio._retry_tasks == {}

    def test_stored_type_does_not_override_the_device(self, client):
        """An old DB row may say chat for a repeater; the device decides."""
        client.radio.db.upsert_contact(REPEATER, name='Hilltop', type=1, source='device')

        assert send(client, REPEATER).status_code == 403
        assert client.radio.mc.commands.sent == []

    def test_stored_type_fills_in_when_the_device_has_none(self, client):
        client.radio.db.upsert_contact(UNTYPED, name='Mystery', type=1, source='device')

        assert send(client, UNTYPED, 'hi').status_code == 200

    @pytest.mark.parametrize('recipient', [CHAT, CHAT[:12], 'Alice'])
    def test_chat_contact_is_still_allowed(self, client, recipient):
        response = send(client, recipient, 'hello')

        assert response.status_code == 200, response.get_json()
        assert client.radio.mc.commands.sent == [(CHAT, 'hello')]

    def test_console_cannot_send_a_dm_or_a_cli_command(self):
        for line in ('msg Hilltop reboot', 'cmd Hilltop reboot', 'cli Hilltop reboot'):
            assert demo_guard.console_command_is_blocked(line) is True


class TestOwnerSend:

    @pytest.mark.parametrize('recipient', [REPEATER, 'Hilltop', ROOM, SENSOR, UNTYPED])
    def test_unlocked_owner_may_dm_any_contact(self, client, recipient):
        unlock(client)

        assert send(client, recipient).status_code == 200
        assert len(client.radio.mc.commands.sent) == 1

    def test_demo_off_changes_nothing(self, client, demo_settings):
        demo_settings.MC_DEMO = False

        assert send(client, REPEATER).status_code == 200
        assert client.radio.mc.commands.sent == [(REPEATER, 'reboot')]

    def test_send_dm_defaults_to_no_restriction(self, radio):
        """Callers that do not pass chat_only (console, retries) are unchanged."""
        assert radio.send_dm(REPEATER, 'ver')['success'] is True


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

    def test_conversation_list_shows_chat_threads_only(self, client):
        assert conversation_keys(client) == {CHAT[:12]}

    @pytest.mark.parametrize('conv', [
        'pk_' + REPEATER, 'pk_' + REPEATER[:12], 'name_Hilltop',
        'pk_' + ROOM, 'pk_' + SENSOR, 'pk_' + UNTYPED,
        'pk_', 'name_Nobody',
    ])
    def test_non_chat_thread_cannot_be_read(self, client, conv):
        response = client.get(f'/api/dm/messages?conversation_id={conv}')

        assert response.status_code == 403
        assert b'reply from' not in response.data
        assert b'cmd to' not in response.data

    def test_chat_thread_can_be_read(self, client):
        data = client.get(f'/api/dm/messages?conversation_id=pk_{CHAT}').get_json()

        assert [m['content'] for m in data['messages']] == ['cmd to Alice', 'reply from Alice']

    def test_prefix_shared_by_a_chat_and_a_repeater_is_refused(self, client):
        """get_dm_messages matches a prefix with LIKE, so it could mix threads."""
        twin = CHAT[:10] + 'ff' * 27
        client.radio.mc.contacts[twin] = {'public_key': twin, 'adv_name': 'Twin', 'type': 2}
        client.radio.db.upsert_contact(twin, name='Twin', type=2, source='device')

        response = client.get(f'/api/dm/messages?conversation_id=pk_{CHAT[:10]}')

        assert response.status_code == 403

    def test_unread_badges_show_chat_threads_only(self, client):
        assert unread_keys(client) == {'pk_' + CHAT}

    def test_search_returns_chat_threads_only(self, client):
        assert search_dm_keys(client) == {CHAT}


class TestOwnerRead:

    def test_unlocked_owner_sees_every_thread(self, client):
        unlock(client)

        assert conversation_keys(client) == {k[:12] for k in CONTACTS}
        assert unread_keys(client) == {'pk_' + k for k in CONTACTS}
        assert search_dm_keys(client) == set(CONTACTS)
        response = client.get(f'/api/dm/messages?conversation_id=pk_{REPEATER}')
        assert response.status_code == 200
        assert b'reply from Hilltop' in response.data

    def test_demo_off_shows_every_thread(self, client, demo_settings):
        demo_settings.MC_DEMO = False

        assert conversation_keys(client) == {k[:12] for k in CONTACTS}
        assert client.get(f'/api/dm/messages?conversation_id=pk_{ROOM}').status_code == 200


# ================================================================
# 3. Live push: a non-chat DM reaches the owner's room only
# ================================================================

def receive(radio, sender, text):
    event = Event(EventType.CONTACT_MSG_RECV, {
        'pubkey_prefix': sender[:12], 'text': text, 'txt_type': 0,
        'timestamp': 200, 'sender_timestamp': 200,
    })
    asyncio.run_coroutine_threadsafe(
        radio._on_dm_received(event), radio._loop).result(timeout=5)


def dm_pushes(radio):
    return [(a[1]['content'], k.get('to')) for a, k in radio.emitted
            if a[0] == 'new_message' and a[1].get('type') == 'dm']


class TestLivePush:

    def test_repeater_reply_goes_to_the_owner_room_only(self, radio):
        receive(radio, REPEATER, 'OK - reboot')

        assert dm_pushes(radio) == [('OK - reboot', demo_guard.OWNER_ROOM)]

    def test_untyped_sender_goes_to_the_owner_room_only(self, radio):
        receive(radio, UNTYPED, 'hm')

        assert dm_pushes(radio) == [('hm', demo_guard.OWNER_ROOM)]

    def test_chat_dm_is_broadcast(self, radio):
        receive(radio, CHAT, 'hi all')

        assert dm_pushes(radio) == [('hi all', None)]

    def test_demo_off_broadcasts_everything(self, radio, demo_settings):
        demo_settings.MC_DEMO = False

        receive(radio, REPEATER, 'OK')

        assert dm_pushes(radio) == [('OK', None)]


class TestOwnerRoom:
    """Only an unlocked client joins the room the non-chat pushes go to."""

    @pytest.fixture
    def joined(self, monkeypatch):
        from app import main
        rooms = []
        monkeypatch.setattr(main, 'join_room', rooms.append)
        return rooms

    def connect(self, cookie=None):
        from flask import Flask

        from app import main
        app = Flask(__name__)
        headers = {'Cookie': f'{demo_guard.UNLOCK_COOKIE}={cookie}'} if cookie else {}
        with app.test_request_context('/socket.io/', headers=headers):
            main.handle_chat_connect()

    def test_visitor_does_not_join(self, joined):
        self.connect()
        assert joined == []

    def test_wrong_cookie_does_not_join(self, joined):
        self.connect('nope')
        assert joined == []

    def test_owner_joins(self, joined):
        self.connect(demo_guard.unlock_token())
        assert joined == [demo_guard.OWNER_ROOM]


def test_real_socketio_delivers_a_room_push_to_the_owner_only():
    """End to end through Flask-SocketIO: the fakes above only record `to`."""
    from flask import Flask
    from flask_socketio import SocketIO

    from app import main

    app = Flask(__name__)
    sio = SocketIO(app, async_mode='threading')
    sio.on('connect', namespace='/chat')(main.handle_chat_connect)

    visitor = sio.test_client(app, namespace='/chat')
    owner_http = app.test_client()
    owner_http.set_cookie(demo_guard.UNLOCK_COOKIE, demo_guard.unlock_token())
    owner = sio.test_client(app, namespace='/chat', flask_test_client=owner_http)
    for c in (visitor, owner):
        c.get_received('/chat')

    sio.emit('new_message', {'type': 'dm', 'content': 'OK - reboot'},
             namespace='/chat', to=demo_guard.OWNER_ROOM)
    sio.emit('new_message', {'type': 'dm', 'content': 'hi all'}, namespace='/chat')

    def contents(c):
        return [r['args'][0]['content'] for r in c.get_received('/chat')]

    assert contents(owner) == ['OK - reboot', 'hi all']
    assert contents(visitor) == ['hi all']
