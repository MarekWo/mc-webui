"""Revision 4: DMs from a sender known by its key prefix only.

An incoming DM names its sender by the first 6 bytes of the key. When the
server cannot resolve them (device_manager._resolve_dm_sender) or the contact
was deleted since, the DM is stored without a contact. /api/v1 shows those as
a prefix conversation ``d:<12 hex>`` (owners only), ``Message.sender_prefix``
says who sent them, and once the key is known they move to ``d:<public key>``
(``conversation.relinked`` with ``data.moved``).
"""

import json

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from tests.fakes import contact  # noqa: E402

V1 = '/api/v1'
KEY = 'b1' * 32
PREFIX = KEY[:12]
CONV = f'd:{PREFIX}'
FULL = f'd:{KEY}'


def dm_event(text, prefix=PREFIX, sender_timestamp=1764000000 - 10):
    """CONTACT_MSG_RECV as the library builds it: pubkey_prefix only."""
    return Event(EventType.CONTACT_MSG_RECV, {
        'type': 'PRIV', 'SNR': 5.0, 'pubkey_prefix': prefix, 'path_len': 1,
        'path_hash_mode': 0, 'txt_type': 0, 'sender_timestamp': sender_timestamp,
        'text': text})


def warm(app):
    """Load the notification dispatcher's context off the radio loop. A cold
    one is loaded by the first resolved DM's new_message on the loop, which
    the R6 guard of the suite refuses (a separate, older matter)."""
    app.notifications._context()
    return app


@pytest.fixture
def owner(make_app, device):
    return warm(make_app(manager=device.dm, auth='off')).test_client()


def get(client, path, status=200, **query):
    r = client.get(f'{V1}{path}', query_string=query)
    assert r.status_code == status, r.get_json()
    return r.get_json()


def all_events(client):
    body = get(client, '/sync')
    assert body['resync_required']
    return body


def sync_since(client, cursor):
    out = []
    while True:
        body = get(client, '/sync', since=cursor)
        out += body['events']
        cursor = body['cursor']
        if not body['more']:
            return out, cursor


def receive_orphan(device, db, text='who am i', **kw):
    device.receive(dm_event(text, **kw))
    row = db.get_dm_by_id(max(r['id'] for r in _dms(db)))
    assert row['contact_pubkey'] is None         # the 15f7f63 behaviour, unchanged
    return row['id']


def _dms(db):
    with db._provider.transaction() as conn:
        return [dict(r) for r in conn.execute('SELECT * FROM direct_messages ORDER BY id')]


# -- reading ----------------------------------------------------------------------

def test_orphan_dm_gets_a_prefix_conversation(owner, device, db):
    head = all_events(owner)['cursor']
    dm_id = receive_orphan(device, db)
    convs = {c['id']: c for c in get(owner, '/conversations')['conversations']}
    conv = convs[CONV]
    assert conv['kind'] == 'direct' and conv['contact'] is None
    assert conv['contact_prefix'] == PREFIX and conv['name'] == PREFIX
    assert conv['unread_count'] == 1 and conv['attention_count'] == 1
    assert conv['last_message']['id'] == f'dm:{dm_id}'
    assert get(owner, f'/conversations/{CONV}')['conversation'] == conv

    msg = get(owner, f'/messages/dm:{dm_id}')['message']
    assert msg['conversation'] == CONV and msg['sender_prefix'] == PREFIX
    assert not msg['own'] and msg['text'] == 'who am i'
    page = get(owner, f'/conversations/{CONV}/messages')
    assert [m['id'] for m in page['messages']] == [f'dm:{dm_id}']
    assert get(owner, '/messages', ids=f'dm:{dm_id}')['messages'] == [msg]

    added, _ = sync_since(owner, head)
    assert [(e['type'], e['id'], e['conversation']) for e in added
            if e['kind'] == 'direct_message'] == [('message.added', str(dm_id), CONV)]


