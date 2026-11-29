"""
Golden tests for room server posts on the DM receive path (R18).

A room pushes each stored post as CONTACT_MSG_RECV txt_type 2 from the room
itself, the author's 4-byte key prefix in ``signature``. Same harness as
tests/test_receive_handlers_golden.py: one event through the real dispatcher
into the real handler, then the row written and the bus emit, exactly.
"""

import json
import logging
import sqlite3

import pytest

pytest.importorskip('meshcore', reason='the handlers consume meshcore events')

from app.events.bus import OWNER_ONLY  # noqa: E402
from tests.fakes import contact, room_post  # noqa: E402

pytestmark = pytest.mark.characterization

ROOM = 'e448c6c57203' + 'ab' * 26
ROOM_PREFIX = ROOM[:12]
AUTHOR = 'A1B2C3D4'
NOW = 1764000000                # FakeClock.START
VOLATILE = {'created_at'}


@pytest.fixture(autouse=True)
def no_swallowed_errors(caplog):
    caplog.set_level(logging.DEBUG, logger='app.device_manager')
    yield caplog
    swallowed = [r.getMessage() for r in caplog.get_records('call')
                 if r.name == 'app.device_manager' and r.levelno >= logging.ERROR
                 and r.getMessage().startswith('Error handling')]
    assert not swallowed, f"handler crashed and swallowed it: {swallowed}"


@pytest.fixture
def bus_events(device):
    got = []
    device.bus.subscribe(lambda t, p: got.append(p), topics=['new_message'])
    return got


def dm_rows(db):
    con = sqlite3.connect(db.db_path)
    con.row_factory = sqlite3.Row
    try:
        result = con.execute('SELECT * FROM direct_messages ORDER BY id').fetchall()
    finally:
        con.close()
    return [{k: r[k] for k in r.keys() if k not in VOLATILE} for r in result]


def emits(device):
    return [(e.event, e.namespace, e.data) for e in device.socketio.emits]


@pytest.fixture
def room(device):
    device.mc.add(contact(ROOM, name='Room', type=3))
    return device


