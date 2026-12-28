"""
Regression tests for DeviceManager.send_dm() and its callers.

A DM addressed by public-key prefix:

send_dm() used to find the contact by prefix, send the message on air and
then store the row under the prefix, which broke the contacts foreign key:
the caller got 'FOREIGN KEY constraint failed' for a message that was sent,
nothing was stored and nothing retried. The prefix is now resolved to the
full key before anything is sent, and an unknown or ambiguous prefix fails
before anything goes on air.

Every recipient path (web UI / API via app.meshcore.cli.send_dm, console
`msg`) ends in DeviceManager.send_dm, so these tests cover them all.

Run: python -m pytest tests/test_dm_send.py -v
"""

import asyncio
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip('meshcore', reason='app.device_manager needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.database import Database  # noqa: E402
from app.device_manager import DeviceManager  # noqa: E402

PUB = 'b1' * 32
TWIN = 'b1' * 6 + 'ff' * 26      # shares PUB's first 12 hex chars
OTHER = 'c2' * 32
TEXT = 'hello'
ACK = 'deadbeef'


class FakeCommands:
    def __init__(self):
        self.sent = []
        self.reply = None       # event to answer send_msg with, instead of MSG_SENT

    def send_msg(self, contact, text, timestamp=None, attempt=0):
        self.sent.append(contact['public_key'])
        if self.reply is not None:
            return self.reply
        return Event(EventType.MSG_SENT, {'type': 0, 'expected_ack': bytes.fromhex(ACK),
                                          'suggested_timeout': 10000})


class FakeMC:
    def __init__(self, *pubkeys):
        self.commands = FakeCommands()
        self.contacts = {k: {'public_key': k, 'adv_name': f'n{i}'}
                         for i, k in enumerate(pubkeys)}

    def get_contact_by_key_prefix(self, prefix):
        # Same as meshcore 2.3: the first match wins, ambiguity is not checked.
        prefix = (prefix or '').lower()
        if not prefix:
            return None
        return next((c for c in self.contacts.values()
                     if c['public_key'].startswith(prefix)), None)

    def get_contact_by_name(self, name):
        return next((c for c in self.contacts.values() if c['adv_name'] == name), None)


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)


def make_manager(loop, *pubkeys):
    tmp = tempfile.mkdtemp()
    db = Database(Path(tmp) / 'test.db')
    for k in pubkeys:
        db.upsert_contact(k, name=k[:4], source='device')
    manager = DeviceManager(config=SimpleNamespace(MC_DEVICE_NAME='auto'),
                            db=db, socketio=SimpleNamespace(emit=lambda *a, **k: None))
    manager.mc = FakeMC(*pubkeys)
    manager._connected = True
    manager._loop = loop
    manager.execute = lambda coro, timeout=None: coro   # send_msg is sync here
    manager.retried = []

    async def retry_task(dm_id, contact, *args):
        manager.retried.append((dm_id, contact['public_key']))

    manager._dm_retry_task = retry_task
    return manager


def finish_retries(manager):
    for task in manager._retry_tasks.values():
        task.result(timeout=5)


class TestKeyPrefix:
    def test_prefix_is_stored_and_retried_under_the_full_key(self, loop):
        dm = make_manager(loop, PUB, OTHER)

        result = dm.send_dm(PUB[:12], TEXT)

        assert result['success'] is True, result
        assert dm.mc.commands.sent == [PUB]
        row = dm.db.get_dm_by_id(result['id'])
        assert row['contact_pubkey'] == PUB
        assert row['expected_ack'] == ACK
        assert dm._pending_acks[ACK] == result['id']
        finish_retries(dm)
        assert dm.retried == [(result['id'], PUB)]

    def test_uppercase_prefix(self, loop):
        dm = make_manager(loop, PUB)
        result = dm.send_dm(PUB[:16].upper(), TEXT)
        assert result['success'] is True, result
        assert dm.db.get_dm_by_id(result['id'])['contact_pubkey'] == PUB

    def test_full_key_still_works(self, loop):
        dm = make_manager(loop, PUB, TWIN)
        result = dm.send_dm(PUB, TEXT)
        assert result['success'] is True, result
        assert dm.mc.commands.sent == [PUB]

    def test_ambiguous_prefix_sends_nothing(self, loop):
        dm = make_manager(loop, PUB, TWIN)

        result = dm.send_dm(PUB[:12], TEXT)

        assert result['success'] is False
        assert result['error_kind'] == 'ambiguous'
        assert 'matches 2 contacts' in result['error']
        assert dm.mc.commands.sent == []
        assert dm.db.get_dm_by_id(1) is None
        assert dm._retry_tasks == {}

    def test_longer_prefix_disambiguates(self, loop):
        dm = make_manager(loop, PUB, TWIN)
        result = dm.send_dm(TWIN[:14], TEXT)
        assert result['success'] is True, result
        assert dm.mc.commands.sent == [TWIN]

    @pytest.mark.parametrize('key', ['a0' * 6, '', '   '])
    def test_unknown_or_empty_key_sends_nothing(self, loop, key):
        dm = make_manager(loop, PUB)

        result = dm.send_dm(key, TEXT)

        assert result['success'] is False
        assert result['error_kind'] == 'not_found'
        assert result['error'].startswith('Contact not on device.')
        assert dm.mc.commands.sent == []
        assert dm._retry_tasks == {}