def test_other_messages_have_no_sender_prefix(owner, device, db):
    db.upsert_contact(KEY, 'Kosu', type=1)
    dm = db.insert_direct_message(KEY, 'in', 'hi', 100,
                                  raw_json=json.dumps({'pubkey_prefix': PREFIX}))
    msg = get(owner, f'/messages/dm:{dm}')['message']
    assert msg['conversation'] == FULL and msg['sender_prefix'] is None
    conv = get(owner, f'/conversations/{FULL}')['conversation']
    assert conv['contact'] == KEY and conv['contact_prefix'] is None


def test_rows_that_name_no_prefix_stay_without_a_conversation(owner, db):
    good = db.insert_direct_message(None, 'in', 'ok', 100,
                                    raw_json=json.dumps({'pubkey_prefix': PREFIX.upper()}))
    junk = [
        db.insert_direct_message(None, 'in', 'a', 101, raw_json='{not json'),
        db.insert_direct_message(None, 'in', 'b', 102, raw_json=None),
        db.insert_direct_message(None, 'in', 'c', 103,
                                 raw_json=json.dumps({'pubkey_prefix': PREFIX[:8]})),
        db.insert_direct_message(None, 'in', 'd', 104,
                                 raw_json=json.dumps({'pubkey_prefix': 123456789012})),
        db.insert_direct_message(None, 'in', 'e', 105,
                                 raw_json=json.dumps({'pubkey_prefix': 'zz' * 6})),
        # a sent DM whose contact was deleted: no prefix conversation
        db.insert_direct_message(None, 'out', 'f', 106,
                                 raw_json=json.dumps({'orphaned_from': KEY})),
    ]
    convs = [c['id'] for c in get(owner, '/conversations')['conversations']]
    assert convs == [CONV]          # the upper-case prefix is read lower-cased
    msgs = get(owner, '/messages', ids=','.join(f'dm:{i}' for i in [good, *junk]))['messages']
    assert [(m['conversation'], m['sender_prefix']) for m in msgs] \
        == [(CONV, PREFIX)] + [(None, None)] * len(junk)


def test_unknown_and_malformed_prefix_conversations(owner, db):
    db.insert_direct_message(None, 'in', 'x', 100,
                             raw_json=json.dumps({'pubkey_prefix': PREFIX}))
    get(owner, f'/conversations/d:{"ab" * 6}', status=404)
    get(owner, f'/conversations/d:{"ab" * 5}', status=404)
    get(owner, f'/conversations/d:{PREFIX.upper()}', status=404)
    get(owner, f'/conversations/d:{"ab" * 6}/messages', status=404)


def test_paging_and_anchors_in_a_prefix_conversation(owner, db):
    made = [db.insert_direct_message(None, 'in', f'm{i}', 100 + i,
                                     raw_json=json.dumps({'pubkey_prefix': PREFIX}))
            for i in range(5)]
    other = db.insert_direct_message(None, 'in', 'x', 100,
                                     raw_json=json.dumps({'pubkey_prefix': 'ab' * 6}))
    page = get(owner, f'/conversations/{CONV}/messages', limit=2)
    assert [m['id'] for m in page['messages']] == [f'dm:{i}' for i in made[3:]]
    assert page['has_more']
    older = get(owner, f'/conversations/{CONV}/messages', before=f'dm:{made[3]}', limit=2)
    assert [m['id'] for m in older['messages']] == [f'dm:{i}' for i in made[1:3]]
    get(owner, f'/conversations/{CONV}/messages', status=400, before=f'dm:{other}')


def test_search_finds_prefix_conversations_for_owners(owner, db):
    db.insert_direct_message(None, 'in', 'needle here', 100,
                             raw_json=json.dumps({'pubkey_prefix': PREFIX}))
    db.insert_direct_message(None, 'in', 'needle there', 101,
                             raw_json=json.dumps({'pubkey_prefix': 'ab' * 6}))
    found = get(owner, '/search', q='needle')['results']
    assert sorted(r['message']['conversation'] for r in found) == sorted([CONV, 'd:' + 'ab' * 6])
    found = get(owner, '/search', q='needle', conversation=CONV)['results']
    assert [r['message']['text'] for r in found] == ['needle here']


