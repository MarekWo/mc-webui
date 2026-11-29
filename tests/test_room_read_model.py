"""R18: rooms in the /api/v1 read model (read_model.py, conversations.py, dto.py).

Viewers see a room only when the owner shares it (viewers 'read' or
'post'), and then its posts (txt_type 2) and plain texts, never CLI texts.
Room post authors are resolved when read from the 8-hex prefix.
"""
import pytest

from app.api.v1 import dto
from app.services.conversations import ConversationService

ROOM = 'e448c6c57203' + 'ab' * 26
CHAT = 'c1' * 32
RPT = 'd1' * 32
ALICE = 'a1b2c3d4' + '11' * 28
TWIN1 = 'ffeeddcc' + '22' * 28
TWIN2 = 'ffeeddcc' + '33' * 28


@pytest.fixture
def rows(db):
    db.upsert_contact(ROOM, 'Room', type=3)
    db.upsert_contact(CHAT, 'Kosu', type=1)
    db.upsert_contact(RPT, 'Rpt', type=2)
    db.upsert_contact(ALICE, 'Alice', type=1)
    db.upsert_contact(TWIN1, 'Twin1', type=1)
    db.upsert_contact(TWIN2, 'Twin2', type=1)
    ids = {
        'post': db.insert_direct_message(ROOM, 'in', 'hello', 1000, txt_type=2,
                                         author_prefix='a1b2c3d4'),
        'system': db.insert_direct_message(ROOM, 'in', 'welcome', 1001, txt_type=2,
                                           author_prefix=ROOM[:8]),
        'twin': db.insert_direct_message(ROOM, 'in', 'who', 1002, txt_type=2,
                                         author_prefix='ffeeddcc'),
        'stranger': db.insert_direct_message(ROOM, 'in', 'new', 1003, txt_type=2,
                                             author_prefix='0badf00d'),
        'cli': db.insert_direct_message(ROOM, 'in', '> ok', 1004, txt_type=1),
        'own': db.insert_direct_message(ROOM, 'out', 'mine', 1005),
        'chat': db.insert_direct_message(CHAT, 'in', 'hi', 1006),
        'rpt': db.insert_direct_message(RPT, 'in', 'rpt', 1007),
    }
    return ids


def svc(db, viewer=False, view=None):
    return ConversationService(lambda: db, chat_only=viewer, room_view=view)


def texts(page):
    return [r['content'] for r in page['rows']]


class TestViewerPredicate:
    def test_hidden_room_is_owner_only(self, db, rows):
        assert {c['pk'] for c in svc(db, viewer=True).list() if c['kind'] == 'd'} == {CHAT}
        with pytest.raises(LookupError):
            svc(db, viewer=True).get(f'd:{ROOM}')
        assert svc(db, viewer=True).messages_by_ids([f"dm:{rows['post']}"]) == []
        owner = svc(db)
        assert {c['pk'] for c in owner.list() if c['kind'] == 'd'} == {ROOM, CHAT, RPT}

    @pytest.mark.parametrize('mode', ['read', 'post'])
    def test_shared_room_posts_and_plain_texts(self, db, rows, mode):
        db.save_room_settings(ROOM, viewers=mode)
        viewer = svc(db, viewer=True)
        assert {c['pk'] for c in viewer.list() if c['kind'] == 'd'} == {ROOM, CHAT}
        assert texts(viewer.messages(f'd:{ROOM}')) == ['hello', 'welcome', 'who', 'new', 'mine']
        conv = viewer.get(f'd:{ROOM}')
        assert conv['last']['content'] == 'mine' and conv['unread_count'] == 4
        assert [s for s, _ in viewer.messages_by_ids(
            [f"dm:{rows['cli']}", f"dm:{rows['post']}"])] == ['dm']
        with pytest.raises(LookupError):
            viewer.message(f"dm:{rows['cli']}")

    def test_repeaters_stay_owner_only(self, db, rows):
        db.save_room_settings(ROOM, viewers='read')
        with pytest.raises(LookupError):
            svc(db, viewer=True).get(f'd:{RPT}')

    def test_owner_sees_everything(self, db, rows):
        assert len(svc(db).messages(f'd:{ROOM}')['rows']) == 6


