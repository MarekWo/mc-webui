"""The 2.x DM history names the author of a room post (R18 step 8).

Same resolution as /api/v1 (app/services/conversations.resolve_authors) and
the same keys as the live Socket.IO ``new_message`` payload.
"""
import pytest

ROOM = 'e4' * 32
EVIL = '<img src=x onerror=alert(1)>'


def add(db, prefix, text='post', peer=ROOM, txt_type=2, **kw):
    return db.insert_direct_message(peer, kw.pop('direction', 'in'), text, kw.pop('ts', 1_900_000_000),
                                    txt_type=txt_type, author_prefix=prefix, **kw)


@pytest.fixture
def client(make_app, db):
    db.upsert_contact(ROOM, 'The Room', type=3)
    return make_app(auth='off').test_client()


def history(client, conversation=f'pk_{ROOM}'):
    r = client.get('/api/dm/messages', query_string={'conversation_id': conversation})
    assert r.status_code == 200
    return [(m['author'], m['author_prefix']) for m in r.get_json()['messages']]


def test_known_unknown_and_system_authors(client, db):
    db.upsert_contact('a1b2c3d4' + '0' * 56, 'Alice', type=1)
    add(db, 'a1b2c3d4', 'one', ts=1_900_000_001)
    add(db, 'ffffffff', 'two', ts=1_900_000_002)
    add(db, ROOM[:8], 'three', ts=1_900_000_003)
    assert history(client) == [('Alice', 'a1b2c3d4'), (None, 'ffffffff'), ('system', ROOM[:8])]


def test_own_posts_and_plain_texts_have_no_author(client, db):
    add(db, None, 'mine', direction='out', txt_type=0, ts=1_900_000_001)
    add(db, None, 'plain', txt_type=0, ts=1_900_000_002)
    assert history(client) == [(None, None), (None, None)]


def test_a_signed_dm_from_a_chat_contact_has_no_author(client, db):
    peer = 'c1' * 32
    db.upsert_contact(peer, 'Carol', type=1)
    add(db, 'a1b2c3d4', peer=peer)
    assert history(client, f'pk_{peer}') == [(None, None)]


def test_a_blocked_author_shows_as_its_prefix(client, db):
    key = 'a1b2c3d4' + '0' * 56
    db.upsert_contact(key, 'Alice', type=1)
    db.set_contact_blocked(key, True)
    add(db, 'a1b2c3d4')
    assert history(client) == [(None, 'a1b2c3d4')]


def test_a_short_key_prefix_and_a_name_conversation_work_too(client, db):
    db.upsert_contact('a1b2c3d4' + '0' * 56, 'Alice', type=1)
    add(db, 'a1b2c3d4')
    assert history(client, f'pk_{ROOM[:12]}') == [('Alice', 'a1b2c3d4')]
    assert history(client, 'name_The Room') == [('Alice', 'a1b2c3d4')]


def test_the_name_is_passed_through_verbatim(client, db):
    """JSON carries the raw name; dm.js puts it in with textContent."""
    db.upsert_contact('a1b2c3d4' + '0' * 56, EVIL, type=1)
    add(db, 'a1b2c3d4')
    assert history(client) == [(EVIL, 'a1b2c3d4')]