# -- viewers ----------------------------------------------------------------------

@pytest.fixture
def viewer(make_app, device):
    app = make_app(manager=device.dm, auth='on')
    app.auth.reset_password('owner password 1')
    client = app.test_client()
    client.environ_base['HTTP_X_MC_TOKEN'] = app.auth.pair_with_password(
        'owner password 1', 'phone', role='viewer')['token']
    return client


def test_viewers_never_see_prefix_conversations(viewer, device, db):
    dm_id = receive_orphan(device, db)
    db.insert_direct_message(None, 'in', 'needle', 100,
                             raw_json=json.dumps({'pubkey_prefix': PREFIX}))
    assert CONV not in [c['id'] for c in get(viewer, '/conversations')['conversations']]
    get(viewer, f'/conversations/{CONV}', status=404)
    get(viewer, f'/conversations/{CONV}/messages', status=404)
    get(viewer, f'/messages/dm:{dm_id}', status=404)
    assert get(viewer, '/search', q='needle')['results'] == []
    get(viewer, '/search', status=404, q='needle', conversation=CONV)
    # viewer_can_send off: the guard answers 403 before the route
    r = viewer.post(f'{V1}/conversations/{CONV}/messages', json={'text': 'hi'})
    assert r.status_code == 403, r.get_json()


def test_sending_viewers_get_404_not_403(make_app, device, db):
    """With viewer_can_send on, a prefix conversation is still nobody's
    business but the owner's: 404, as if it did not exist."""
    app = make_app(manager=device.dm, auth='on')
    app.auth.reset_password('owner password 1')
    owner = app.test_client()
    owner.environ_base['HTTP_X_MC_TOKEN'] = app.auth.pair_with_password(
        'owner password 1', 'tablet', role='owner')['token']
    r = owner.put(f'{V1}/auth/settings', json={'viewer_can_send': True})
    assert r.status_code == 200, r.get_json()
    client = app.test_client()
    client.environ_base['HTTP_X_MC_TOKEN'] = app.auth.pair_with_password(
        'owner password 1', 'phone', role='viewer')['token']
    receive_orphan(device, db)
    device.mc.add(contact(KEY))
    for path, body in (('messages', {'text': 'hi'}), ('read', {'ts': 1})):
        r = client.post(f'{V1}/conversations/{CONV}/{path}', json=body)
        assert r.status_code == 404, (path, r.get_json())
    assert device.mc.commands.called('send_msg') == []


# -- the key becomes known -------------------------------------------------------------

def test_read_marker_and_relink(owner, device, db):
    first = receive_orphan(device, db, 'one')
    head = all_events(owner)['cursor']
    r = owner.post(f'{V1}/conversations/{CONV}/read', json={'message_id': f'dm:{first}'})
    assert r.status_code == 200, r.get_json()
    conv = r.get_json()['conversation']
    assert conv['id'] == CONV and conv['unread_count'] == 0 and conv['read_ts'] > 0
    moved, head = sync_since(owner, head)
    assert [(e['type'], e['conversation']) for e in moved] == [('read_marker.moved', CONV)]

    # The sender's next DM, now resolvable: both DMs join the contact
    device.mc.add(contact(KEY))
    device.receive(dm_event('two', sender_timestamp=1764000000 - 5))
    get(owner, f'/conversations/{CONV}', status=404)
    conv = get(owner, f'/conversations/{FULL}')['conversation']
    assert conv['contact'] == KEY and conv['contact_prefix'] is None
    assert conv['read_ts'] == r.get_json()['conversation']['read_ts']   # carried over
    msgs = get(owner, f'/conversations/{FULL}/messages')['messages']
    assert [m['text'] for m in msgs] == ['one', 'two']
    assert msgs[0]['id'] == f'dm:{first}' and msgs[0]['sender_prefix'] is None
    assert all(m['conversation'] == FULL for m in msgs)

    later, _ = sync_since(owner, head)
    relinked = [e for e in later if e['type'] == 'conversation.relinked']
    assert len(relinked) == 1
    assert relinked[0]['data'] == {'count': 1, 'moved': [{'from': CONV, 'to': FULL}]}


