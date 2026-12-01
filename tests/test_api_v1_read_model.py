"""R16: the /api/v1 read model (app/services/conversations.py,
app/storage/radio_db/read_model.py, app/api/v1/dto.py)."""

import pytest

from app.domain.ids import channel_id
from app.services.conversations import (MAX_IDS, ConversationService, parse_conversation,
                                        parse_message_id)

KEY = 'aa' * 16
CID = channel_id(KEY, '#test')
PK = 'c1' * 32
OTHER = 'c2' * 32


@pytest.fixture
def svc(db):
    db.upsert_channel(1, '#test', KEY)
    db.upsert_contact(PK, 'Kosu', type=1)
    return ConversationService(lambda: db)


def ids(page):
    return [r['id'] for r in page['rows']]


def test_ids_parse():
    assert parse_conversation(f'c:{CID}') == ('c', CID)
    assert parse_conversation(f'd:{PK}') == ('d', PK)
    for bad in ('c:1', 'd:abc', f'x:{CID}', None, f'd:{PK.upper()}', 'c:', 7):
        with pytest.raises(LookupError):
            parse_conversation(bad)
    assert parse_message_id('cm:12') == ('cm', 12)
    for bad in ('cm:0', 'cm:-1', 'xm:1', 'dm:', 'dm:1a', None):
        with pytest.raises(ValueError):
            parse_message_id(bad)