class TestAuthors:
    def test_resolved_at_read_time(self, db, rows):
        page = svc(db).messages(f'd:{ROOM}')
        authors = {r['content']: dto.direct_message(r)['author'] for r in page['rows']}
        assert authors == {
            'hello': {'prefix': 'a1b2c3d4', 'public_key': ALICE, 'name': 'Alice'},
            'welcome': {'prefix': ROOM[:8], 'public_key': ROOM, 'name': 'system'},
            'who': {'prefix': 'ffeeddcc', 'public_key': None, 'name': None},
            'new': {'prefix': '0badf00d', 'public_key': None, 'name': None},
            '> ok': None, 'mine': None,
        }

    def test_a_contact_learned_later_fills_it_in(self, db, rows):
        key = '0badf00d' + '44' * 28
        db.upsert_contact(key, 'Late', type=1)
        _space, row = svc(db).message(f"dm:{rows['stranger']}")
        assert dto.direct_message(row)['author'] == {'prefix': '0badf00d', 'public_key': key,
                                                     'name': 'Late'}

    def test_by_ids_and_last_message(self, db, rows):
        [(_s, row)] = svc(db).messages_by_ids([f"dm:{rows['post']}"])
        assert dto.direct_message(row)['author']['name'] == 'Alice'
        db.insert_direct_message(ROOM, 'in', 'latest', 2000, txt_type=2, author_prefix='a1b2c3d4')
        conv = dto.conversation(svc(db).get(f'd:{ROOM}'))
        assert conv['last_message']['author']['name'] == 'Alice'

    def test_signed_dm_from_a_chat_contact_has_no_author(self, db, rows):
        dm = db.insert_direct_message(CHAT, 'in', 'signed', 3000, txt_type=2,
                                      author_prefix='a1b2c3d4')
        _s, row = svc(db).message(f'dm:{dm}')
        assert dto.direct_message(row)['author'] is None

    def test_channel_messages_have_no_author(self, db):
        db.upsert_channel(1, '#test', 'aa' * 16)
        m = db.insert_channel_message(1, 'Kosu', 'x', 1)
        _s, row = svc(db).message(f'cm:{m}')
        assert dto.message('cm', row)['author'] is None

    def test_prefix_lookup(self, db, rows):
        found = db.contacts_by_prefixes(['a1b2c3d4', 'ffeeddcc', 'nothex!!', "' OR 1=1", ''])
        assert found['a1b2c3d4'] == [{'public_key': ALICE, 'name': 'Alice', 'type': 1}]
        assert len(found['ffeeddcc']) == 2 and set(found) == {'a1b2c3d4', 'ffeeddcc'}

    def test_blocked_contacts_are_no_authors(self, db, rows):
        db.set_contact_blocked(ALICE, True)
        _s, row = svc(db).message(f"dm:{rows['post']}")
        assert dto.direct_message(row)['author'] == {'prefix': 'a1b2c3d4', 'public_key': None,
                                                     'name': None}
        db.set_contact_blocked(TWIN2, True)          # one twin left: it is the author
        _s, row = svc(db).message(f"dm:{rows['twin']}")
        assert dto.direct_message(row)['author']['name'] == 'Twin1'

    def test_a_chat_contact_wins_a_collision(self, db, rows):
        db.upsert_contact(TWIN2, 'Twin2', type=2)    # a repeater shares the prefix
        _s, row = svc(db).message(f"dm:{rows['twin']}")
        assert dto.direct_message(row)['author']['public_key'] == TWIN1


class TestConversationShape:
    def test_kind_room_and_owner_block(self, db, rows):
        db.save_room_settings(ROOM, viewers='post', muted=True)
        view = lambda item: {'can_post': True, 'logged_in': True, 'role': 'admin',  # noqa: E731
                             'viewers': item['room_viewers']}
        conv = dto.conversation(svc(db, view=view).get(f'd:{ROOM}'))
        assert conv['id'] == f'd:{ROOM}' and conv['kind'] == 'room'
        assert conv['room'] == {'can_post': True, 'logged_in': True, 'role': 'admin',
                                'viewers': 'post'}
        assert conv['muted'] is True and conv['attention_count'] == 0
        assert conv['unread_count'] == 5              # the owner counts the CLI text too

    def test_viewer_block_is_allow_listed(self, db, rows):
        db.save_room_settings(ROOM, viewers='read')
        view = lambda item: {'can_post': False}  # noqa: E731
        conv = dto.conversation(svc(db, viewer=True, view=view).get(f'd:{ROOM}'))
        assert conv['room'] == {'can_post': False}

    def test_other_conversations_have_no_room(self, db, rows):
        conv = dto.conversation(svc(db).get(f'd:{CHAT}'))
        assert conv['kind'] == 'direct' and conv['room'] is None and conv['muted'] is False

    def test_room_summaries(self, db, rows):
        db.set_room_password(ROOM, 'pw')
        [room] = db.room_summaries()
        assert room['public_key'] == ROOM and room['has_password'] is True
        assert room['viewers'] == 'hidden' and room['auto_login'] is False
        assert 'password' not in room
        assert db.room_summaries(CHAT) == []
