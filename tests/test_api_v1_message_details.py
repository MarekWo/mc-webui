"""G1 and J7: details of a message's packet on /api/v1, the same as 2.x answers."""

import hashlib
import json
import time

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.domain.ids import channel_id  # noqa: E402
from app.domain.packets import (_build_grp_txt_raw_packet, compute_packet_hash,  # noqa: E402
                                compute_pkt_payload)
from app.domain.regions import (PAYLOAD_TYPE_GRP_TXT, calc_transport_code,  # noqa: E402
                                derive_scope_key_hex)
from app.services import message_meta  # noqa: E402
from tests.fakes import LOST, REFUSED, SELF_PUBKEY  # noqa: E402
from tests.test_auth_web import token_client  # noqa: E402

KEY = 'aa' * 16
PK = 'c1' * 32
CID = channel_id(KEY, '#test')
CONV = f'c:{CID}'


def received(db, text, ts, stored=False, slot=1, key=KEY, **kw):
    """A received message as the handler stores it; before R12 without payload."""
    payload = compute_pkt_payload(key, ts, 0, f'Kosu: {text}')
    kw.setdefault('raw_json', json.dumps({'text': f'Kosu: {text}'}))
    mid = db.insert_channel_message(slot, 'Kosu', text.strip(), ts, sender_timestamp=ts,
                                    pkt_payload=payload if stored else None, **kw)
    return mid, payload


def codes_for(region, payload):
    key = bytes.fromhex(derive_scope_key_hex(region))
    return (calc_transport_code(key, PAYLOAD_TYPE_GRP_TXT, bytes.fromhex(payload))
            + b'\x00\x00').hex()


@pytest.fixture
def seeded(db):
    """Every kind of row: new and old, with and without echoes, regions, own."""
    db.upsert_channel(1, '#test', KEY)
    db.upsert_contact(PK, 'Kosu', type=1)
    db.set_device_info(SELF_PUBKEY, 'Me')
    db.create_region('pl-ma', derive_scope_key_hex('pl-ma'))
    db.create_region('pl', derive_scope_key_hex('pl'))
    ids = {}
    ids['new'], p = received(db, 'new', 1000, stored=True, path_len=0x42, snr=6.25)
    db.insert_echo(p, path='', snr=6.25, hash_size=2, transport_codes=codes_for('pl', p))
    db.insert_echo(p, path='aabbccdd', snr=-3.0, hash_size=2)
    ids['old'], p = received(db, 'old ', 1001, path_len=0x03)      # trailing space: raw JSON only
    db.insert_echo(p, path='010203', snr=1.5, hash_size=1, transport_codes=codes_for('pl-ma', p))
    ids['old_text'], p = received(db, 'plain', 1002, raw_json=None, path_len=0xFF)
    db.insert_echo(p, path='01', snr=1.0)
    ids['silent'], _ = received(db, 'nobody repeats', 1003)
    ids['no_ts'] = db.insert_channel_message(1, 'Kosu', 'legacy', 1004)
    ids['foreign_region'], p = received(db, 'scoped elsewhere', 1005)
    db.insert_echo(p, path='02', transport_codes=codes_for('de', p))
    own = compute_pkt_payload(KEY, 1006, 0, 'Me: mine')
    ids['own'] = db.insert_channel_message(1, 'Me', 'mine', 1006, is_own=True, pkt_payload=own)
    db.update_message_raw_packet(ids['own'], _build_grp_txt_raw_packet(
        own, scope_key_hex=derive_scope_key_hex('pl')))
    ids['own_bare'] = db.insert_channel_message(1, 'Me', 'unheard', 1007, is_own=True)
    return ids


@pytest.fixture
def client(make_app, device, seeded):
    device.dm._fw_ver_code = 13
    return make_app(manager=device.dm, auth='off').test_client()