class TestCallers:
    """The routes that take a recipient pass a prefix straight through."""

    def test_api_cli_wrapper_with_prefix(self, loop, monkeypatch):
        from app.meshcore import cli
        dm = make_manager(loop, PUB)
        monkeypatch.setattr(cli, '_get_dm', lambda: dm)

        success, result = cli.send_dm(PUB[:12], TEXT)

        assert success is True, result
        assert dm.db.get_dm_by_id(result['id'])['contact_pubkey'] == PUB

    def test_api_cli_wrapper_with_name(self, loop, monkeypatch):
        from app.meshcore import cli
        dm = make_manager(loop, PUB, OTHER)
        monkeypatch.setattr(cli, '_get_dm', lambda: dm)

        success, result = cli.send_dm('n1', TEXT)

        assert success is True, result
        assert dm.mc.commands.sent == [OTHER]

    def test_console_msg_with_prefix(self, loop, monkeypatch):
        from app import main
        dm = make_manager(loop, PUB)
        monkeypatch.setattr(main, 'device_manager', dm)

        assert main._execute_console_command(['msg', PUB[:12], 'hello', 'there']) == 'DM sent'
        assert dm.mc.commands.sent == [PUB]
        assert dm.db.get_dm_by_id(1)['contact_pubkey'] == PUB

    def test_console_msg_with_ambiguous_prefix(self, loop, monkeypatch):
        from app import main
        dm = make_manager(loop, PUB, TWIN)
        monkeypatch.setattr(main, 'device_manager', dm)

        reply = main._execute_console_command(['msg', PUB[:12], 'hello'])

        assert 'matches 2 contacts' in reply
        assert dm.mc.commands.sent == []


class TestErrorReply:
    """An ERROR reply to send_msg says why, and stores nothing."""

    @pytest.mark.parametrize('payload, expected', [
        ({'error_code': 3, 'code_string': 'ERR_CODE_TABLE_FULL'},
         'Device error sending DM: ERR_CODE_TABLE_FULL'),
        ({'error_code': 7}, 'Device error sending DM: error_code=7'),
        ({'reason': 'invalid_contact'}, 'Device error sending DM: invalid_contact'),
    ])
    def test_refusal_reason_is_reported(self, loop, payload, expected):
        dm = make_manager(loop, PUB)
        dm.mc.commands.reply = Event(EventType.ERROR, payload)

        result = dm.send_dm(PUB, TEXT)

        assert result == {'success': False, 'error_kind': 'device', 'error': expected}
        assert dm.db.get_dm_by_id(1) is None
        assert dm._retry_tasks == {}

    def test_lost_reply_is_a_timeout(self, loop):
        dm = make_manager(loop, PUB)
        dm.mc.commands.reply = Event(EventType.ERROR, {'reason': 'no_event_received'})

        result = dm.send_dm(PUB, TEXT)

        assert result == {'success': False, 'timed_out': True, 'error_kind': 'timeout',
                          'error': 'Device error sending DM: device not responding (timeout)'}
        assert dm.db.get_dm_by_id(1) is None


