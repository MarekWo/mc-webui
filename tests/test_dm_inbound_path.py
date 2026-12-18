"""T23 (/api/v1 revision 13): the heard packet of an incoming DM.

RX_LOG_DATA TXT_MSG frames addressed to us are matched with the DM that
follows (app/domain/dm_frames.py) on the real DeviceManager over the fake
radio; the copies show on the v1 message and /messages/dm:<id>/echoes.
"""

import pytest

pytest.importorskip('meshcore', reason='the fake radio is built on meshcore events')

from meshcore.events import Event, EventType  # noqa: E402

from app.domain.dm_frames import DmFrameMatcher  # noqa: E402
from app.domain.packets import TXT_MSG_TYPE_BYTE, compute_packet_hash  # noqa: E402
from tests.fakes import SELF_PUBKEY, contact  # noqa: E402

V1 = '/api/v1'
KEY = 'b1' * 32
OWN = SELF_PUBKEY[:2]
MAC_AND_DATA = 'c0ffee' + '11' * 16


def payload(src=KEY[:2], dest=OWN, body=MAC_AND_DATA):
    return dest + src + body


def frame(pkt_payload, path='', hash_size=1, flood=True, snr=5.0, rssi=-90, scoped=False):
    """The raw packet of a TXT_MSG as RX_LOG_DATA carries it."""
    route = (0x00 if scoped else 0x01) if flood else (0x03 if scoped else 0x02)
    header = (0x02 << 2) | route
    hops = len(path) // (2 * hash_size)
    raw = bytes([header]).hex() + ('abcd0000' if scoped else '')
    raw += bytes([hops | ((hash_size - 1) << 6)]).hex() + path + pkt_payload
    return Event(EventType.RX_LOG_DATA, {'snr': snr, 'rssi': rssi, 'payload': raw,
                                         'payload_length': len(raw) // 2})


def dm(text, path_len=1, mode=0, snr=5.0, prefix=KEY[:12], sender_ts=1764000000):
    return Event(EventType.CONTACT_MSG_RECV, {
        'type': 'PRIV', 'SNR': snr, 'pubkey_prefix': prefix, 'path_len': path_len,
        'path_hash_mode': -1 if path_len == 0xFF else mode, 'txt_type': 0,
        'sender_timestamp': sender_ts, 'text': text})


@pytest.fixture
def radio(device, db):
    device.mc.add(contact(KEY, 'Kosu'))
    db.upsert_contact(KEY, name='Kosu', source='device')
    return device


@pytest.fixture
def api(make_app, radio):
    return make_app(manager=radio.dm, auth='off').test_client()


def last_dm(db):
    return db.get_dm_by_id(max(r['id'] for r in db.get_dm_messages(KEY, limit=100)))


def v1_message(api, dm_id):
    r = api.get(f'{V1}/messages', query_string={'ids': f'dm:{dm_id}'})
    assert r.status_code == 200, r.get_json()
    return r.get_json()['messages'][0]


def v1_echoes(api, dm_id):
    r = api.get(f'{V1}/messages/dm:{dm_id}/echoes')
    assert r.status_code == 200, r.get_json()
    return r.get_json()['echoes']


def test_a_flood_dm_gets_its_path_and_copies(radio, db, api):
    p = payload()
    radio.receive(frame(p, path='d1', snr=5.0, rssi=-88),
                  frame(p, path='e2', snr=-3.25, rssi=-110),     # a second repeater
                  dm('hi', path_len=1, snr=5.0))
    radio.receive(frame(p, path='f3e2', snr=1.0, rssi=-100))     # heard after the DM
    row = last_dm(db)
    assert row['pkt_payload'] == p
    msg = v1_message(api, row['id'])
    assert msg['echoes'] == 3 and msg['rssi'] == -88
    assert msg['packet_hash'] == compute_packet_hash(p, TXT_MSG_TYPE_BYTE)
    assert msg['packet_hash'] != compute_packet_hash(p)          # not the channel type byte
    assert [(e['path'], e['hops'], e['snr'], e['rssi']) for e in v1_echoes(api, row['id'])] == [
        ('d1', 1, 5.0, -88), ('e2', 1, -3.25, -110), ('f3e2', 2, 1.0, -100)]


def test_two_byte_hashes(radio, db, api):
    p = payload()
    radio.receive(frame(p, path='d103adc6', hash_size=2), dm('hi', path_len=2, mode=1))
    e = v1_echoes(api, last_dm(db)['id'])
    assert [(x['path'], x['hops'], x['hash_size']) for x in e] == [('d103adc6', 2, 2)]


def test_a_direct_dm_has_one_copy_without_a_path(radio, db, api):
    p = payload()
    radio.receive(frame(p, flood=False, snr=9.5, rssi=-60), dm('hi', path_len=0xFF, snr=9.5))
    dm_id = last_dm(db)['id']
    assert [(e['path'], e['hops']) for e in v1_echoes(api, dm_id)] == [('', 0)]
    assert v1_message(api, dm_id)['rssi'] == -60


def test_a_scoped_dm_still_matches(radio, db, api):
    p = payload()
    radio.receive(frame(p, path='d1', scoped=True), dm('hi'))
    assert v1_message(api, last_dm(db)['id'])['echoes'] == 1


def test_an_offline_queued_dm_has_none(radio, db, api):
    radio.receive(dm('queued while away'))
    msg = v1_message(api, last_dm(db)['id'])
    assert msg['echoes'] is None and msg['packet_hash'] is None and msg['rssi'] is None
    assert v1_echoes(api, last_dm(db)['id']) == []


@pytest.mark.parametrize('other', [
    dict(src='aa'),                     # another sender
    dict(dest='77'),                    # to another node
], ids=['sender', 'recipient'])
def test_frames_of_others_are_not_taken(radio, db, api, other):
    radio.receive(frame(payload(**other), path='d1'), dm('hi'))
    assert v1_message(api, last_dm(db)['id'])['echoes'] is None


@pytest.mark.parametrize('frame_kw, dm_kw', [
    (dict(snr=4.75, path='d1'), dict(snr=5.0)),         # another reading
    (dict(path='d1e2'), dict(path_len=1)),              # another route
    (dict(flood=False, path='d1'), dict(path_len=1)),   # direct frame, flood DM
], ids=['snr', 'path_len', 'route'])
def test_a_frame_that_does_not_fit_is_not_taken(radio, db, api, frame_kw, dm_kw):
    radio.receive(frame(payload(), **frame_kw), dm('hi', **dm_kw))
    assert v1_message(api, last_dm(db)['id'])['echoes'] is None


def test_a_dropped_retry_takes_its_frames_along(radio, db, api):
    radio.receive(frame(payload(body='01' * 19), path='d1'), dm('hi', sender_ts=1764000000))
    first = last_dm(db)['id']
    # The retry: a new encryption, dropped as a duplicate
    radio.receive(frame(payload(body='02' * 19), path='d1'), dm('hi', sender_ts=1764000000))
    assert last_dm(db)['id'] == first
    # ...and its frame does not land on the next DM of that sender
    radio.receive(dm('next one'))
    assert v1_message(api, last_dm(db)['id'])['echoes'] is None
    assert v1_message(api, first)['echoes'] == 1


def test_a_disconnect_forgets_waiting_frames(radio, db, api):
    radio.receive(frame(payload(), path='d1'))
    radio.dm.dm_frames.clear()          # what _on_disconnected does
    radio.receive(dm('hi'))
    assert v1_message(api, last_dm(db)['id'])['echoes'] is None


def test_events(radio, db):
    start = db.event_cursor()
    p = payload()
    radio.receive(frame(p, path='d1'), dm('hi'))
    radio.receive(frame(p, path='e2'))
    dm_id = str(last_dm(db)['id'])
    got = [(e['type'], e['kind']) for e in db.read_events(start).events if e['id'] == dm_id]
    assert ('message.added', 'direct_message') in got
    assert ('message.updated', 'direct_message') in got
    assert ('message.echoes_changed', 'direct_message') in got
    conv = {e['conversation'] for e in db.read_events(start).events if e['id'] == dm_id}
    assert conv == {f'd:{KEY}'}


def test_a_copy_heard_while_the_dm_is_stored_goes_with_it():
    m = DmFrameMatcher(clock=lambda: 1000.0)
    base = {'path': '', 'rssi': -1, 'hash_size': 1, 'transport_codes': None,
            'route_type': 1, 'path_len_raw': 1, 'snr': 5.0}
    p = payload()
    m.add({**base, 'payload': p})
    assert len(m.take(KEY[:12], 1, 5.0)) == 1
    assert m.add({**base, 'payload': p, 'path': 'e2'}) is None     # held, not buffered
    assert m.take(KEY[:12], 1, 5.0) == []                          # no candidate for the next DM
    assert [f['path'] for f in m.remember(p, 9)] == ['e2']
    assert m.add({**base, 'payload': p, 'path': 'f3'}) == 9


def test_copies_of_a_dm_not_stored_are_dropped():
    m = DmFrameMatcher(clock=lambda: 1000.0)
    base = {'path': '', 'rssi': -1, 'hash_size': 1, 'transport_codes': None,
            'route_type': 1, 'path_len_raw': 1, 'snr': 5.0}
    p = payload()
    m.add({**base, 'payload': p})
    m.take(KEY[:12], 1, 5.0)
    m.forget(p)
    assert m.add({**base, 'payload': p}) is None
    assert m.take(KEY[:12], 1, 5.0) == []


def test_the_matcher_takes_the_newest_fitting_frame_and_expires():
    now = [1000.0]
    m = DmFrameMatcher(clock=lambda: now[0])
    base = {'path': '', 'rssi': -1, 'hash_size': 1, 'transport_codes': None,
            'route_type': 1, 'path_len_raw': 1, 'snr': 5.0}
    m.add({**base, 'payload': payload(body='01' * 8)})
    m.add({**base, 'payload': payload(body='02' * 8)})
    assert [f['payload'] for f in m.take(KEY[:12], 1, 5.0)] == [payload(body='02' * 8)]
    now[0] += 31
    assert m.take(KEY[:12], 1, 5.0) == []           # the older one expired
    m.remember(payload(), 7)
    frame_ = {**base, 'payload': payload()}
    assert m.add(frame_) == 7
    now[0] += 121
    assert m.add(frame_) is None                    # forgotten: waits as a new frame