def page(client, conv=CONV, **q):
    q.setdefault('limit', 200)
    r = client.get(f'/api/v1/conversations/{conv}/messages', query_string=q)
    assert r.status_code == 200, r.get_json()
    return r.get_json()['messages']


def meta(client, ids):
    return client.get('/api/messages/meta?ids=' + ','.join(map(str, ids))).get_json()['metas']


# ---------------------------------------------------------------- the same as 2.x

def test_v1_equals_2x(client, seeded):
    v1 = {m['id']: m for m in page(client)}
    metas = meta(client, seeded.values())
    listed = {m['id']: m for m in client.get('/api/messages?channel_idx=1').get_json()['messages']}
    assert len(v1) == len(seeded)
    for name, mid in seeded.items():
        m, two = v1[f'cm:{mid}'], metas[str(mid)]
        assert m['echoes'] == two.get('echo_count', 0), name
        assert m['packet_hash'] == two.get('packet_hash'), name
        assert m['region'] == two.get('region') == listed[mid].get('region'), name
        assert m['hops'] == two['hop_count'], name
        if m['path_len'] is None:
            assert m['hash_size'] is None and two['path_hash_size'] == 1, name
        else:
            assert m['hash_size'] == two['path_hash_size'], name
        echoes = client.get(f'/api/v1/messages/cm:{mid}/echoes').get_json()['echoes']
        assert [e['path'] for e in echoes] == two.get('echo_paths', []), name
        assert [e['snr'] for e in echoes] == two.get('echo_snrs', []), name
        assert [e['hash_size'] for e in echoes] == two.get('echo_hash_sizes', []), name


def test_the_values(client, seeded):
    v1 = {m['id']: m for m in page(client)}

    def of(name, *fields):
        return tuple(v1[f'cm:{seeded[name]}'][f] for f in fields)
    assert of('new', 'hops', 'hash_size', 'region', 'echoes', 'can_resend') == (2, 2, 'pl', 2, False)
    assert of('old', 'hops', 'hash_size', 'region', 'echoes') == (3, 1, 'pl-ma', 1)
    assert of('old_text', 'hops', 'hash_size', 'region', 'echoes') == (0, 1, None, 1)
    assert of('silent', 'hops', 'hash_size', 'echoes') == (None, None, 0)
    assert of('silent', 'packet_hash')[0]                   # known without an echo
    assert of('no_ts', 'packet_hash', 'echoes') == (None, 0)
    assert of('foreign_region', 'region', 'echoes') == (None, 1)
    assert of('own', 'region', 'can_resend') == ('pl', True)     # before any echo
    assert of('own', 'packet_hash') == (
        compute_packet_hash(compute_pkt_payload(KEY, 1006, 0, 'Me: mine')),)
    assert of('own_bare', 'packet_hash', 'can_resend') == (None, False)
    expected = compute_packet_hash(compute_pkt_payload(KEY, 1001, 0, 'Kosu: old '))
    assert of('old', 'packet_hash') == (expected,)


def test_every_way_to_a_message_agrees(client, seeded):
    v1 = page(client)
    ids = ','.join(m['id'] for m in v1)
    assert client.get(f'/api/v1/messages?ids={ids}').get_json()['messages'] == v1
    for m in v1:
        assert client.get(f"/api/v1/messages/{m['id']}").get_json()['message'] == m
    conv = client.get('/api/v1/conversations').get_json()['conversations'][0]
    assert conv['last_message'] == v1[-1]


def test_nothing_is_written(client, db, seeded):
    head = db.event_cursor()
    page(client)
    client.get(f"/api/v1/messages/cm:{seeded['old']}/echoes")
    assert db.event_cursor() == head
    assert db.get_channel_message_by_id(seeded['old'])['pkt_payload'] is None


