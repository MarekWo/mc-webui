"""G2, J8: creating, deleting and sharing channels in /api/v1."""

import logging
import threading
import time
from hashlib import sha256

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.domain.ids import channel_id  # noqa: E402
from app.services import channels as channel_rules  # noqa: E402
from app.services.channels import ChannelsService  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402
from tests.fakes import LOST, OK, REFUSED, SELF_PUBKEY  # noqa: E402
from tests.v1_cases_channels import KEY, PUBLIC_KEY, Slots  # noqa: E402

V1 = '/api/v1'
CID = channel_id(KEY, '')


@pytest.fixture
def radio(device, db):
    db.upsert_channel(0, 'Public', PUBLIC_KEY)
    db.upsert_channel(1, '#test', KEY)
    db.set_device_info(SELF_PUBKEY, 'Me')
    return Slots(device, {0: ('Public', PUBLIC_KEY), 1: ('#test', KEY)})


@pytest.fixture
def api(make_app, device, radio):
    app = make_app(manager=device.dm)
    client = signed_in_client(app)
    client.mc_app = app
    return client


def create(api, name, status=201, **fields):
    r = api.post(f'{V1}/channels', json={'name': name, **fields})
    assert r.status_code == status, r.get_json()
    return r.get_json()['channel'] if status == 201 else r.get_json()['error']


def delete(api, cid, status=200, **kw):
    r = api.delete(f'{V1}/channels/{cid}', **kw)
    assert r.status_code == status, r.get_json()
    return r.get_json()


def names(db):
    return {c['idx']: c['name'] for c in db.get_channels()}


def events(db, since):
    return [(e['type'], e['id']) for e in db.read_events(since).events]


# -- create ---------------------------------------------------------------------------

def test_a_hashtag_channel_gets_its_own_key(api, db, device, radio):
    start = db.event_cursor()
    ch = create(api, '  #waw ')
    key = sha256(b'#waw').hexdigest()[:32]
    assert radio.table[2] == ('#waw', key) and ch['slot'] == 2
    assert ch['id'] == channel_id(key, '#waw')
    assert device.dm._channel_secrets[2] == key
    assert events(db, start) == [('channel.added', ch['id'])]
    assert api.get(f'{V1}/channels/{ch["id"]}').get_json()['channel'] == ch


def test_a_private_channel_gets_a_random_key(api, radio):
    create(api, 'family')
    name, key = radio.table[2]
    assert name == 'family' and key != sha256(b'family').hexdigest()[:32]
    assert create(api, 'Family', 409)['code'] == 'channel_exists'     # as 2.x: one per name


def test_a_name_may_be_shared_by_channels_with_other_keys(api, radio):
    create(api, 'moja rodzina', key='cc' * 16)
    create(api, 'moja rodzina', key='dd' * 16)
    assert radio.table[3] == ('moja rodzina', 'dd' * 16)


@pytest.mark.parametrize('body', [
    {}, {'name': ''}, {'name': '  '}, {'name': '#'}, {'name': 5}, {'name': 'a\nb'},
    {'name': '\ud800'}, {'name': 'ż' * 16, 'key': 'cc' * 16},       # 32 bytes
    {'name': 'two words'},                                           # needs a key
    {'name': 'x', 'key': 'cc' * 15}, {'name': 'x', 'key': 'cc' * 32},
    {'name': 'x', 'key': 'zz' * 16}, {'name': 'x', 'key': 7}, {'name': 'x', 'key': '00' * 16},
    {'name': '#x', 'key': 'cc' * 16},                                # the radio would not use it
    {'name': 'x', 'key': 'cc' * 16, 'region': 'nope'},
    {'name': 'x', 'key': 'cc' * 16, 'region': False},
])
def test_a_bad_request_reaches_no_radio(api, device, body):
    r = api.post(f'{V1}/channels', json=body)
    assert r.status_code == 400 and device.commands.calls == []
    assert 'cc' * 15 not in r.get_data(as_text=True)