def test_contact_sync_relinks_and_reports_the_move(owner, device, db):
    receive_orphan(device, db)
    head = all_events(owner)['cursor']
    device.mc.add(contact(KEY))
    device.dm._sync_contacts_to_db({KEY: contact(KEY)})
    later, _ = sync_since(owner, head)
    relinked = [e for e in later if e['type'] == 'conversation.relinked']
    assert relinked and relinked[-1]['data']['moved'] == [{'from': CONV, 'to': FULL}]
    get(owner, f'/conversations/{CONV}', status=404)


def test_readded_contact_takes_its_incoming_dms_back(owner, db):
    db.upsert_contact(KEY, 'Kosu', type=1)
    db.insert_direct_message(KEY, 'in', 'hi', 100, raw_json=json.dumps({'pubkey_prefix': PREFIX}))
    out = db.insert_direct_message(KEY, 'out', 'yo', 101)
    db.hard_delete_contact(KEY)
    # Marek's call (2026-12-06): a deleted contact's incoming DMs show as a
    # prefix conversation; the sent ones have none
    assert [c['id'] for c in get(owner, '/conversations')['conversations']] == [CONV]
    assert get(owner, f'/messages/dm:{out}')['message']['conversation'] is None
    head = all_events(owner)['cursor']
    db.upsert_contact(KEY, 'Kosu', type=1)
    db.relink_orphaned_dms(KEY, name='Kosu')
    later, _ = sync_since(owner, head)
    relinked = [e for e in later if e['type'] == 'conversation.relinked']
    assert relinked[-1]['conversation'] == FULL
    assert relinked[-1]['data'] == {'count': 2, 'moved': [{'from': CONV, 'to': FULL}]}
    assert [c['id'] for c in get(owner, '/conversations')['conversations']] == [FULL]


# -- replying ----------------------------------------------------------------------------

def test_reply_needs_a_contact_of_the_radio(owner, device, db):
    receive_orphan(device, db)
    before = len(_dms(db))
    r = owner.post(f'{V1}/conversations/{CONV}/messages', json={'text': 'who are you?'})
    assert r.status_code == 404, r.get_json()
    assert r.get_json()['error']['code'] == 'recipient_unknown'
    assert len(_dms(db)) == before
    assert device.mc.commands.called('send_msg') == []


def test_reply_goes_to_the_radio_contact_and_joins_its_conversation(owner, device, db):
    first = receive_orphan(device, db)
    # The radio learned the contact meanwhile; the server has no row for it
    device.mc.add(contact(KEY, name='Kosu'))
    assert db.get_contact(KEY) is None
    r = owner.post(f'{V1}/conversations/{CONV}/messages', json={'text': 'hello'})
    assert r.status_code == 201, r.get_json()
    msg = r.get_json()['message']
    assert msg['own'] and msg['conversation'] == FULL and msg['sender_prefix'] is None
    assert db.get_contact(KEY)['name'] == 'Kosu'
    msgs = get(owner, f'/conversations/{FULL}/messages')['messages']
    assert [m['id'] for m in msgs] == [f'dm:{first}', msg['id']]
    get(owner, f'/conversations/{CONV}', status=404)
    for task in list(device.dm.direct._retry_tasks.values()):
        task.cancel()


def test_server_advertises_the_feature(owner):
    body = get(owner, '/server')
    assert body['api_revision'] >= 4 and 'dm.sender_prefix' in body['features']


# -- review fixes ----------------------------------------------------------------------