def test_a_message_of_a_channel_that_left_its_slot(make_app, device, db):
    """2.x rebuilds it with the key of the channel now in that slot."""
    db.upsert_channel(1, '#test', KEY)
    mid, payload = received(db, 'hi', 1000)
    db.insert_echo(payload, path='01')
    db.upsert_channel(1, '#new', 'bb' * 16)
    db.upsert_channel(2, '#test', KEY)
    client = make_app(manager=device.dm, auth='off').test_client()
    m = client.get(f'/api/v1/messages/cm:{mid}').get_json()['message']
    assert m['packet_hash'] == compute_packet_hash(payload) and m['echoes'] == 1


def test_one_bad_row_does_not_fail_the_page(client, db, seeded):
    bad = [db.insert_channel_message(1, 'Kosu', 'a', 2000, sender_timestamp=-5),
           db.insert_channel_message(1, 'Kosu', 'b', 2001, sender_timestamp=2 ** 40),
           db.insert_channel_message(1, 'Kosu', 'c', 2002, sender_timestamp=1, raw_json='[1]'),
           db.insert_channel_message(1, 'Kosu', 'd', 2003, sender_timestamp=1,
                                     raw_json='{"text": 5}'),
           db.insert_channel_message(1, 'Kosu', 'e', 2004, pkt_payload='zz', path_len=0xC1)]
    db.insert_echo('zz', path='01', transport_codes='11220000')
    v1 = {m['id']: m for m in page(client)}
    for mid in bad:
        m = v1[f'cm:{mid}']
        assert m['packet_hash'] is None and m['region'] is None
    assert v1[f'cm:{bad[-1]}']['echoes'] == 1
    assert v1[f'cm:{bad[-1]}']['hash_size'] is None        # reserved size
    assert client.get(f'/api/v1/messages/cm:{bad[-1]}/echoes').status_code == 200


def test_an_own_message_before_its_first_echo(client, db, seeded):
    payload = compute_pkt_payload(KEY, 7000, 0, 'Me: just sent')
    mid = db.insert_channel_message(1, 'Me', 'just sent', 7000, is_own=True)
    raw = _build_grp_txt_raw_packet(payload, scope_key_hex=derive_scope_key_hex('pl-ma'))
    db.update_message_raw_packet(mid, raw)
    m = client.get(f'/api/v1/messages/cm:{mid}').get_json()['message']
    assert (m['packet_hash'], m['region']) == (compute_packet_hash(payload), 'pl-ma')
    assert 'packet_hash' not in meta(client, [mid])[str(mid)]        # 2.x as before


def test_damaged_rows_give_nulls(client, db, seeded):
    def set_(table, column, value, where):
        with db._connect() as conn:
            conn.execute(f'UPDATE {table} SET {column} = ? WHERE {where}', (value,))

    def blob(n, **kw):
        mid, p = received(db, f'bad {n}', 8000 + n, stored=True)
        db.insert_echo(p, path='0102', snr=1.0, transport_codes='11220000')
        return mid, p
    a, _ = blob(1)
    set_('channel_messages', 'pkt_payload', b'\xff\x00', f'id = {a}')
    b, pb = blob(2)
    set_('echoes', 'transport_codes', b'\xff\x00', f"pkt_payload = '{pb}'")
    c, pc = blob(3)
    set_('echoes', 'path', b'\xff\x00', f"pkt_payload = '{pc}'")
    d, pd = blob(4)
    set_('echoes', 'hash_size', -1, f"pkt_payload = '{pd}'")
    e, pe = blob(5)
    set_('echoes', 'snr', float('inf'), f"pkt_payload = '{pe}'")
    set_('channel_messages', 'snr', float('-inf'), f'id = {e}')
    set_('channel_messages', 'raw_packet', b'\x15', f"id = {seeded['own']}")
    set_('channel_messages', 'pkt_payload', None, f"id = {seeded['own']}")
    v1 = {m['id']: m for m in page(client)}
    assert v1[f'cm:{a}']['packet_hash'] is None and v1[f'cm:{a}']['echoes'] == 0
    assert v1[f'cm:{b}']['region'] is None and v1[f'cm:{b}']['echoes'] == 1
    assert v1[f'cm:{e}']['snr'] is None
    for mid, want in ((a, None), (b, ('0102', 2, 1, 1.0)), (c, (None, None, 1, 1.0)),
                      (d, ('0102', None, None, 1.0)), (e, ('0102', 2, 1, None))):
        r = client.get(f'/api/v1/messages/cm:{mid}/echoes')
        assert r.status_code == 200 and 'Infinity' not in r.get_data(as_text=True)
        got = [(x['path'], x['hops'], x['hash_size'], x['snr']) for x in r.get_json()['echoes']]
        assert got == ([want] if want else [])
    r = client.post(f"/api/v1/messages/cm:{seeded['own']}/resend")
    assert r.status_code == 409


