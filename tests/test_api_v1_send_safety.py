"""Security review of J1/J3: a send reaches the radio and the channel it was
meant for or nobody, and a repeat never transmits what may be on air."""

import itertools
import threading

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.services import sends  # noqa: E402
from tests.fakes import REFUSED, SELF_PUBKEY, contact  # noqa: E402

PK, ROOM, OTHER = 'c1' * 32, 'e4' * 32, 'cd' * 32
KEY = 'aa' * 16
LIBRARY = Event(EventType.ERROR, {'error': 'write failed'})
BARE = Event(EventType.ERROR, {})
TIMED_OUT = {'success': False, 'error': 'x', 'timed_out': True}


class Env:
    """POSTs of the four kinds of send, and what went on air for them."""

    def __init__(self, app, device, db):
        self.app, self.device, self.db = app, device, db
        self.client = app.test_client()
        self.n = itertools.count(1)
        self.conv = next(c['id'] for c in
                         self.client.get('/api/v1/conversations').get_json()['conversations']
                         if c['kind'] == 'channel')
        own = db.insert_channel_message(1, 'Me', 'mine', 1000, is_own=True, pkt_payload='aa' * 20)
        db.update_message_raw_packet(own, '1500' + 'aa' * 20)
        self.own = f'cm:{own}'
        self.urls = {'channel': f'/api/v1/conversations/{self.conv}/messages',
                     'dm': f'/api/v1/conversations/d:{PK}/messages',
                     'room': f'/api/v1/conversations/d:{ROOM}/messages',
                     'resend': f'/api/v1/messages/{self.own}/resend'}
        self.command = {'channel': 'send_chan_msg', 'dm': 'send_msg', 'room': 'send_msg',
                        'resend': 'send'}

    def post(self, kind, client_id='x1', text='hi', headers=None, ip=None):
        r = self.client.post(self.urls[kind], json={'text': text, 'client_id': client_id},
                             headers=headers,
                             environ_overrides={'REMOTE_ADDR': ip} if ip else None)
        body = r.get_json()
        return r.status_code, (body.get('error') or {}).get('code'), body

    def on_air(self, kind):
        if kind in ('dm', 'room'):             # the first attempts, without the retries
            return len([c for c in self.device.commands.called('send_msg')
                        if c.kwargs.get('attempt') == 0])
        return len(self.device.commands.called(self.command[kind]))

    def swap_radio(self, *_):
        self.device.dm._self_info = {'name': 'B', 'public_key': OTHER}

    def back(self):
        self.device.dm._self_info = {'name': 'A', 'public_key': SELF_PUBKEY}


@pytest.fixture
def env(make_app, device, db):
    db.upsert_channel(1, '#test', KEY)
    db.upsert_contact(PK, 'Kosu', type=1)
    db.upsert_contact(ROOM, 'Room', type=3)
    db.set_device_info(SELF_PUBKEY, 'Me')
    device.mc.add(contact(PK, 'Kosu'))
    device.mc.add(contact(ROOM, 'Room', type=3))
    device.dm.repeaters.sessions[ROOM] = {'permissions': 0, 'acl_permissions': 2}
    device.dm._fw_ver_code = 13
    return Env(make_app(manager=device.dm, auth='off'), device, db)


KINDS = ('channel', 'dm', 'room', 'resend')


# ------------------------------------------------- 1. the right radio and channel

def during(env, kind, monkeypatch, action):
    """Run ``action`` once the request is under way, before the packet command."""
    dm, db = env.device.dm, env.db
    if kind == 'channel':
        replies = iter([TIMED_OUT])
        monkeypatch.setattr(dm, 'set_flood_scope_key', lambda key: next(replies, {'success': True}))
        monkeypatch.setattr(dm, 'force_reconnect', lambda: action() or True)
    elif kind == 'resend':
        real = db.get_channel_message_by_id
        monkeypatch.setattr(db, 'get_channel_message_by_id',
                            lambda i: (real(i), action())[0])
    else:
        real_resolve = dm._resolve_dm_recipient
        monkeypatch.setattr(dm.direct, '_resolve_dm_recipient',
                            lambda key: (real_resolve(key), action())[0])


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('named', [True, False])
def test_the_radio_is_swapped_under_way(env, kind, named, monkeypatch):
    if kind in ('dm', 'room'):
        real = env.device.dm.direct._resolve_dm_recipient
    with monkeypatch.context() as m:
        if kind in ('dm', 'room'):
            m.setattr(env.device.dm.direct, '_resolve_dm_recipient',
                      lambda key: (real(key), env.swap_radio())[0])
        else:
            during(env, kind, m, env.swap_radio)
        status, code, _ = env.post(kind, headers={'X-MC-Radio': SELF_PUBKEY} if named else None)
    assert (status, code) == (409, 'radio_changed') and env.on_air(kind) == 0
    env.back()
    assert env.post(kind)[0] in (200, 201) and env.on_air(kind) == 1        # the id stayed free