class TestFindContact:
    """Repeater, remote-CLI and contact commands resolve a name or key the same way."""

    def test_name_wins(self, loop):
        dm = make_manager(loop, PUB, TWIN)
        assert dm.find_contact('n1') == (dm.mc.contacts[TWIN], None)

    def test_full_key_and_unique_prefix(self, loop):
        dm = make_manager(loop, PUB, TWIN, OTHER)
        assert dm.find_contact(PUB) == (dm.mc.contacts[PUB], None)
        assert dm.find_contact(OTHER[:8].upper()) == (dm.mc.contacts[OTHER], None)

    def test_ambiguous_prefix_is_refused(self, loop):
        dm = make_manager(loop, PUB, TWIN)
        contact, error = dm.find_contact(PUB[:12])
        assert contact is None
        assert error == (f'Key prefix {PUB[:12]} matches 2 contacts. '
                         f'Use a longer prefix or the full public key.')

    @pytest.mark.parametrize('key', ['a0a0a0', ''])
    def test_unknown(self, loop, key):
        dm = make_manager(loop, PUB)
        assert dm.find_contact(key) == (None, f'Contact not found: {key}')

    def test_not_connected(self, loop):
        dm = make_manager(loop, PUB)
        dm._connected = False
        assert dm.find_contact(PUB) == (None, f'Contact not found: {PUB}')

    def test_repeater_command_with_ambiguous_prefix_sends_nothing(self, loop):
        dm = make_manager(loop, PUB, TWIN)
        executed = []
        dm.execute = lambda coro, timeout=None: executed.append(coro)

        result = dm.repeater_req_status(PUB[:12])

        assert result['success'] is False
        assert 'matches 2 contacts' in result['error']
        assert executed == []

    def test_console_change_flags(self, loop, monkeypatch):
        from app import main
        dm = make_manager(loop, PUB, TWIN, OTHER)
        monkeypatch.setattr(main, 'device_manager', dm)

        assert 'matches 2 contacts' in main._execute_console_command(['change_flags', PUB[:12]])
        assert main._execute_console_command(['change_flags', OTHER[:12]]).startswith('n2: flags 0')
        assert main._execute_console_command(['change_flags', 'nobody']) \
            == 'Error: Contact not found: nobody'


class TestDmRouteStatus:
    """POST /api/dm/messages: caller mistakes are 4xx, radio trouble stays 5xx.

    The web UI (dm.js sendMessage) reads only success/error from the JSON
    body, so the status code changes nothing it shows.
    """

    @pytest.fixture
    def post(self, loop):
        from flask import Flask
        from app.routes import api as api_module

        def post(dm, recipient, text=TEXT):
            app = Flask(__name__)
            app.register_blueprint(api_module.api_bp)
            app.db = dm.db
            app.device_manager = dm
            with app.test_client() as client:
                return client.post('/api/dm/messages',
                                   json={'recipient': recipient, 'text': text})
        return post

    def test_sent(self, loop, post):
        dm = make_manager(loop, PUB)
        resp = post(dm, PUB[:12])
        assert resp.status_code == 200
        assert resp.get_json()['success'] is True

    def test_unknown_contact_is_404(self, loop, post):
        resp = post(make_manager(loop, PUB), 'a0' * 6)
        assert resp.status_code == 404
        assert resp.get_json()['error'].startswith('Contact not on device.')

    def test_ambiguous_prefix_is_400(self, loop, post):
        resp = post(make_manager(loop, PUB, TWIN), PUB[:12])
        assert resp.status_code == 400
        assert 'matches 2 contacts' in resp.get_json()['error']

    def test_missing_fields_are_400(self, loop, post):
        dm = make_manager(loop, PUB)
        assert post(dm, '').status_code == 400
        assert post(dm, PUB, text='').status_code == 400

    def test_not_connected_is_503(self, loop, post):
        dm = make_manager(loop, PUB)
        dm._connected = False
        resp = post(dm, PUB)
        assert resp.status_code == 503
        assert resp.get_json() == {'success': False, 'error': 'Device not connected'}

    @pytest.mark.parametrize('payload', [{'reason': 'no_event_received'},
                                         {'error_code': 3}])
    def test_radio_failure_is_500(self, loop, post, payload):
        dm = make_manager(loop, PUB)
        dm.mc.commands.reply = Event(EventType.ERROR, payload)
        resp = post(dm, PUB)
        assert resp.status_code == 500
        assert resp.get_json()['error'].startswith('Device error sending DM: ')