def test_numbers_json_has_no_word_for():
    from app.api.v1 import dto
    for bad in (float('inf'), float('-inf'), float('nan'), b'x', 'x', True):
        assert dto._num(bad) is None and dto._int(bad) is None
    assert dto._num(2) == 2.0


# ---------------------------------------------------------------- cost

def count_statements(db, monkeypatch, fn):
    from app.storage.connection import ConnectionProvider
    seen, real = [], ConnectionProvider.open

    def traced(self):
        conn = real(self)
        conn.set_trace_callback(seen.append)
        return conn
    with monkeypatch.context() as m:
        m.setattr(ConnectionProvider, 'open', traced)
        fn()
    return [s for s in seen if s.lstrip().upper().startswith('SELECT')]


def test_the_query_count_does_not_grow(client, db, seeded, monkeypatch):
    db.upsert_channel(2, '#big', 'bb' * 16)
    for i in range(210):
        received(db, f'm{i}', 5000 + i, slot=2, key='bb' * 16)
    big = f"c:{channel_id('bb' * 16, '#big')}"
    page(client, big)                       # per-process caches filled
    few = count_statements(db, monkeypatch, lambda: page(client, big, limit=2))
    many = count_statements(db, monkeypatch, lambda: page(client, big, limit=200))
    assert len(few) == len(many) and 0 < len(many) <= 14, len(many)
    ids = ','.join(m['id'] for m in page(client, big))
    by_ids = count_statements(db, monkeypatch, lambda: client.get(f'/api/v1/messages?ids={ids}'))
    assert 0 < len(by_ids) <= 10
    client.get('/api/v1/conversations')
    before = len(count_statements(db, monkeypatch, lambda: client.get('/api/v1/conversations')))
    for i in range(3, 9):
        db.upsert_channel(i, f'#c{i}', f'{i:02x}' * 16)
        db.insert_channel_message(i, 'Kosu', 'x', 1)
    client.get('/api/v1/conversations')      # the notification context is cached
    after = len(count_statements(db, monkeypatch, lambda: client.get('/api/v1/conversations')))
    assert after == before


def test_echoes_are_counted_not_read(client, db, seeded, monkeypatch):
    def no(*a, **k):
        raise AssertionError('every echo row read')
    monkeypatch.setattr(db, 'get_echoes_for_payloads', no)
    assert {m['id']: m for m in page(client)}[f"cm:{seeded['new']}"]['region'] == 'pl'
    monkeypatch.setattr(message_meta, 'attach', no)
    assert len(echoes(client, f"cm:{seeded['new']}")[1]['echoes']) == 2


def test_a_full_page_of_old_messages_is_cheap(db):
    """J7: computed at read time. 200 rows without a payload, 5 echoes each
    (8 ms when written)."""
    db.upsert_channel(1, '#test', KEY)
    for i in range(200):
        _, p = received(db, f'message number {i} ' + 'x' * 80, 10_000 + i)
        for _ in range(5):
            db.insert_echo(p, path='0102', snr=1.0)
    rows = db.channel_page(CID, limit=200)[0]
    took = []
    for _ in range(5):
        t = time.perf_counter()
        message_meta.attach(db, rows)
        took.append(time.perf_counter() - t)
    assert {r['echo_count'] for r in rows} == {5}
    assert min(took) < 1.0