def test_hard_delete_reports_the_move_and_keeps_the_read_marker(owner, db):
    db.upsert_contact(KEY, 'Kosu', type=1)
    old = db.insert_direct_message(KEY, 'in', 'old', 100,
                                   raw_json=json.dumps({'pubkey_prefix': PREFIX}))
    r = owner.post(f'{V1}/conversations/{FULL}/read', json={'message_id': f'dm:{old}'})
    assert r.status_code == 200, r.get_json()
    head = all_events(owner)['cursor']
    db.hard_delete_contact(KEY)
    later, _ = sync_since(owner, head)
    assert [(e['type'], e['conversation'], e['data']) for e in later] == [
        ('contact.deleted', None, None),
        ('conversation.relinked', CONV, {'count': 1, 'moved': [{'from': FULL, 'to': CONV}]})]
    conv = get(owner, f'/conversations/{CONV}')['conversation']
    assert conv['read_ts'] == 100 and conv['unread_count'] == 0


def test_hard_delete_without_incoming_dms_reports_no_move(owner, db):
    db.upsert_contact(KEY, 'Kosu', type=1)
    db.insert_direct_message(KEY, 'out', 'yo', 100)
    head = all_events(owner)['cursor']
    db.hard_delete_contact(KEY)
    later, _ = sync_since(owner, head)
    assert [e['type'] for e in later] == ['contact.deleted']


def test_read_marker_names_the_prefix_conversation_while_it_has_dms(owner, db):
    dm = db.insert_direct_message(None, 'in', 'x', 100,
                                  raw_json=json.dumps({'pubkey_prefix': PREFIX}))
    db.upsert_contact(KEY, 'Kosu', type=1, source='advert')     # an advert, no relink
    head = all_events(owner)['cursor']
    r = owner.post(f'{V1}/conversations/{CONV}/read', json={'message_id': f'dm:{dm}'})
    assert r.status_code == 200, r.get_json()
    later, _ = sync_since(owner, head)
    assert [(e['type'], e['conversation']) for e in later] == [('read_marker.moved', CONV)]


def test_reply_on_an_offline_radio_is_503_and_moves_nothing(owner, device, db):
    receive_orphan(device, db)
    device.mc.add(contact(KEY))
    from unittest import mock
    with mock.patch.object(type(device.dm), 'is_connected',
                           new_callable=mock.PropertyMock, return_value=False):
        r = owner.post(f'{V1}/conversations/{CONV}/messages', json={'text': 'hi'})
    assert r.status_code == 503, r.get_json()
    assert db.get_contact(KEY) is None
    get(owner, f'/conversations/{CONV}')


def test_client_id_repeat_follows_the_move(owner, device, db):
    receive_orphan(device, db)
    device.mc.add(contact(KEY, name='Kosu'))
    body = {'text': 'hello', 'client_id': 'abc-1'}
    first = owner.post(f'{V1}/conversations/{CONV}/messages', json=body)
    assert first.status_code == 201, first.get_json()
    sent = first.get_json()['message']['id']
    for conv in (FULL, CONV):        # repeated on the new id, or on the old one
        again = owner.post(f'{V1}/conversations/{conv}/messages', json=body)
        assert again.status_code == 200, (conv, again.get_json())
        assert again.get_json()['message']['id'] == sent
    # one send; the background retries of it carry attempt 1, 2, ...
    assert [c for c in device.mc.commands.called('send_msg')
            if c.kwargs.get('attempt') == 0] == device.mc.commands.called('send_msg')[:1]
    for task in list(device.dm.direct._retry_tasks.values()):
        task.cancel()


def test_same_conversation():
    from app.services.sends import same_conversation
    assert same_conversation(CONV, FULL) and same_conversation(FULL, CONV)
    assert same_conversation(CONV, CONV)
    assert not same_conversation(CONV, 'd:' + 'ab' * 32)
    assert not same_conversation('d:' + KEY[:8], FULL)
    assert not same_conversation('c:k' + '0' * 16, FULL)