def test_31_bytes_are_kept_whole(api, radio):
    name = 'ż' * 15 + 'x'
    assert create(api, name, key='cc' * 16)['name'] == name and radio.table[2][0] == name


def test_the_key_of_a_hashtag_channel_may_be_given(api, radio):
    create(api, '#waw', key=sha256(b'#waw').hexdigest()[:32])


def test_an_unreadable_slot_is_not_free(api, db, radio, device):
    radio.unreadable = {2}
    assert create(api, '#waw', 504)['code'] == 'radio_timeout'
    assert device.commands.called('set_channel') == [] and names(db) == {0: 'Public', 1: '#test'}


def test_one_lost_read_is_repeated(api, radio, device):
    device.commands.reply('get_channel', LOST)
    assert create(api, '#waw')['slot'] == 2


def test_a_late_reply_about_another_slot_is_no_answer(api, radio, device):
    late = Event(EventType.CHANNEL_INFO, {'channel_idx': 1, 'channel_name': '',
                                          'channel_secret': bytes(16)})
    device.commands.reply('get_channel', late, late)
    create(api, '#waw', 504)
    assert device.commands.called('set_channel') == []


def test_a_slot_the_radio_does_not_have_is_skipped(api, radio, device):
    device.commands.default('get_channel', REFUSED)
    assert create(api, '#waw', 409)['code'] == 'no_free_slot'


def test_a_channel_found_on_the_radio_is_learned(api, db, radio):
    """Added by another client, or by a create whose answer was lost."""
    radio.table[2] = ('#waw', sha256(b'#waw').hexdigest()[:32])
    e = create(api, '#waw', 409)
    assert e['code'] == 'channel_exists'
    assert api.get(f'{V1}/channels/{e["channel"]}').status_code == 200
    radio.table[3] = ('other', 'dd' * 16)
    assert create(api, '#krk')['slot'] == 4 and names(db)[3] == 'other'


def test_a_lost_answer_is_read_back(api, db, radio, device):
    def lost(call):
        radio._set(call)
        return LOST
    device.commands.reply('set_channel', lost)
    assert create(api, '#waw')['slot'] == 2


def test_a_foreign_ok_is_not_believed(api, db, radio, device):
    device.commands.reply('set_channel', OK)         # somebody else's reply
    create(api, '#waw', 502)
    assert 2 not in names(db)


def test_after_a_lost_answer_a_repeat_adds_no_second(api, db, radio, device):
    def lost(call):
        radio._set(call)
        radio.unreadable = {2}
        return LOST
    device.commands.reply('set_channel', lost)
    create(api, '#waw', 504)
    create(api, '#waw', 504)
    radio.unreadable = set()
    assert create(api, '#waw', 409)['code'] == 'channel_exists'
    assert [n for n, _ in radio.table.values()].count('#waw') == 1


def test_the_bridge_timeout_is_a_504(api, device, monkeypatch):
    def execute(coro, timeout=None):
        coro.close()
        raise TimeoutError()
    with monkeypatch.context() as m:
        m.setattr(device.dm, 'execute', execute)
        create(api, '#waw', 504)