# ---------------------------------------------------------------- direct messages

def test_dm_delivery_equals_2x(client, db):
    def out(text, ts, code=None):
        return db.insert_direct_message(PK, 'out', text, ts, expected_ack=code)
    acked, failed, waiting = out('a', 1, 'ack1'), out('b', 2, 'ack2'), out('c', 3, 'ack3')
    late, incoming = out('d', 4, 'ack4'), db.insert_direct_message(PK, 'in', 'e', 5, path_len=0x81,
                                                                  snr=2.5)
    no_code = out('f', 6)
    db.insert_ack('ack1', snr=7.25, rssi=-80, route_type='FLOOD', dm_id=acked)
    db.update_dm_delivery_info(acked, 2, 4, 'aabb', 2)
    db.update_dm_delivery_status(acked, 'delivered')
    db.update_dm_delivery_status(failed, 'failed')
    db.update_dm_delivery_status(late, 'failed')
    db.insert_ack('ack4', snr=1.0, route_type='', dm_id=None)
    v1 = {m['id']: m for m in page(client, f'd:{PK}')}
    two = {m['id']: m for m in client.get(
        f'/api/dm/messages?conversation_id=pk_{PK}').get_json()['messages']}
    for mid in (acked, failed, waiting, late, no_code):
        d, old = v1[f'dm:{mid}']['delivery'], two[mid]
        if mid == late:         # an ACK of nobody: its four-byte code may be another message's
            assert (d['status'], d['snr'], d['route']) == ('failed', None, None)
            continue
        assert d['status'] == old.get('status', 'pending')
        assert d['snr'] == old.get('delivery_snr')
        assert d['route'] == (old.get('delivery_route') or None)
        assert d['hash_size'] == old['delivery_path_hash_size']
        assert d['path'] == old['delivery_path']
    assert v1[f'dm:{acked}']['delivery'] == {
        'status': 'delivered', 'attempt': 2, 'max_attempts': 4, 'path': 'aabb', 'hash_size': 2,
        'snr': 7.25, 'route': 'FLOOD'}
    got = v1[f'dm:{incoming}']
    assert (got['hops'], got['hash_size']) == (1, 3) and got['delivery'] is None
    for m in v1.values():
        assert (m['region'], m['packet_hash'], m['can_resend']) == (None, None, False)


def test_the_newest_ack_counts(client, db):
    mid = db.insert_direct_message(PK, 'out', 'a', 1, expected_ack='ack1')
    db.insert_ack('ack1', snr=1.0, route_type='OLD', dm_id=mid)
    with db._provider.transaction() as conn:
        conn.execute("UPDATE acks SET received_at = '2020-01-01 00:00:00'")
    db.insert_ack('retry', snr=2.0, route_type='NEW', dm_id=mid)      # a later attempt's code
    db.insert_ack('ack1', snr=3.0, route_type='NOBODY')
    d = client.get(f'/api/v1/messages/dm:{mid}').get_json()['message']['delivery']
    assert (d['snr'], d['route']) == (2.0, 'NEW')


def test_an_ack_without_a_dm_id_is_no_news(db, seeded):
    mid = db.insert_direct_message(PK, 'out', 'a', 1, expected_ack='ack1')
    db.insert_direct_message(PK, 'in', 'b', 2, expected_ack='ack9')
    start = db.event_cursor()
    db.insert_ack('ack9', snr=1.0)
    db.insert_ack('', snr=1.0)
    db.insert_ack('ack1', snr=1.0)
    assert types_after(db, start) == []
    db.insert_ack('ack1', snr=1.0, dm_id=mid)
    events = db.read_events(start).events
    assert [(e['type'], e['id'], e['conversation']) for e in events] == [
        ('message.updated', str(mid), f'd:{PK}')]


