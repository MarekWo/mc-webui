"""J2: GET /api/v1/notifications, the alerts missed since a cursor."""

import json

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.services.notify_backlog import NotificationBacklog  # noqa: E402

PASSWORD = 'owner password 1'
CHAT, REPEATER, ROOM, HIDDEN = 'c1' * 32, 'c2' * 32, 'e4' * 32, 'e5' * 32
PROFILE = {'id': 'p1', 'name': 'Alarm', 'match': 'any', 'rules': [{'type': 'text', 'value': 'alarm'}]}


@pytest.fixture
def env(make_app, db):
    app = make_app(auth='on')
    app.auth.reset_password(PASSWORD)
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.upsert_channel(2, '#quiet', 'bb' * 16)
    db.upsert_contact(CHAT, 'Kosu', type=1)
    db.upsert_contact(REPEATER, 'Rpt', type=2)
    db.upsert_contact(ROOM, 'Room', type=3)
    db.upsert_contact(HIDDEN, 'Hidden', type=3)
    db.save_room_settings(ROOM, viewers='read')
    db.set_setting_json('notification_profiles', [PROFILE])
    db.set_channel_notify(2, True, None)

    class Env:
        pass
    e = Env()
    e.app, e.db, e.start = app, db, db.event_cursor()
    e.tokens = {r: app.auth.pair_with_password(PASSWORD, r, role=r)['token']
                for r in ('owner', 'viewer')}

    def get(role='owner', since=None, **query):
        q = '&'.join(f'{k}={v}' for k, v in dict(since=since or e.start, **query).items())
        r = app.test_client().get(f'/api/v1/notifications?{q}',
                                  headers={'X-MC-Token': e.tokens[role]})
        assert r.status_code == 200, r.get_data(as_text=True)
        return r.get_json()
    e.get = get
    e.texts = lambda role='owner', **q: [n['preview'] for n in get(role, **q)['notifications']]
    return e


def channel(db, text, slot=1, sender='Kosu', ts=1000, **kw):
    return db.insert_channel_message(slot, sender, text, ts, **kw)


def dm(db, pk, text, ts=1000, **kw):
    return db.insert_direct_message(pk, 'in', text, ts, **kw)


def test_the_frame_of_each_missed_message(env):
    mid = channel(env.db, 'hello')
    dm(env.db, CHAT, 'psst')
    body = env.get()
    assert [n['preview'] for n in body['notifications']] == ['hello', 'psst']
    first = body['notifications'][0]
    assert (first['reason'], first['message'], first['title'], first['sender'], first['sound']) == (
        'channel', f'cm:{mid}', '#test', 'Kosu', True)
    assert first['conversation'].startswith('c:') and 'owner_only' not in first
    assert body['notifications'][1]['reason'] == 'dm'
    assert body['cursor'] == env.db.event_cursor() and not body['more']
    assert env.texts(since=body['cursor']) == []


def test_same_rules_as_live(env):
    channel(env.db, 'muted', slot=2)
    channel(env.db, 'mine', is_own=True)
    env.db.insert_direct_message(CHAT, 'out', 'my dm', 1000)
    channel(env.db, 'from a blocked name', sender='Spam')
    env.db.set_name_blocked('Spam', True)
    env.db.set_channel_notify(1, False, 'p1')
    channel(env.db, 'nothing')
    channel(env.db, 'ALARM now')
    body = env.get()
    assert [n['preview'] for n in body['notifications']] == ['ALARM now']
    assert body['notifications'][0]['profile'] == {'id': 'p1', 'name': 'Alarm'}
    assert body['notifications'][0]['reason'] == 'profile'


def test_what_was_read_meanwhile_is_left_out(env):
    channel(env.db, 'old', ts=1000)
    channel(env.db, 'new', ts=1002)
    dm(env.db, CHAT, 'old dm', ts=1000)
    dm(env.db, CHAT, 'new dm', ts=1002)
    env.db.mark_read('chan_1', 1001)
    env.db.mark_read(f'dm_pk_{CHAT}', 1001)
    assert env.texts() == ['new', 'new dm']


def test_viewers_get_what_they_may_read(env):
    channel(env.db, 'channel')
    dm(env.db, CHAT, 'chat')
    dm(env.db, CHAT, 'cli reply', txt_type=1)
    dm(env.db, REPEATER, 'repeater')
    dm(env.db, ROOM, 'shared post', txt_type=2, author_prefix=CHAT[:8])
    dm(env.db, HIDDEN, 'hidden post', txt_type=2, author_prefix=CHAT[:8])
    assert env.texts('viewer') == ['channel', 'chat', 'shared post']
    assert env.texts('owner') == ['channel', 'chat', 'cli reply', 'repeater', 'shared post',
                                  'hidden post']
    post = [n for n in env.get()['notifications'] if n['preview'] == 'shared post'][0]
    assert (post['reason'], post['title'], post['sender']) == ('room', 'Room', 'Kosu')