# ================================================================
# Incoming DM from a sender known only by key prefix
# ================================================================

def incoming(prefix, text='hi', sender_timestamp=1795000000):
    return Event(EventType.CONTACT_MSG_RECV, {
        'type': 'PRIV', 'pubkey_prefix': prefix, 'text': text, 'txt_type': 0,
        'sender_timestamp': sender_timestamp, 'path_len': 1, 'SNR': 5.0})


def receive(dm, event):
    asyncio.run_coroutine_threadsafe(dm._on_dm_received(event), dm._loop).result(timeout=5)


def contacts_rows(db):
    with db._connect() as conn:
        return [r['public_key'] for r in conn.execute('SELECT public_key FROM contacts')]


def dm_rows(db):
    with db._connect() as conn:
        return [dict(r) for r in conn.execute(
            'SELECT id, contact_pubkey, content FROM direct_messages ORDER BY id')]


@pytest.fixture
def receiver(loop):
    """A manager whose radio holds no contacts yet, recording emits and refreshes."""
    dm = make_manager(loop)
    dm.emitted = []
    dm.socketio = SimpleNamespace(emit=lambda event, data, namespace=None:
                                  dm.emitted.append((event, data)))
    dm.refreshes = []
    dm.on_refresh = None        # callable run by the contacts refresh, or an exception

    async def get_contacts(lastmod=0, timeout=5):
        dm.refreshes.append(lastmod)
        if isinstance(dm.on_refresh, Exception):
            raise dm.on_refresh
        if dm.on_refresh:
            dm.on_refresh()

    dm.mc.commands.get_contacts = get_contacts
    return dm


def put_on_radio(dm, key, in_db=True, **fields):
    # mc.contacts entries as the meshcore library builds them: the name is
    # 'adv_name', there is no 'name' key
    dm.mc.contacts[key] = {'public_key': key, 'adv_name': 'Kosu', 'type': 1, 'flags': 0,
                           **fields}
    if in_db:
        dm.db.upsert_contact(key, name='Kosu', source='device')


class TestIncomingPrefix:
    def test_known_prefix_is_stored_under_the_full_key(self, receiver):
        put_on_radio(receiver, PUB)
        receive(receiver, incoming(PUB[:12]))
        assert [r['contact_pubkey'] for r in dm_rows(receiver.db)] == [PUB]
        assert receiver.refreshes == []
        assert receiver.emitted[0][1]['contact_pubkey'] == PUB

    def test_contact_the_app_has_not_fetched_yet_is_refreshed(self, receiver):
        """The firmware added the contact itself; mc.contacts lags behind."""
        receiver.on_refresh = lambda: put_on_radio(receiver, PUB, in_db=False)

        receive(receiver, incoming(PUB[:12]))

        assert len(receiver.refreshes) == 1
        assert [r['contact_pubkey'] for r in dm_rows(receiver.db)] == [PUB]
        assert contacts_rows(receiver.db) == [PUB]
        assert receiver.emitted[0][1]['contact_pubkey'] == PUB

    def test_unresolved_prefix_creates_no_contact(self, receiver):
        receiver.on_refresh = ConnectionError('link down')

        receive(receiver, incoming(PUB[:12], 'who am i'))

        assert dm_rows(receiver.db) == [{'id': 1, 'contact_pubkey': None, 'content': 'who am i'}]
        assert contacts_rows(receiver.db) == []
        assert receiver.emitted == []

    def test_unresolved_retry_is_deduplicated(self, receiver):
        receive(receiver, incoming(PUB[:12], 'who am i'))
        receive(receiver, incoming(PUB[:12], 'who am i'))           # firmware retry
        receive(receiver, incoming(PUB[:12], 'who am i', sender_timestamp=1795000099))
        assert len(dm_rows(receiver.db)) == 2

    def test_ambiguous_prefix_creates_no_contact(self, receiver):
        put_on_radio(receiver, PUB)
        put_on_radio(receiver, TWIN)

        receive(receiver, incoming(PUB[:12]))

        assert dm_rows(receiver.db)[0]['contact_pubkey'] is None
        assert sorted(contacts_rows(receiver.db)) == sorted([PUB, TWIN])

    def test_next_dm_from_the_sender_brings_the_earlier_one_back(self, receiver):
        receive(receiver, incoming(PUB[:12], 'first'))
        put_on_radio(receiver, PUB)

        receive(receiver, incoming(PUB[:12], 'second', sender_timestamp=1795000099))

        assert [(r['contact_pubkey'], r['content']) for r in dm_rows(receiver.db)] \
            == [(PUB, 'first'), (PUB, 'second')]
        assert sorted(m['content'] for m in receiver.db.get_dm_messages(PUB)) == ['first', 'second']

    def test_contact_sync_brings_it_back(self, receiver):
        receive(receiver, incoming(PUB[:12], 'first'))
        put_on_radio(receiver, PUB, in_db=False)

        receiver._sync_contacts_to_db()

        assert dm_rows(receiver.db)[0]['contact_pubkey'] == PUB
        assert [c['contact_pubkey'] for c in receiver.db.get_dm_conversations()] == [PUB]