@pytest.mark.parametrize('kind', ['channel', 'resend'])
def test_the_database_is_swapped_under_way(env, kind, db, tmp_path, monkeypatch):
    first = db.db_path

    def swap():
        db.db_path = tmp_path / 'other.db'
        db._init_db()
        db.upsert_channel(1, '#test', KEY)      # same channel, same slot, another radio's file
    with monkeypatch.context() as m:
        during(env, kind, m, swap)
        status, code, _ = env.post(kind)
    assert (status, code) == (409, 'radio_changed') and env.on_air(kind) == 0
    db.db_path = first
    assert env.post(kind)[0] in (200, 201) and env.on_air(kind) == 1


def test_another_channel_moves_into_the_slot(env, db, monkeypatch):
    with monkeypatch.context() as m:
        during(env, 'channel', m, lambda: db.upsert_channel(1, '#other', 'bb' * 16))
        status, code, _ = env.post('channel')
    assert (status, code) == (409, 'radio_changed') and env.on_air('channel') == 0


def test_the_connection_goes_before_the_packet(env, monkeypatch):
    def gone():
        env.device.dm._connected = False
    with monkeypatch.context() as m:
        during(env, 'channel', m, gone)
        assert env.post('channel')[:2] == (503, 'not_connected')
    env.device.dm._connected = True
    assert env.post('channel')[0] == 201 and env.on_air('channel') == 1


def test_the_check_is_under_the_send_lock(env, monkeypatch):
    held = []
    real = env.db.get_channels
    monkeypatch.setattr(env.db, 'get_channels', lambda: (
        held.append(env.device.dm._send_lock.locked()), real())[1])
    env.post('channel')
    assert True in held


def test_2x_sends_as_before(env, monkeypatch):
    with monkeypatch.context() as m:
        during(env, 'channel', m, env.swap_radio)
        r = env.client.post('/api/messages', json={'text': 'hi', 'channel_idx': 1})
    assert r.status_code == 200 and env.on_air('channel') == 1
    env.swap_radio()
    assert env.device.dm.resend_channel_message(int(env.own[3:]))['success']
    assert env.device.dm.send_dm(PK, 'hi')['success']


def test_an_empty_header_names_no_radio(env):
    assert env.post('channel', headers={'X-MC-Radio': ''})[:2] == (409, 'radio_changed')
    assert env.post('channel', headers={'X-MC-Radio': '  '})[:2] == (409, 'radio_changed')
    assert env.on_air('channel') == 0


def test_device_management_is_not_about_a_radio(make_app, device):
    app = make_app(manager=device.dm, auth='on')
    app.auth.reset_password('owner password 1')
    r = app.test_client().post('/api/v1/auth/token', json={'password': 'owner password 1'},
                               headers={'X-MC-Radio': OTHER})
    assert r.status_code == 201


# ------------------------------------------------- 2. what may be on air

@pytest.mark.parametrize('kind', KINDS)
def test_a_refused_id_is_used_up(env, kind):
    env.device.commands.reply(env.command[kind], REFUSED)
    assert env.post(kind)[:2] == (502, 'radio_rejected')
    status, code, body = env.post(kind)
    assert (status, code) == (502, 'radio_rejected') and env.on_air(kind) == 1
    assert 'new client_id' in body['error']['message']
    assert env.post(kind, 'x2')[0] in (200, 201) and env.on_air(kind) == 2


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('reply', [LIBRARY, BARE], ids=['library', 'bare'])
def test_an_error_without_a_device_code_is_unknown(env, kind, reply):
    env.device.commands.reply(env.command[kind], reply)
    assert env.post(kind)[:2] == (504, 'radio_timeout')
    assert env.post(kind)[:2] == (504, 'radio_timeout') and env.on_air(kind) == 1


def test_2x_answers_for_a_library_error(env):
    cmds, dm = env.device.commands, env.device.dm
    cmds.reply('send_chan_msg', LIBRARY)
    assert dm.send_channel_message(1, 'a') == {
        'success': False, 'error_kind': 'device',
        'error': 'Device did not accept the message: write failed'}
    cmds.reply('send_msg', LIBRARY)
    assert dm.send_dm(PK, 'a') == {'success': False, 'error_kind': 'device',
                                   'error': 'Device error sending DM: write failed'}
    cmds.reply('send', LIBRARY)
    assert dm.resend_channel_message(int(env.own[3:])) == {
        'success': False, 'error': 'Device rejected resend: write failed'}