class TestRoomPost:
    def test_golden_hidden_room(self, room, db, bus_events):
        event = room_post(ROOM_PREFIX, AUTHOR.lower(), 'hello room', sender_timestamp=NOW - 300)
        event.payload['signature'] = AUTHOR            # case is normalised
        room.receive(event)

        [row] = dm_rows(db)
        assert row == {
            'id': 1, 'contact_pubkey': ROOM, 'direction': 'in', 'content': 'hello room',
            'timestamp': NOW, 'sender_timestamp': NOW - 300, 'txt_type': 2,
            'snr': 5.25, 'path_len': 1, 'expected_ack': None, 'pkt_payload': None,
            'signature': None, 'raw_json': json.dumps(event.payload, default=str),
            'delivery_status': None, 'delivery_attempt': None,
            'delivery_max_attempts': None, 'delivery_path': None,
            'delivery_path_hash_size': 1, 'author_prefix': 'a1b2c3d4',
        }
        assert bus_events == [{
            'type': 'dm', 'contact_pubkey': ROOM, 'sender': 'Room',
            'content': 'hello room', 'timestamp': NOW, 'id': 1, 'txt_type': 2,
            'room': True, 'author_prefix': 'a1b2c3d4', 'author': None,
            'room_muted': False, 'backlog': False, 'room_shared': False, OWNER_ONLY: True,
        }]
        # owner-only: the Socket.IO bridge strips the flag and sends to owners
        assert emits(room) == [('new_message', '/chat', {
            k: v for k, v in bus_events[0].items() if k != OWNER_ONLY})]

    def test_no_settings_row_is_hidden(self, room, db, bus_events):
        room.receive(room_post(ROOM_PREFIX, 'a1b2c3d4', 'x'))
        assert db.get_room(ROOM) is None
        assert bus_events[0][OWNER_ONLY] is True

    @pytest.mark.parametrize('viewers', ['read', 'post'])
    def test_shared_room_reaches_viewers(self, room, db, bus_events, viewers):
        db.save_room_settings(ROOM, viewers=viewers)
        room.receive(room_post(ROOM_PREFIX, 'a1b2c3d4', 'x'))
        # Socket.IO (2.x) keeps rooms owner-only; the v1 notify path and the
        # read model follow room_shared (R18 review L4)
        assert bus_events[0][OWNER_ONLY] is True and bus_events[0]['room_shared'] is True
        assert bus_events[0]['room'] is True
        assert emits(room)[0][2].get('room_shared') is True

    def test_shared_room_plain_dm_reaches_viewers(self, room, db, bus_events):
        # txt_type 0 from a room: e.g. its own replies; no author prefix
        db.save_room_settings(ROOM, viewers='read')
        event = room_post(ROOM_PREFIX, 'a1b2c3d4', 'plain')
        event.payload['txt_type'] = 0
        del event.payload['signature']
        room.receive(event)
        assert dm_rows(db)[0]['author_prefix'] is None
        assert (bus_events[0]['room_shared'], bus_events[0]['author_prefix']) == (True, None)

    def test_shared_room_cli_text_stays_owner_only(self, room, db, bus_events):
        db.save_room_settings(ROOM, viewers='post')
        event = room_post(ROOM_PREFIX, 'a1b2c3d4', '> ok')
        event.payload['txt_type'] = 1
        del event.payload['signature']
        room.receive(event)
        assert bus_events[0][OWNER_ONLY] is True and bus_events[0]['room_shared'] is False

    def test_author_name(self, room, db, bus_events):
        db.upsert_contact('a1b2c3d4' + '11' * 28, name='Alice', type=1, source='advert')
        room.receive(room_post(ROOM_PREFIX, 'a1b2c3d4', 'x', sender_timestamp=NOW - 10),
                     room_post(ROOM_PREFIX, ROOM[:8], 'sys', sender_timestamp=NOW - 9),
                     room_post(ROOM_PREFIX, '0badf00d', 'y', sender_timestamp=NOW - 8))
        assert [p['author'] for p in bus_events] == ['Alice', 'system', None]

    def test_muted_room(self, room, db, bus_events):
        db.save_room_settings(ROOM, muted=True)
        room.receive(room_post(ROOM_PREFIX, 'a1b2c3d4', 'x'))
        assert bus_events[0]['room_muted'] is True

    def test_backlog_after_a_login(self, room, db, bus_events):
        # The live session's server time wins over the saved one
        db.update_room_login(ROOM, NOW, 'read_write', NOW - 10_000)
        room.dm.repeaters.sessions[ROOM] = {'acl_permissions': 2, 'server_timestamp': NOW}
        room.receive(room_post(ROOM_PREFIX, 'a1b2c3d4', 'old', sender_timestamp=NOW - 61),
                     room_post(ROOM_PREFIX, 'a1b2c3d4', 'new', sender_timestamp=NOW - 60))
        assert [p['backlog'] for p in bus_events] == [True, False]
        assert room.dm.rooms.session_state(ROOM)['last_heard'] == NOW

    def test_backlog_from_the_saved_login(self, room, db, bus_events):
        db.update_room_login(ROOM, NOW, 'read_write', NOW)
        room.receive(room_post(ROOM_PREFIX, 'a1b2c3d4', 'old', sender_timestamp=NOW - 300))
        assert bus_events[0]['backlog'] is True

    def test_room_known_only_in_the_db(self, device, db, bus_events):
        db.upsert_contact(ROOM, name='Room', type=3, source='advert')
        db.save_room_settings(ROOM, viewers='read')
        device.receive(room_post(ROOM_PREFIX, 'a1b2c3d4', 'x'))
        assert bus_events[0]['room'] is True and bus_events[0]['room_shared'] is True

    def test_resent_burst_is_deduplicated(self, room, db, bus_events):
        # After a re-login the room pushes its backlog again: the same post
        # (same post time, same text) is stored once.
        posts = [room_post(ROOM_PREFIX, 'a1b2c3d4', f'post {i}', sender_timestamp=NOW - 100 + i)
                 for i in range(3)]
        room.receive(*posts)
        room.receive(*[room_post(ROOM_PREFIX, 'a1b2c3d4', f'post {i}',
                                 sender_timestamp=NOW - 100 + i, snr=1.0) for i in range(3)])
        assert [r['content'] for r in dm_rows(db)] == ['post 0', 'post 1', 'post 2']
        assert [p['id'] for p in bus_events] == [1, 2, 3]

    def test_signed_dm_from_a_chat_contact_is_unchanged(self, device, db, bus_events):
        # txt_type 2 from a plain contact keeps the 2.x payload (no room keys)
        key = 'b1' * 32
        device.mc.add(contact(key, name='Kosu', type=1))
        device.receive(room_post(key[:12], 'a1b2c3d4', 'signed'))
        assert dm_rows(db)[0]['author_prefix'] == 'a1b2c3d4'
        assert bus_events == [{
            'type': 'dm', 'contact_pubkey': key, 'sender': 'Kosu', 'content': 'signed',
            'timestamp': NOW, 'id': 1, 'txt_type': 2, OWNER_ONLY: True}]