class TestIncomingSenderName:
    """The sender's name comes from the device contact ('adv_name') when the
    database does not know the contact yet."""

    def contact_name(self, db, key):
        with db._connect() as conn:
            return conn.execute('SELECT name FROM contacts WHERE public_key = ?',
                                (key,)).fetchone()['name']

    def test_prefix_sender_known_only_on_the_device(self, receiver):
        put_on_radio(receiver, PUB, in_db=False)

        receive(receiver, incoming(PUB[:12]))

        assert receiver.emitted[0][1]['sender'] == 'Kosu'
        assert self.contact_name(receiver.db, PUB) == 'Kosu'

    def test_full_key_sender_known_only_on_the_device(self, receiver):
        put_on_radio(receiver, PUB, in_db=False)
        event = incoming(PUB[:12])
        event.payload['public_key'] = PUB

        receive(receiver, event)

        assert receiver.emitted[0][1]['sender'] == 'Kosu'
        assert self.contact_name(receiver.db, PUB) == 'Kosu'

    def test_sender_found_after_a_contacts_refresh(self, receiver):
        receiver.on_refresh = lambda: put_on_radio(receiver, PUB, in_db=False)

        receive(receiver, incoming(PUB[:12]))

        assert receiver.emitted[0][1]['sender'] == 'Kosu'


class TestIncomingSenderTypeAndFlags:
    """A DM carries no contact type or flags; the upsert must not reset them."""

    def type_and_flags(self, db, key):
        c = db.get_contact(key)
        return c['type'], c['flags']

    def test_repeater_known_only_in_the_db_stays_a_repeater(self, receiver):
        receiver.db.upsert_contact(PUB, name='Hill', type=2, flags=1, source='advert')

        receive(receiver, incoming(PUB[:12]))

        assert self.type_and_flags(receiver.db, PUB) == (2, 1)
        assert receiver.db.get_contact(PUB)['source'] == 'message'
        assert receiver.emitted[0][1]['sender'] == 'Hill'

    def test_device_contact_supplies_type_and_flags(self, receiver):
        put_on_radio(receiver, PUB, in_db=False, type=2, flags=1)

        receive(receiver, incoming(PUB[:12]))

        assert self.type_and_flags(receiver.db, PUB) == (2, 1)

    def test_device_contact_wins_over_a_stale_db_row(self, receiver):
        receiver.db.upsert_contact(PUB, name='Hill', type=1, flags=0, source='advert')
        put_on_radio(receiver, PUB, in_db=False, type=2, flags=1)

        receive(receiver, incoming(PUB[:12]))

        assert self.type_and_flags(receiver.db, PUB) == (2, 1)


# ================================================================
# DM retry fallback for 0-hop direct contacts (out_path_len == 0)
# ================================================================