def test_room_posts_muted_or_backlog_are_quiet(env):
    # the room's clock runs 100 s behind ours
    env.db.update_room_login(ROOM, role='read_write', server_ts=900, at=1000)
    dm(env.db, ROOM, 'fresh', ts=5000, sender_timestamp=4890, txt_type=2)
    dm(env.db, ROOM, 'two hours old', ts=9000, sender_timestamp=1700, txt_type=2)
    assert env.texts() == ['fresh']
    env.db.save_room_settings(ROOM, muted=True)
    assert env.texts() == []


def test_paging_and_the_scan_limit(env, monkeypatch):
    for i in range(5):
        channel(env.db, f'm{i}')
    seen, since = [], env.start
    while True:
        body = env.get(since=since, limit=2)
        assert len(body['notifications']) <= 2
        seen += [n['preview'] for n in body['notifications']]
        since = body['cursor']
        if not body['more']:
            break
    assert seen == [f'm{i}' for i in range(5)]

    from app.services import notify_backlog
    monkeypatch.setattr(notify_backlog, 'SCAN_PAGE', 1)
    monkeypatch.setattr(notify_backlog, 'MAX_SCAN_PAGES', 2)
    body = env.get(limit=10)
    assert [n['preview'] for n in body['notifications']] == ['m0', 'm1'] and body['more']


def test_the_cost_does_not_grow_with_the_peers(env, monkeypatch):
    from app.services import notify_backlog
    from tests.test_api_v1_message_details import count_statements
    peers = [f'{i:04x}' * 16 for i in range(1, 2001)]

    for p in peers:         # everything is read: nothing matches, the scan goes on to its cap
        env.db.upsert_contact(p, p[:4], type=1)
        env.db.mark_read(f'dm_pk_{p}', 5000)
    start = env.db.event_cursor()

    def arrive(some):
        for i, p in enumerate(some):
            dm(env.db, p, f't{i}')

    def cost():
        got = {}
        seen = count_statements(env.db, monkeypatch, lambda: got.update(env.get(since=start)))
        assert got['notifications'] == []
        return len(seen)
    arrive(peers[:20])
    cost()                                  # caches filled
    few = cost()
    arrive(peers[20:])
    assert cost() <= few + (notify_backlog.MAX_SCAN_PAGES - 1) * 6


def test_a_marker_under_the_short_key_counts(env):
    dm(env.db, CHAT, 'old', ts=1000)
    dm(env.db, CHAT, 'new', ts=1002)
    env.db.mark_read(f'dm_pk_{CHAT[:12].upper()}', 1001)
    assert env.texts() == ['new']


def test_dms_of_a_blocked_contact_are_left_out(env):
    dm(env.db, CHAT, 'psst')
    env.db.set_contact_blocked(CHAT, True)
    assert env.texts() == [] and env.texts('viewer') == []


def test_a_device_with_notifications_off(env):
    channel(env.db, 'hello')
    env.app.test_client().patch('/api/v1/notifications/settings', json={'enabled': False},
                                headers={'X-MC-Token': env.tokens['owner']})
    body = env.get()
    assert body['notifications'] == [] and body['cursor'] == env.db.event_cursor()
    assert env.texts('viewer') == ['hello']


def test_no_usable_cursor(env):
    channel(env.db, 'hello')
    for since, reason in (('zz', 'no_cursor'), ('ffff.1', 'log_changed')):
        body = env.get(since=since)
        assert body['resync_required'] and body['resync_reason'] == reason
        assert body['notifications'] == [] and body['cursor'] == env.db.event_cursor()


def test_the_body_equals_the_live_frame(make_app, device, db):
    """Received over the fake radio: the missed body is the live one."""
    from meshcore import EventType
    from meshcore.events import Event
    db.upsert_channel(1, '#test', 'aa' * 16)
    app = make_app(manager=device.dm, auth='off')
    app.notifications.context_and_name()      # loaded off the radio loop
    live = []
    device.bus.subscribe(lambda t, p: live.append(p), ['notify'])
    start = db.event_cursor()
    device.receive(Event(EventType.CHANNEL_MSG_RECV, {
        'channel_idx': 1, 'text': 'Kosu: hello', 'sender_timestamp': 1764000000,
        'txt_type': 0, 'path_len': 1}))
    assert len(live) == 1
    missed = NotificationBacklog(lambda: db, app.notifications).page(start)['notifications']
    expected = {k: v for k, v in live[0].items() if k != 'owner_only'}
    # Live: the radio on the line; missed: the radio of the database (the
    # same once it has connected)
    assert expected['radio'] == device.dm.radio_key and missed[0]['radio'] is None
    missed[0]['radio'] = expected['radio']
    # The backlog adds the resume point of each alert (revision 3)
    assert missed[0].pop('cursor') == db.event_cursor()
    assert json.loads(json.dumps(missed)) == json.loads(json.dumps([dict(expected, sound=True)]))


def test_items_carry_the_radio_and_their_own_cursor(env):
    """Revision 3: notify.radio and notify.cursor."""
    env.db.set_device_info('AB' * 32, 'Me')
    channel(env.db, 'one')
    after_one = env.db.event_cursor()
    channel(env.db, 'two')
    items = env.get()['notifications']
    assert [n['radio'] for n in items] == ['ab' * 32] * 2
    assert [n['cursor'] for n in items] == [after_one, env.db.event_cursor()]
    assert env.texts(since=items[0]['cursor']) == ['two']