# ---------------------------------------------------------------- echoes

def echoes(client, mid):
    r = client.get(f'/api/v1/messages/{mid}/echoes')
    return r.status_code, r.get_json()


def test_echoes_of_an_old_message(client, seeded):
    status, body = echoes(client, f"cm:{seeded['new']}")
    assert status == 200 and not body['has_more']
    assert [(e['path'], e['hops'], e['hash_size']) for e in body['echoes']] == [
        ('', 0, 2), ('aabbccdd', 2, 2)]
    assert all(abs(e['ts'] - time.time()) < 3600 and e['direction'] == 'incoming'
               for e in body['echoes'])
    assert set(body['echoes'][0]) == {'path', 'hops', 'hash_size', 'snr', 'ts', 'direction', 'rssi'}


def test_echoes_are_capped(client, db, seeded):
    mid, p = received(db, 'loud', 3000)
    for i in range(201):
        db.insert_echo(p, path=f'{i:04x}')
    _, body = echoes(client, f'cm:{mid}')
    assert len(body['echoes']) == 200 and body['has_more']
    assert body['echoes'][0]['path'] == '0000'
    assert client.get(f'/api/v1/messages/cm:{mid}').get_json()['message']['echoes'] == 201


@pytest.mark.parametrize('bad', ['cm:99999', 'cm:0', 'x', 'dm:99999'])
def test_echoes_of_unknown_messages(client, bad):
    assert echoes(client, bad)[0] == 404


def test_echoes_of_a_blocked_sender_are_hidden(client, db, seeded):
    db.set_contact_blocked(PK, True)
    assert echoes(client, f"cm:{seeded['new']}")[0] == 404
    assert client.post(f"/api/v1/messages/cm:{seeded['new']}/resend").status_code == 404
    assert [m['id'] for m in page(client)] == [f"cm:{seeded['own']}", f"cm:{seeded['own_bare']}"]


def test_viewers_read_echoes_of_channels(make_app, device, db, seeded):
    app = make_app(manager=device.dm, auth='on')
    viewer, _ = token_client(app, role='viewer')
    status, body = echoes(viewer, f"cm:{seeded['old']}")
    assert status == 200 and len(body['echoes']) == 1
    dm = db.insert_direct_message(PK, 'in', 'hi', 1)
    assert echoes(viewer, f'dm:{dm}') == (200, {'echoes': [], 'has_more': False})
    db.upsert_contact('c9' * 32, 'Rep', type=2)
    admin = db.insert_direct_message('c9' * 32, 'in', 'reply', 1)
    assert echoes(viewer, f'dm:{admin}')[0] == 404
    assert viewer.post(f"/api/v1/messages/cm:{seeded['own']}/resend").status_code == 403
    assert viewer.get('/api/v1/analyzers').status_code == 200
    assert app.test_client().get(f"/api/v1/messages/cm:{seeded['old']}/echoes").status_code == 401


# ---------------------------------------------------------------- live

def types_after(db, cursor):
    return [(e['type'], e['id']) for e in db.read_events(cursor).events]