def run_dm_retry(tmp_path, monkeypatch, *, out_path_len,
                 no_auto_flood=False, configured=(), ack_on_wait=None):
    """Run _dm_retry_task() with instant waits and return (calls, waits, contact, row)."""
    db = Database(tmp_path / 'test.db')
    db.upsert_contact(PUB, name='Peer', source='device')
    if no_auto_flood:
        db.set_contact_no_auto_flood(PUB, True)
    for i, (path_hex, hash_size, is_primary) in enumerate(configured):
        db.add_contact_path(PUB, path_hex, hash_size=hash_size,
                            label=f'p{i}', is_primary=is_primary)

    dm_id = db.insert_direct_message(PUB, 'out', TEXT, 1795000000, expected_ack=ACK)
    contact = {'public_key': PUB, 'adv_name': 'Peer', 'out_path': '',
               'out_path_len': out_path_len, 'out_path_hash_mode': 0}
    calls, waits = [], []

    async def send_msg(c, text, timestamp=None, attempt=0):
        calls.append(('send', attempt))
        return Event(EventType.MSG_SENT, {'type': 0, 'expected_ack': bytes.fromhex(f'{attempt:08x}'),
                                          'suggested_timeout': 10000})

    async def reset_path(c):
        calls.append(('reset_path',))
        c['out_path_len'], c['out_path'] = -1, ''
        return Event(EventType.OK, {})

    async def change_contact_path(c, path_hex, path_hash_mode=0):
        calls.append(('change_path', path_hex, path_hash_mode))
        return Event(EventType.OK, {})

    async def wait_for_event(event_type, attribute_filters=None, timeout=None):
        waits.append(timeout)
        if ack_on_wait is not None and len(waits) == ack_on_wait:
            return Event(EventType.ACK, {'code': (attribute_filters or {}).get('code', ACK), 'snr': 6.0})
        return None

    async def no_sleep(_s):
        return None

    manager = DeviceManager(config=SimpleNamespace(MC_DEVICE_NAME='auto'), db=db)
    manager.mc = SimpleNamespace(
        commands=SimpleNamespace(send_msg=send_msg, reset_path=reset_path,
                                 change_contact_path=change_contact_path),
        dispatcher=SimpleNamespace(wait_for_event=wait_for_event),
        contacts={PUB: contact})
    manager._connected = True
    monkeypatch.setattr(asyncio, 'sleep', no_sleep)

    asyncio.run(manager._dm_retry_task(dm_id, contact, TEXT, 1795000000, ACK, 10000))
    return calls, waits, contact, db.get_dm_by_id(dm_id)


class TestZeroHopRetryFallback:
    """A 0-hop neighbour (out_path_len == 0) is a known direct path, not flood."""

    def test_zero_hop_resets_to_flood_after_direct_retries(self, tmp_path, monkeypatch):
        calls, waits, contact, row = run_dm_retry(tmp_path, monkeypatch, out_path_len=0)
        assert waits == [30, 30, 30, 30, 60]
        assert calls == [('send', 1), ('send', 2), ('send', 3), ('reset_path',), ('send', 4)]
        assert contact['out_path_len'] == -1
        assert row['delivery_status'] == 'failed'

    def test_zero_hop_delivers_on_flood_fallback(self, tmp_path, monkeypatch):
        calls, waits, contact, row = run_dm_retry(tmp_path, monkeypatch, out_path_len=0, ack_on_wait=5)
        assert waits == [30, 30, 30, 30, 60]
        assert calls == [('send', 1), ('send', 2), ('send', 3), ('reset_path',), ('send', 4)]
        assert contact['out_path_len'] == -1
        assert (row['delivery_status'], row['delivery_attempt'], row['delivery_path']) == ('delivered', 5, '')

    def test_zero_hop_with_keep_path_stays_direct(self, tmp_path, monkeypatch):
        calls, waits, contact, _ = run_dm_retry(tmp_path, monkeypatch, out_path_len=0, no_auto_flood=True)
        assert waits == [30, 30, 30, 30]
        assert calls == [('send', 1), ('send', 2), ('send', 3)]
        assert contact['out_path_len'] == 0

    def test_zero_hop_with_configured_paths_rotates_then_floods(self, tmp_path, monkeypatch):
        calls, waits, _, _ = run_dm_retry(tmp_path, monkeypatch, out_path_len=0, configured=[('aa', 1, True)])
        assert waits == [30] * 7 + [60] * 3
        assert calls == [
            ('send', 1), ('send', 2), ('send', 3),
            ('change_path', 'aa', 0), ('send', 4), ('send', 5), ('send', 6),
            ('reset_path',), ('send', 7), ('send', 8), ('send', 9),
            ('change_path', 'aa', 0),
        ]

    def test_flood_contact_stays_in_s1_flood(self, tmp_path, monkeypatch):
        calls, waits, contact, _ = run_dm_retry(tmp_path, monkeypatch, out_path_len=-1)
        assert waits == [60, 60, 60, 60]
        assert calls == [('send', 1), ('send', 2), ('send', 3)]
        assert contact['out_path_len'] == -1