@pytest.mark.parametrize('same', [True, False])
def test_concurrent_creates(api, db, radio, device, same):
    set_channel = radio._set

    def slow(call):
        time.sleep(0.05)
        return set_channel(call)
    device.commands.default('set_channel', slow)
    results = []

    def go(n):
        r = signed_in_client(api.mc_app).post(
            f'{V1}/channels', json={'name': 'family' if same else f'#c{n}'})
        results.append((r.status_code, (r.get_json().get('channel') or {}).get('slot')))
    threads = [threading.Thread(target=go, args=(n,)) for n in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    if same:
        assert sorted(s for s, _ in results) == [201, 409, 409, 409]
        assert sorted(names(db)) == [0, 1, 2]
    else:
        assert sorted(results) == [(201, 2), (201, 3), (201, 4), (201, 5)]


# -- delete ---------------------------------------------------------------------------

def test_delete_takes_the_history_and_names_the_channel(api, db, radio, device):
    db.insert_channel_message(1, 'Kosu', 'bye', 1)
    db.insert_channel_message(0, 'Kosu', 'stays', 1)
    start = db.event_cursor()
    assert delete(api, CID) == {'deleted': CID}
    assert radio.table[1][0] == '' and names(db) == {0: 'Public'}
    assert db.get_channel_messages(1) == [] and len(db.get_channel_messages(0)) == 1
    assert events(db, start) == [('channel.messages_cleared', CID), ('channel.removed', CID)]
    assert db.read_events(start).events[0]['conversation'] == f'c:{CID}'
    assert 1 not in device.dm._channel_secrets
    delete(api, CID, 404)


def test_a_deleted_channel_answers_404_not_found_and_comes_back_empty(api, db, radio):
    """What a client relies on after channel.messages_cleared + channel.removed
    (mc-app 1.0.0-beta.5 stalled its sync on this 404): the conversation and
    its messages answer the v1 not_found, the list leaves it out, and the same
    key added again is the same conversation with no history."""
    db.insert_channel_message(1, 'Kosu', 'bye', 1)
    delete(api, CID)
    for path in (f'{V1}/conversations/c:{CID}', f'{V1}/conversations/c:{CID}/messages'):
        r = api.get(path)
        assert r.status_code == 404 and r.get_json()['error']['code'] == 'not_found', path
    ids = [c['id'] for c in api.get(f'{V1}/conversations').get_json()['conversations']]
    assert f'c:{CID}' not in ids
    db.upsert_channel(1, '#test', KEY)
    r = api.get(f'{V1}/conversations/c:{CID}/messages')
    assert r.status_code == 200 and r.get_json()['messages'] == []


def test_the_2x_route_names_the_channel_too(api, db, radio):
    db.insert_channel_message(1, 'Kosu', 'bye', 1)
    start = db.event_cursor()
    r = api.delete('/api/channels/1')
    assert r.status_code == 200 and r.get_json() == {
        'success': True, 'message': 'Channel 1 removed and messages deleted'}
    assert events(db, start) == [('channel.messages_cleared', CID), ('channel.removed', CID)]


def test_the_history_of_a_channel_in_another_slot_stays(db):
    db.upsert_channel(3, '#a', 'a1' * 16)
    db.insert_channel_message(3, 'Kosu', 'of a', 1)
    db.delete_channel(3)
    db.upsert_channel(5, '#a', 'a1' * 16)            # moved
    db.upsert_channel(3, '#b', 'b1' * 16)
    db.insert_channel_message(3, 'Kosu', 'of b', 2)
    db.delete_channel_and_messages(3)
    assert [m['content'] for m in db.get_channel_messages(5)] == ['of a']
    db.delete_channel_and_messages(5)
    assert db.get_channel_messages(5) == []


@pytest.mark.parametrize('reply, status', [(REFUSED, 502), (LOST, 504), (OK, 502)])
def test_a_failed_delete_keeps_everything(api, db, device, reply, status):
    db.insert_channel_message(1, 'Kosu', 'keep', 1)
    start = db.event_cursor()
    device.commands.reply('set_channel', reply)
    delete(api, CID, status)
    assert names(db) == {0: 'Public', 1: '#test'} and len(db.get_channel_messages(1)) == 1
    assert events(db, start) == []


def test_public_is_protected(api, db, device):
    r = delete(api, channel_id(PUBLIC_KEY, ''), 409)
    assert r['error']['code'] == 'protected' and device.commands.calls == []
    public = next(c for c in api.get(f'{V1}/channels').get_json()['channels'] if c['is_public'])
    assert public['name'] == 'Public'


# -- another radio meanwhile --------------------------------------------------------------

@pytest.mark.parametrize('path', ['create', 'delete'])
def test_a_swap_between_guard_and_command_writes_nothing(api, db, device, radio, path):
    """The radio changes after the request came in: here while the slot is
    read (create) or while the delete waits for a send."""
    if path == 'create':
        def swap(call):
            device.dm._self_info = {'public_key': 'dd' * 32}
            return radio._get(call)
        device.commands.reply('get_channel', swap)
        e = create(api, '#waw', 409)
    else:
        done = {}
        with device.dm._send_lock:
            t = threading.Thread(target=lambda: done.update(
                r=signed_in_client(api.mc_app).delete(f'{V1}/channels/{CID}')))
            t.start()
            time.sleep(0.3)
            device.dm._self_info = {'public_key': 'dd' * 32}
        t.join(10)
        assert done['r'].status_code == 409
        e = done['r'].get_json()['error']
    assert e['code'] == 'radio_changed'
    assert device.commands.called('set_channel') == []
    assert names(db) == {0: 'Public', 1: '#test'}


def test_x_mc_radio(api, device):
    r = api.post(f'{V1}/channels', json={'name': '#waw'}, headers={'X-MC-Radio': 'cd' * 32})
    assert r.status_code == 409 and r.get_json()['error']['code'] == 'radio_changed'
    assert device.commands.calls == []


# -- the key ------------------------------------------------------------------------------

def test_share_is_not_cached_and_encodes(api, db, radio):
    cid = create(api, 'R&B (#1) ż', key='cc' * 16)['id']
    r = api.get(f'{V1}/channels/{cid}/share')
    assert r.headers['Cache-Control'] == 'no-store'
    assert r.get_json() == {
        'name': 'R&B (#1) ż', 'key': 'cc' * 16, 'region': None,
        'uri': 'meshcore://channel/add?name=R%26B%20(%231)%20%C5%BC&secret=' + 'cc' * 16}


def test_the_key_is_nowhere_else(api, db, radio, caplog):
    caplog.set_level(logging.DEBUG)
    key = 'c7' * 16
    start = db.event_cursor()
    cid = create(api, 'family', key=key)['id']
    create(api, 'again', 409, key=key)
    for path in ('channels', f'channels/{cid}', 'conversations', f'conversations/c:{cid}',
                 'sync?since=' + start):
        assert key not in api.get(f'{V1}/{path}').get_data(as_text=True)
    delete(api, cid)
    assert key not in str(db.read_events(start).events)
    assert key not in caplog.text
    assert api.get(f'{V1}/channels/{cid}/share').status_code == 404


def test_viewers_have_neither_key_nor_writes(make_app, device, db, radio):
    app = make_app(manager=device.dm, auth='on')
    app.auth.reset_password('owner password 1')
    app.auth.set_viewer_can_send(True)
    viewer = app.test_client()
    viewer.environ_base['HTTP_X_MC_TOKEN'] = app.auth.pair_with_password(
        'owner password 1', 'phone', role='viewer')['token']
    for r in (viewer.get(f'{V1}/channels/{CID}/share'),
              viewer.post(f'{V1}/channels', json={'name': '#waw'}),
              viewer.delete(f'{V1}/channels/{CID}'),
              viewer.patch(f'{V1}/channels/{CID}', json={'region': None})):
        assert r.status_code == 403 and KEY not in r.get_data(as_text=True)
    assert viewer.get(f'{V1}/channels/{CID}').status_code == 200
    assert device.commands.calls == []


# -- region of a channel ------------------------------------------------------------------

def test_patch_region(api, db):
    rid = db.create_region('pl', 'bb' * 16)
    start = db.event_cursor()
    for value, want in (('pl', 'pl'), ('', None), ('pl', 'pl'), (None, None)):
        r = api.patch(f'{V1}/channels/{CID}', json={'region': value, 'favorite': True})
        assert r.status_code == 200 and r.get_json()['conversation']['favorite']
        assert api.get(f'{V1}/channels/{CID}').get_json()['channel']['region'] == want
    assert ('channel.prefs_changed', CID) in events(db, start)
    db.set_channel_scope(1, rid)
    for bad in ('nope', 5, False, ['pl']):
        r = api.patch(f'{V1}/channels/{CID}', json={'region': bad, 'muted': True})
        assert r.status_code == 400
    assert db.get_channel_scope(1)['name'] == 'pl' and 1 not in db.get_muted_channels()


def test_absent_region_is_unchanged(api, db):
    db.set_channel_scope(1, db.create_region('pl', 'bb' * 16))
    assert api.patch(f'{V1}/channels/{CID}', json={'muted': True}).status_code == 200
    assert db.get_channel_scope(1)['name'] == 'pl'


# -- 2.x --------------------------------------------------------------------------------

def test_2x_create_skips_an_unreadable_slot(db, device, radio):
    service = ChannelsService(device.dm, lambda: db)
    radio.unreadable = {2}
    assert service.create('family') == (True, "Channel 'family' created at slot 3")
    radio.unreadable = set(range(8))
    ok, message = service.create('other')
    assert not ok and 'read' in message and 'other' not in names(db).values()


def test_the_2x_list_sees_v1_changes(api):
    assert len(api.get('/api/channels').get_json()['channels']) == 2
    create(api, '#waw')
    assert len(api.get('/api/channels').get_json()['channels']) == 3
    delete(api, CID)
    assert len(api.get('/api/channels').get_json()['channels']) == 2


# -- security review of 4ea738f ------------------------------------------------------------

BUSY = Event(EventType.ERROR, {'error_code': 4, 'code_string': 'ERR_CODE_BAD_STATE'})


@pytest.mark.parametrize('now', [('#other', 'bb' * 16), ('#test', 'cc' * 16)])
def test_delete_spares_another_channel_in_the_slot(api, db, device, radio, now):
    """Another app put it there; the row here is old."""
    db.insert_channel_message(1, 'Kosu', 'keep', 1)
    radio.table[1] = now
    e = delete(api, CID, 409)['error']
    assert e['code'] == 'channel_changed'
    assert device.commands.called('set_channel') == [] and radio.table[1] == now
    row = next(c for c in db.get_channels() if c['idx'] == 1)
    assert (row['name'], row['secret']) == now and device.dm._channel_secrets[1] == now[1]
    with db._connect() as conn:
        assert conn.execute('SELECT content FROM channel_messages').fetchone()[0] == 'keep'
    delete(api, CID, 404)


def test_delete_of_an_unreadable_slot_is_a_504(api, db, device, radio):
    radio.unreadable = {1}
    assert delete(api, CID, 504)['error']['code'] == 'radio_timeout'
    assert device.commands.called('set_channel') == [] and 1 in names(db)


def test_delete_of_an_emptied_slot_needs_no_write(api, db, device, radio):
    del radio.table[1]
    delete(api, CID)
    assert device.commands.called('set_channel') == [] and 1 not in names(db)


def test_renamed_elsewhere_is_the_same_channel(api, db, radio):
    radio.table[1] = ('renamed', KEY)
    delete(api, CID)
    assert radio.table[1][0] == ''


def test_channel_writes_wait_for_the_scan_of_the_connection(api, db, device, monkeypatch):
    monkeypatch.setattr(channel_rules, 'SCAN_WAIT', 0.05)
    device.dm.messaging.scanning = True
    for r in (api.post(f'{V1}/channels', json={'name': '#waw'}),
              api.delete(f'{V1}/channels/{CID}')):
        assert r.status_code == 503
        assert r.get_json()['error']['code'] == 'starting'
        assert 'starting' in r.get_json()['error']['message']
    assert device.commands.calls == []
    device.loop.run(device.dm._load_channel_secrets())
    create(api, '#waw')


def scan_with(device, slot, action):
    real, done = device.mc.commands, []

    class Commands:
        def __getattr__(self, name):
            return getattr(real, name)

        async def get_channel(self, idx):
            import asyncio
            out = await real.get_channel(idx)
            if idx == slot and not done:
                done.append(1)
                await asyncio.get_running_loop().run_in_executor(None, action)
            return out
    device.mc.commands = Commands()
    try:
        device.loop.run(device.dm._load_channel_secrets())
    finally:
        device.mc.commands = real
    assert done


@pytest.mark.parametrize('pause_at', [3, 6])
def test_the_scan_does_not_undo_a_new_channel(api, db, device, radio, pause_at):
    scan_with(device, pause_at, lambda: device.dm.set_channel(3, 'new', b'\xee' * 16))
    assert names(db)[3] == 'new' and device.dm._channel_secrets[3] == 'ee' * 16


@pytest.mark.parametrize('pause_at', [3])
def test_the_scan_does_not_bring_back_a_removed_channel(api, db, device, radio, pause_at):
    db.upsert_channel(3, '#old', 'dd' * 16)
    radio.table[3] = ('#old', 'dd' * 16)
    scan_with(device, pause_at, lambda: device.dm.remove_channel(3))
    assert 3 not in names(db) and 3 not in device.dm._channel_secrets


def test_a_write_under_way_when_the_scan_reads(api, db, device, radio):
    """The scan reads the slot after the write was announced and before its
    command lands."""
    db.upsert_channel(3, '#old', 'dd' * 16)
    radio.table[3] = ('#old', 'dd' * 16)
    in_command, go_on = threading.Event(), threading.Event()
    real = device.dm.execute

    def execute(coro, timeout=30):
        if threading.current_thread().name == 'writer':
            in_command.set()
            go_on.wait(5)
        return real(coro, timeout)
    device.dm.execute = execute
    t = threading.Thread(name='writer', target=lambda: device.dm.remove_channel(3))
    t.start()
    assert in_command.wait(5)

    def finish():
        go_on.set()
        t.join(5)
    scan_with(device, 3, finish)
    assert 3 not in names(db) and 3 not in device.dm._channel_secrets


def test_the_scan_does_not_undo_a_write_that_began_before_it(api, db, device, radio):
    """/api/v1 writes while the contacts are loaded: the scan starts in the
    middle of one and reads the slot before the command lands."""
    in_command, go_on, commands = threading.Event(), threading.Event(), []
    real = device.dm.execute

    def execute(coro, timeout=30):
        if threading.current_thread().name == 'writer':
            commands.append(1)
            if len(commands) == 2:          # the slot was read; now the write
                in_command.set()
                go_on.wait(5)
        return real(coro, timeout)
    device.dm.execute = execute
    t = threading.Thread(name='writer', target=lambda: ChannelsService(
        device.dm, lambda: db).add('#waw'))
    t.start()
    assert in_command.wait(5)

    def finish():
        go_on.set()
        t.join(5)
    scan_with(device, 2, finish)
    assert names(db)[2] == '#waw' and 2 in device.dm._channel_secrets


@pytest.mark.parametrize('replies', [(BUSY, BUSY), (REFUSED, BUSY), (REFUSED, LOST),
                                     (LOST, REFUSED), (BUSY, LOST)])
def test_only_not_found_twice_is_no_slot(api, device, radio, replies):
    device.commands.reply('get_channel', *replies)
    create(api, '#waw', 504)
    assert device.commands.called('set_channel') == []


def test_not_found_once_is_asked_again(api, device, radio):
    device.commands.reply('get_channel', REFUSED)
    assert create(api, '#waw')['slot'] == 2


def test_kept_messages_move_to_the_slot_of_their_channel(api, db, radio):
    db.upsert_channel(3, '#a', 'a1' * 16)
    db.insert_channel_message(3, 'Kosu', 'of a', 1)
    db.delete_channel(3)
    db.upsert_channel(5, '#a', 'a1' * 16)            # moved
    db.upsert_channel(3, '#b', 'b1' * 16)
    db.insert_channel_message(3, 'Kosu', 'of b', 2)
    db.delete_channel_and_messages(3)
    assert db.get_channel_messages(3) == []
    assert [m['content'] for m in db.get_channel_messages(5)] == ['of a']


def test_a_send_is_stored_under_the_send_lock(api, db, device, monkeypatch):
    held = []
    real = db.insert_channel_message
    monkeypatch.setattr(db, 'insert_channel_message', lambda *a, **k: (
        held.append(device.dm._send_lock.locked()), real(*a, **k))[1])
    r = api.post(f'{V1}/conversations/c:{CID}/messages', json={'text': 'hi'})
    assert r.status_code == 201 and held == [True]


def test_a_2x_removal_takes_the_send_lock(api, device, radio):
    held = []
    device.commands.reply('set_channel', lambda c: (
        held.append(device.dm._send_lock.locked()), radio._set(c))[1])
    assert api.delete('/api/channels/1').status_code == 200 and held == [True]


def test_2x_join_does_not_overwrite_a_channel_it_does_not_know(api, db, device, radio):
    radio.table[2] = ('secret club', 'cc' * 16)
    r = api.post('/api/channels/join', json={'name': '#waw'})
    assert r.status_code == 200 and r.get_json()['channel']['index'] == 3
    assert radio.table[2] == ('secret club', 'cc' * 16) and names(db)[2] == 'secret club'


def test_2x_join_skips_a_slot_it_cannot_read(api, db, device, radio):
    radio.unreadable = {2}
    r = api.post('/api/channels/join', json={'name': '#waw'})
    assert r.status_code == 200 and r.get_json()['channel']['index'] == 3


def test_2x_join_full(api, db, device, radio):
    device.dm._max_channels = 2
    r = api.post('/api/channels/join', json={'name': '#waw'})
    assert r.status_code == 400 and 'No free channel slots' in r.get_json()['error']


def test_one_channel_in_two_slots(api, db, radio):
    """DELETE takes the highest slot; the channel and its history stay."""
    db.upsert_channel(4, '#test', KEY)
    radio.table[4] = ('#test', KEY)
    db.insert_channel_message(1, 'Kosu', 'one', 1)
    db.insert_channel_message(4, 'Kosu', 'two', 2)
    start = db.event_cursor()
    delete(api, CID)
    assert radio.table[4][0] == '' and radio.table[1] == ('#test', KEY)
    assert sorted(m['content'] for m in db.get_channel_messages(1)) == ['one', 'two']
    assert events(db, start) == [('channel.changed', CID)]
    start = db.event_cursor()
    delete(api, CID)
    assert ('channel.removed', CID) in events(db, start)


def test_a_second_public_is_not_protected(api, db, radio):
    db.upsert_channel(4, 'Public', PUBLIC_KEY)
    radio.table[4] = ('Public', PUBLIC_KEY)
    pub = channel_id(PUBLIC_KEY, '')
    delete(api, pub)
    assert radio.table[4][0] == '' and radio.table[0] == ('Public', PUBLIC_KEY)
    assert delete(api, pub, 409)['error']['code'] == 'protected'


def test_a_replaced_duplicate_is_not_removed(db):
    db.upsert_channel(1, '#test', KEY)
    db.upsert_channel(4, '#test', KEY)
    start = db.event_cursor()
    db.upsert_channel(4, '#x', 'cc' * 16)
    assert ('channel.removed', CID) not in events(db, start)
    assert ('channel.changed', CID) in events(db, start)


def test_a_new_channel_inherits_nothing_of_its_slot(api, db):
    db.set_channel_muted(2, True)
    db.set_channel_scope(2, db.create_region('pl', 'bb' * 16))
    db.mark_read('chan_2', 4000000000)
    ch = create(api, '#waw')
    conv = api.get(f'{V1}/conversations/c:{ch["id"]}').get_json()['conversation']
    assert ch['slot'] == 2 and ch['region'] is None
    assert not conv['muted'] and conv['read_ts'] == 0