def test_the_first_echo_of_an_own_message_is_news(device, db):
    """The message has no payload until the echo is matched."""
    secret = hashlib.sha256(b'#test').digest()[:16].hex()
    device.commands.default('get_channel', lambda call: Event(EventType.CHANNEL_INFO, {
        'channel_idx': 1, 'channel_name': '#test', 'channel_secret': bytes.fromhex(secret)}))
    db.upsert_channel(1, '#test', secret)
    start = db.event_cursor()
    mid = device.dm.send_channel_message(1, 'hello')['id']
    # Stored after message.added: can_resend turned true
    assert types_after(db, start) == [('message.added', str(mid)), ('message.updated', str(mid))]
    raw = db.get_channel_message_by_id(mid)['raw_packet']
    start = db.event_cursor()
    device.receive(Event(EventType.RX_LOG_DATA, {
        'snr': 1.0, 'rssi': -90, 'payload': raw[:2] + '01ab' + raw[4:],
        'payload_length': len(raw) // 2 + 1}))
    assert ('message.echoes_changed', str(mid)) in types_after(db, start)
    assert db.get_echoes_for_message(raw[4:])[0]['cm_id'] == mid


def test_an_echo_of_an_unlinked_old_message_is_counted_but_not_news(client, db, seeded):
    """Known limit: insert_echo links by the stored payload. A received message
    has none only when its channel key was unknown as it came in (or it is from
    before R12, long after its echoes); the count is right at the next read."""
    mid, p = received(db, 'unlinked', 4000)
    start = db.event_cursor()
    db.insert_echo(p, path='01')
    assert types_after(db, start) == []
    assert client.get(f'/api/v1/messages/cm:{mid}').get_json()['message']['echoes'] == 1


def test_a_rebuilt_snapshot_is_no_news(db, seeded):
    start = db.event_cursor()
    db.update_message_raw_packet(seeded['own'], '1500aabb')
    assert types_after(db, start) == []


# ---------------------------------------------------------------- resend

@pytest.fixture
def resend(client, seeded):
    def post(client_id=None, mid=f"cm:{seeded['own']}", **body):
        if client_id is not None:
            body['client_id'] = client_id
        r = client.post(f'/api/v1/messages/{mid}/resend', json=body)
        return r.status_code, r.get_json()
    return post


def on_air(device):
    return [bytes(c.args[0]) for c in device.commands.called('send')]


def test_resend_puts_the_stored_packet_on_air(resend, device, db, seeded, client):
    start = db.event_cursor()
    rows = len(db.get_channel_messages(1, limit=100))
    status, body = resend()
    assert status == 200 and body['message']['id'] == f"cm:{seeded['own']}"
    raw = db.get_channel_message_by_id(seeded['own'])['raw_packet']
    assert on_air(device) == [b'\x41\x00' + bytes.fromhex(raw)]
    assert len(db.get_channel_messages(1, limit=100)) == rows and types_after(db, start) == []
    r = client.post(f"/api/v1/messages/cm:{seeded['own']}/resend")        # no body at all
    assert r.status_code == 200 and len(on_air(device)) == 2


@pytest.mark.parametrize('reply, status, code', [
    (REFUSED, 502, 'radio_rejected'),
    (LOST, 504, 'radio_timeout'),
    (None, 504, 'radio_timeout'),
    (TimeoutError(), 504, 'radio_timeout'),
    (RuntimeError('serial gone'), 500, 'internal_error'),
], ids=['refused', 'lost', 'none', 'bridge timeout', 'raises'])
def test_radio_failures(resend, device, reply, status, code):
    device.commands.reply('send', reply)
    got, body = resend()
    assert (got, body['error']['code']) == (status, code)
    assert 'serial gone' not in str(body)


def test_not_resendable(resend, client, db, device, seeded):
    dm = db.insert_direct_message(PK, 'out', 'x', 1)
    corrupt = db.insert_channel_message(1, 'Me', 'x', 1, is_own=True)
    db.update_message_raw_packet(corrupt, 'zz')
    for mid in (f"cm:{seeded['new']}", f"cm:{seeded['own_bare']}", f'dm:{dm}', f'cm:{corrupt}'):
        status, body = resend(mid=mid)
        assert (status, body['error']['code']) == (409, 'not_resendable'), mid
    assert resend(mid='cm:99999')[0] == 404 and on_air(device) == []


def test_a_message_deleted_meanwhile(resend, device, db, monkeypatch):
    def delete(**k):                # right after the packet went out
        with db._connect() as conn:
            conn.execute('DELETE FROM channel_messages')
    monkeypatch.setattr(device.dm.messaging, '_register_pending_echo', delete)
    for _ in range(2):
        status, body = resend('r1')
        assert (status, body['error']['code']) == (410, 'message_deleted')
    assert len(on_air(device)) == 1


def test_old_firmware_and_no_radio(resend, device):
    device.dm._fw_ver_code = 12
    status, body = resend('r1')
    assert (status, body['error']['code']) == (409, 'firmware_too_old')
    device.dm._connected = False
    assert resend('r1')[0] == 503
    device.dm._connected, device.dm._fw_ver_code = True, 13
    assert resend('r1')[0] == 200 and len(on_air(device)) == 1      # the id stayed free


@pytest.mark.parametrize('bad', [[1], 'x'])
def test_bad_bodies(client, seeded, bad):
    r = client.post(f"/api/v1/messages/cm:{seeded['own']}/resend", json=bad)
    assert r.status_code == 400
    r = client.post(f"/api/v1/messages/cm:{seeded['own']}/resend", data='{',
                    content_type='application/json')
    assert r.status_code == 400


def test_a_repeated_resend_transmits_once(resend, device):
    first = resend('r1')
    assert first[0] == 200
    device.dm._connected = False
    assert resend('r1') == first                # answered without the radio
    device.dm._connected = True
    assert len(on_air(device)) == 1
    assert resend('r2')[0] == 200 and len(on_air(device)) == 2
    assert resend()[0] == resend()[0] == 200 and len(on_air(device)) == 4


def test_a_lost_reply_is_not_resent(resend, device):
    device.commands.reply('send', LOST)
    assert resend('r1')[0] == 504
    assert resend('r1')[0] == 504 and len(on_air(device)) == 1
    device.commands.reply('send', REFUSED)
    assert resend('r2')[0] == 502
    assert resend('r2')[0] == 502 and len(on_air(device)) == 2
    assert resend('r3')[0] == 200 and len(on_air(device)) == 3


def test_a_send_and_a_resend_do_not_share_an_id(resend, client, db, device, seeded):
    url = f'/api/v1/conversations/{CONV}/messages'
    assert client.post(url, json={'text': 'hi', 'client_id': 's1'}).status_code == 201
    status, body = resend('s1')
    assert (status, body['error']['code']) == (409, 'client_id_reused') and on_air(device) == []
    assert resend('r1')[0] == 200
    r = client.post(url, json={'text': 'resend', 'client_id': 'r1'})
    assert r.status_code == 409 and r.get_json()['error']['code'] == 'client_id_reused'
    other = db.insert_channel_message(1, 'Me', 'two', 1, is_own=True)
    db.update_message_raw_packet(other, '1500aabb')
    assert resend('r1', mid=f'cm:{other}')[0] == 409


def test_2x_answers_are_unchanged(client, device, seeded):
    url = f"/api/messages/{seeded['own']}/resend"
    r = client.post(url)
    assert r.status_code == 200 and set(r.get_json()) == {'success', 'message', 'id', 'bytes'}
    for reply, status in ((REFUSED, 500), (LOST, 500)):
        device.commands.reply('send', reply)
        r = client.post(url)
        assert r.status_code == status and set(r.get_json()) == {'success', 'error'}
    r = client.post(f"/api/messages/{seeded['own_bare']}/resend")
    assert r.status_code == 400 and set(r.get_json()) == {'success', 'error'}


# ---------------------------------------------------------------- analyzers

def test_analyzers(client, db):
    for a in db.list_analyzers():
        db.delete_analyzer(a['id'])
    assert client.get('/api/v1/analyzers').get_json() == {'analyzers': []}
    one = db.create_analyzer('B', 'https://b.example/{packetHash}')
    off = db.create_analyzer('A', 'https://a.example/{packetHash}')
    db.set_default_analyzer(one)
    db.update_analyzer(off, is_disabled=True)
    assert client.get('/api/v1/analyzers').get_json() == {'analyzers': [
        {'id': one, 'name': 'B', 'url_template': 'https://b.example/{packetHash}',
         'is_default': True, 'is_disabled': False}]}