def test_a_refused_scope_frees_the_id(env, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(env.device.dm, 'set_flood_scope_key',
                  lambda key: {'success': False, 'error': 'no such region'})
        assert env.post('channel')[0] == 502
    assert env.post('channel')[0] == 201 and env.on_air('channel') == 1


# ------------------------------------------------- 3. a repeat finds its message

def test_own_messages_are_never_hidden(env, db, device):
    db.set_name_blocked(device.dm.device_name, True)
    status, _, body = env.post('channel')
    assert status == 201
    assert env.post('channel')[0] == 200 and env.on_air('channel') == 1
    listed = env.client.get(f'/api/v1/conversations/{env.conv}/messages').get_json()['messages']
    assert body['message']['id'] in [m['id'] for m in listed]
    conv = env.client.get(f'/api/v1/conversations/{env.conv}').get_json()['conversation']
    assert conv['last_message']['id'] == body['message']['id']
    db.insert_channel_message(1, device.dm.device_name, 'an impostor', 5000)
    listed = env.client.get(f'/api/v1/conversations/{env.conv}/messages').get_json()['messages']
    assert 'an impostor' not in [m['text'] for m in listed]


def test_the_lookup_comes_before_the_target(env, db):
    first = env.post('channel', 'c')[2]
    dm = env.post('dm', 'd')[2]
    db.delete_channel(1)
    with db._connect() as conn:
        conn.execute("UPDATE contacts SET type = 2 WHERE public_key = ?", (PK,))
    env.device.mc.contacts.clear()
    status, _, again = env.post('channel', 'c')
    assert status == 200 and again['message']['id'] == first['message']['id']
    status, _, again = env.post('dm', 'd')
    assert status == 200 and again['message']['id'] == dm['message']['id']
    assert env.post('channel', 'other')[0] == 404


def test_a_deleted_message_is_gone_not_sent_again(env, db):
    for kind in ('channel', 'dm', 'resend'):
        assert env.post(kind, kind)[0] in (200, 201)
    with db._connect() as conn:
        conn.execute('DELETE FROM channel_messages')
        conn.execute('DELETE FROM dm_retries')
        conn.execute('DELETE FROM direct_messages')
    for kind in ('channel', 'dm', 'resend'):
        status, code, body = env.post(kind, kind)
        assert (status, code) == (410, 'message_deleted'), kind
        assert 'it was sent' in body['error']['message'] and env.on_air(kind) == 1


def test_the_other_outcomes_do_not_need_the_target(env, db, device):
    begin = db.begin_send
    import hashlib
    digest = hashlib.sha256(b'hi').hexdigest()
    me = 'auth_off@127.0.0.1'
    for cid, state in (('u', 'unknown'), ('r', 'refused')):
        begin(me, cid, env.conv, digest, sends.BOOT_ID, int(sends.time.time()))
        db.finish_send(me, cid, state)
    begin(me, 'p', env.conv, digest, sends.BOOT_ID, int(sends.time.time()))
    db.delete_channel(1)
    device.dm._connected = False
    got = {cid: env.post('channel', cid)[:2] for cid in 'urp'}
    assert got == {'u': (504, 'radio_timeout'), 'r': (502, 'radio_rejected'),
                   'p': (409, 'send_in_progress')}


def test_a_resend_in_doubt_whose_message_is_gone(env, db):
    env.device.commands.reply('send', REFUSED)
    assert env.post('resend')[0] == 502
    with db._connect() as conn:
        conn.execute('DELETE FROM channel_messages')
    assert env.post('resend')[0] == 502 and env.on_air('resend') == 1


# ------------------------------------------------- 4. whose id

def test_ids_without_a_login_are_per_address(env):
    assert env.post('channel', ip='10.0.0.1')[0] == 201
    assert env.post('channel', text='other', ip='10.0.0.2')[0] == 201
    assert env.post('channel', ip='10.0.0.1')[0] == 200 and env.on_air('channel') == 2


def test_the_document_says_how_to_make_an_id():
    from app.api.v1 import openapi
    for name in ('SendRequest', 'ResendRequest'):
        field = openapi.build()['components']['schemas'][name]['properties']['client_id']
        assert field['pattern'] == '^[A-Za-z0-9._:-]{1,64}$' and 'UUID' in field['description']


# ------------------------------------------------- 5. the outcome is not lost

def broken(*a, **k):
    raise RuntimeError('disk full')


@pytest.mark.parametrize('kind', KINDS)
def test_a_sent_message_is_a_success_when_the_outcome_cannot_be_stored(env, db, kind, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(db, 'finish_send', broken)
        status, _, first = env.post(kind)
        assert status in (200, 201)
        status, _, again = env.post(kind)
        assert status == 200 and again['message']['id'] == first['message']['id']
    assert env.post(kind)[0] == 200 and env.on_air(kind) == 1
    sends._outcomes.clear()                     # stored by the repeat
    assert env.post(kind)[0] == 200 and env.on_air(kind) == 1


def test_a_failure_whose_outcome_cannot_be_stored(env, db, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(db, 'finish_send', broken)
        env.device.commands.reply('send_chan_msg', REFUSED)
        assert env.post('channel')[0] == 502
        assert env.post('channel')[0] == 502
        env.device.dm._connected = False
        assert env.post('channel', 'x2')[0] == 503
    env.device.dm._connected = True
    assert env.post('channel', 'x2')[0] == 201 and env.on_air('channel') == 2


def test_kept_outcomes_are_bounded(db, monkeypatch):
    monkeypatch.setattr(db, 'finish_send', broken)
    for i in range(sends.MAX_OUTCOMES + 20):
        sends.send_once(db, 'me', f'id{i}', 'c:x', 'hi', lambda: 'cm:1')
    assert len(sends._outcomes) <= sends.MAX_OUTCOMES and not sends._started


def test_a_send_that_hangs_becomes_unknown(db, monkeypatch):
    """By a process-local clock: the server's may jump in between."""
    now, gate, inside = [100.0], threading.Event(), threading.Event()
    monkeypatch.setattr(sends, '_monotonic', lambda: now[0])

    def hang():
        inside.set()
        gate.wait(10)
        return 'cm:1'
    t = threading.Thread(target=sends.send_once, args=(db, 'me', 'a', 'c:x', 'hi', hang))
    t.start()
    assert inside.wait(10)
    try:
        with db._connect() as conn:
            conn.execute('UPDATE send_requests SET created_at = 5')     # a clock jump
        with pytest.raises(sends.SendInProgress):
            sends.send_once(db, 'me', 'a', 'c:x', 'hi', broken)
        now[0] += 301
        with pytest.raises(sends.RadioTimeout):
            sends.send_once(db, 'me', 'a', 'c:x', 'hi', broken)
    finally:
        gate.set()
        t.join(10)
    assert sends.send_once(db, 'me', 'a', 'c:x', 'hi', broken) == ('cm:1', False)


def test_a_row_this_process_knows_nothing_about(db, monkeypatch):
    import hashlib
    digest = hashlib.sha256(b'hi').hexdigest()
    monkeypatch.setattr(sends.time, 'time', lambda: 1000.0)
    db.begin_send('me', 'new', 'c:x', digest, sends.BOOT_ID, 900)
    db.begin_send('me', 'old', 'c:x', digest, sends.BOOT_ID, 600)
    with pytest.raises(sends.SendInProgress):
        sends.send_once(db, 'me', 'new', 'c:x', 'hi', broken)
    with pytest.raises(sends.RadioTimeout):
        sends.send_once(db, 'me', 'old', 'c:x', 'hi', broken)


# ------------------------------------------------- 6. typed failures

@pytest.mark.parametrize('kind', KINDS)
def test_the_bridge_gives_up(env, kind):
    env.device.commands.reply(env.command[kind], TimeoutError())
    assert env.post(kind)[:2] == (504, 'radio_timeout')
    assert env.post(kind)[:2] == (504, 'radio_timeout') and env.on_air(kind) == 1


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('scope_fails', [True, False])
def test_no_radio_loop_means_nothing_was_sent(env, kind, scope_fails, monkeypatch):
    dm = env.device.dm
    with monkeypatch.context() as m:
        if not scope_fails:
            m.setattr(dm, 'set_flood_scope_key', lambda key: {'success': True})
        m.setattr(dm._gateway, 'stopping', True)
        assert env.post(kind)[:2] == (503, 'not_connected')
    assert env.post(kind)[0] in (200, 201) and env.on_air(kind) == 1


def test_2x_answers_for_the_same(env, monkeypatch):
    dm = env.device.dm
    env.device.commands.reply('send_msg', TimeoutError())
    assert dm.send_dm(PK, 'a') == {'success': False, 'error_kind': 'exception', 'error': ''}
    with monkeypatch.context() as m:
        m.setattr(dm._gateway, 'stopping', True)
        assert dm.send_dm(PK, 'a') == {'success': False, 'error_kind': 'exception',
                                       'error': 'DeviceManager event loop not running'}


# ------------------------------------------------- 10. pruning

def test_a_wild_clock_jump_drops_no_fresh_row(db):
    now, week = 1_700_000_000, 7 * 86400
    for i in range(5):
        db.begin_send('me', f'fresh{i}', 'c:x', 'h', 'b', now + i)
    for t in (now + 50 * 365 * 86400, now + 50 * 365 * 86400 + 1, 0, now + 10):
        db.begin_send('me', f'jump{t}', 'c:x', 'h', 'b', t)
    for i in range(5):
        assert db.begin_send('me', f'fresh{i}', 'c:x', 'h', 'b', now + 20)[0] is False
    assert week


def test_old_rows_go_beyond_the_newest_thousand(db, monkeypatch):
    from app.storage.radio_db import send_requests
    monkeypatch.setattr(send_requests, 'KEEP_ROWS', 3)
    monkeypatch.setattr(send_requests, 'MAX_ROWS', 6)
    now = 1_700_000_000
    for i in range(4):
        db.begin_send('me', f'old{i}', 'c:x', 'h', 'b', now + i)
    later = now + 8 * 86400
    for i in range(2):
        db.begin_send('me', f'new{i}', 'c:x', 'h', 'b', later)

    def ids():
        with db._connect() as conn:
            return [r[0] for r in conn.execute('SELECT client_id FROM send_requests ORDER BY rowid')]
    assert 'old0' not in ids() and ids()[-1] == 'new1' and len(ids()) <= 4
    for i in range(20):
        db.begin_send('me', f'many{i}', 'c:x', 'h', 'b', later)
    assert len(ids()) <= 7


# ------------------------------------------------- 11. the database is another one

@pytest.fixture
def swapper(env, db, tmp_path, monkeypatch):
    """swap(): another radio's file, with the same channel and a row in each table."""
    first = db.db_path

    class Swapper:
        done = False

        def swap(self):
            if self.done:
                return
            self.done = True
            db.db_path = tmp_path / 'other.db'
            db._init_db()
            db.upsert_channel(1, '#test', KEY)
            db.upsert_contact(PK, 'Kosu', type=1)
            self.rows = self.count()

        def count(self):
            with db._connect() as conn:
                return [conn.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in (
                    'channel_messages', 'direct_messages', 'send_requests', 'dm_retries', 'events')]

        def after(self, command):
            real = env.device.dm.execute

            def execute(coro, timeout=30):
                event = real(coro, timeout)
                if command in env.device.commands.names():
                    self.swap()
                return event
            monkeypatch.setattr(env.device.dm, 'execute', execute)

        def back(self):
            db.db_path = first
    return Swapper()


@pytest.mark.parametrize('kind', KINDS)
def test_the_database_is_swapped_after_the_packet(env, db, swapper, kind):
    swapper.after(env.command[kind])
    before = len(env.device.commands.called('send_msg'))
    assert env.post(kind)[:2] == (504, 'radio_timeout')
    env.device.settle()
    assert swapper.count() == swapper.rows          # nothing in the other file
    assert env.on_air(kind) == 1 and len(env.device.commands.called('send_msg')) <= before + 1
    swapper.back()
    status, code, _ = env.post(kind)
    # A resend stores nothing: its message is there when its radio is back
    assert (status, code) == ((200, None) if kind == 'resend' else (504, 'radio_timeout'))
    assert env.on_air(kind) == 1


@pytest.mark.parametrize('kind', ['channel', 'dm'])
def test_the_database_is_swapped_after_the_row(env, db, swapper, kind, monkeypatch):
    """The answer never is a row of the other file; back on the radio it is found."""
    real = db.finish_send
    monkeypatch.setattr(db, 'finish_send', lambda *a: (real(*a), swapper.swap())[0])
    assert env.post(kind)[:2] == (504, 'radio_timeout')
    env.device.settle()
    swapper.back()
    status, _, body = env.post(kind)
    assert status == 200 and body['message']['text'] == 'hi' and env.on_air(kind) == 1


def test_a_scope_without_an_answer_has_its_own_code(env, monkeypatch):
    """504 like a lost reply, but nothing can be on air and the id is free."""
    with monkeypatch.context() as m:
        m.setattr(env.device.dm, 'set_flood_scope_key', lambda key: TIMED_OUT)
        m.setattr(env.device.dm, 'force_reconnect', lambda: True)
        assert env.post('channel')[:2] == (504, 'scope_timeout')
        assert env.device.dm.send_channel_message(1, 'x')['error_kind'] == 'timeout'    # 2.x
    assert env.on_air('channel') == 0
    assert env.post('channel')[0] == 201 and env.on_air('channel') == 1