def test_keyset_paging_is_stable_on_equal_timestamps(db, svc):
    made = [db.insert_channel_message(1, 'A', f'm{i}', 1000 + i // 2) for i in range(7)]
    conv = f'c:{CID}'
    newest = svc.messages(conv, limit=3)
    assert ids(newest) == made[4:] and newest['has_more']
    older = svc.messages(conv, before=f'cm:{made[4]}', limit=3)
    assert ids(older) == made[1:4] and older['has_more']
    oldest = svc.messages(conv, before=f'cm:{made[1]}', limit=3)
    assert ids(oldest) == made[:1] and not oldest['has_more']
    newer = svc.messages(conv, after=f'cm:{made[1]}', limit=3)
    assert ids(newer) == made[2:5] and newer['has_more']
    assert not svc.messages(conv, after=f'cm:{made[4]}', limit=3)['has_more']


def test_anchor_must_be_in_the_conversation(db, svc):
    db.upsert_channel(2, '#other', 'bb' * 16)
    elsewhere = db.insert_channel_message(2, 'A', 'x', 1)
    dm = db.insert_direct_message(PK, 'in', 'x', 1)
    for anchor in (f'cm:{elsewhere}', f'dm:{dm}', 'cm:999', 'junk'):
        with pytest.raises(ValueError):
            svc.messages(f'c:{CID}', before=anchor)
    with pytest.raises(ValueError):
        svc.messages(f'c:{CID}', before=f'cm:{elsewhere}', after=f'cm:{elsewhere}')
    for limit in ('0', '201', 'x'):
        with pytest.raises(ValueError):
            svc.messages(f'c:{CID}', limit=limit)


def test_blocked_senders_are_left_out_before_the_limit(db, svc):
    db.upsert_contact(OTHER, 'Troll', type=1)
    db.set_contact_blocked(OTHER, True)
    db.set_name_blocked('Spammer', True)
    keep = db.insert_channel_message(1, 'Kosu', 'ok', 1000)
    for i in range(5):
        db.insert_channel_message(1, 'Troll' if i % 2 else 'Spammer', 'no', 1001 + i)
    page = svc.messages(f'c:{CID}', limit=1)
    assert ids(page) == [keep] and not page['has_more']
    conv = svc.get(f'c:{CID}')
    assert conv['unread_count'] == 1 and conv['last']['id'] == keep
    db.insert_direct_message(OTHER, 'in', 'hidden', 5)
    assert [c['kind'] for c in svc.list()] == ['c']
    with pytest.raises(LookupError):
        svc.get(f'd:{OTHER}')
    assert svc.messages_by_ids([f'cm:{keep}', 'cm:2']) == [('cm', svc.message(f'cm:{keep}')[1])]


def test_unread_counts_follow_the_read_markers(db, svc):
    db.insert_channel_message(1, 'A', 'old', 100)
    db.insert_channel_message(1, 'A', 'new', 200)
    db.insert_channel_message(1, 'Me', 'own', 300, is_own=True)
    db.mark_read('chan_1', 150)
    conv = svc.get(f'c:{CID}')
    assert conv['read_ts'] == 150 and conv['unread_count'] == 1
    db.insert_direct_message(PK, 'in', 'a', 100)
    db.insert_direct_message(PK, 'in', 'b', 200)
    db.insert_direct_message(PK, 'out', 'c', 300)
    db.mark_read(f'dm_pk_{PK[:12]}', 150)          # 2.x wrote key prefixes
    dm = svc.get(f'd:{PK}')
    assert dm['read_ts'] == 150 and dm['unread_count'] == 1
    db.mark_read(f'dm_pk_{PK}', 250)
    assert svc.get(f'd:{PK}')['unread_count'] == 0


def test_a_contact_without_messages_is_a_conversation(db, svc):
    conv = svc.get(f'd:{PK}')
    assert conv['last'] is None and conv['unread_count'] == 0
    with pytest.raises(LookupError):
        svc.get(f'd:{OTHER}')
    assert [c['kind'] for c in svc.list()] == ['c']   # listed once it has messages


def test_batch_by_ids(db, svc):
    cm = db.insert_channel_message(1, 'A', 'x', 1)
    dm = db.insert_direct_message(PK, 'in', 'y', 2)
    got = svc.messages_by_ids([f'dm:{dm}', f'cm:{cm}', f'cm:{cm}', 'dm:999'])
    assert [(s, r['id']) for s, r in got] == [('dm', dm), ('cm', cm)]
    with pytest.raises(ValueError):
        svc.messages_by_ids(['cm:1'] * (MAX_IDS + 1))
    with pytest.raises(ValueError):
        svc.messages_by_ids(['cm:x'])


def test_rows_never_carry_raw_columns(db, svc):
    cm = db.insert_channel_message(1, 'A', 'x', 1, raw_json='{}', pkt_payload='ab')
    db.update_message_raw_packet(cm, 'ff')
    db.insert_echo('ab', path='01', snr=1.0)
    row = svc.message(f'cm:{cm}')[1]
    assert not {'raw_json', 'raw_packet', 'pkt_payload'} & set(row)
    assert row['echo_count'] == 1
    channel = db.channel_summaries()[0]
    assert 'secret' not in channel


def test_dto_shapes(db, svc):
    from app.api.v1 import dto
    db.insert_direct_message(PK, 'out', 'x', 1)
    row = db.dm_page(PK)[0][0]
    out = dto.direct_message(row)
    assert out['own'] and out['delivery']['status'] == 'pending' and out['sender'] is None
    assert dto.device(None, False)['public_key'] is None
    assert dto.device({'public_key': 'AB', 'self_info': 'not json'}, True)['public_key'] == 'ab'
    c = dto.contact({'public_key': PK, 'adv_lat': 1642, 'adv_lon': 1, 'last_seen':
                     '2026-01-01 00:00:00', 'last_advert': '1700000000'})
    assert dto.contact({'public_key': PK, 'adv_lat': 0, 'adv_lon': 0.0})['lat'] is None
    assert dto.contact({'public_key': PK, 'adv_lat': 0, 'adv_lon': 21.0})['lon'] == 21.0
    assert dto.pending_contact({'public_key': PK, 'adv_lat': 0, 'adv_lon': 0})['lon'] is None
    assert c['lat'] is None and c['last_seen'] == 1767225600 and c['last_advert'] == 1700000000


def test_too_many_ids_are_refused_before_parsing(svc):
    with pytest.raises(ValueError, match='At most'):
        svc.messages_by_ids(['junk'] * (MAX_IDS + 1))
