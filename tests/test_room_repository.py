"""R18: room settings in the radio database (RoomRepository via the facade)."""
import sqlite3

import pytest

from app.storage.secretbox import LABEL_ROOM_PASSWORD, PREFIX, SecretBox

ROOM = 'e448c6c57203' + 'ab' * 26
KEY_A = b'A' * 32
SECRET = 'Sentinel-Room-Pw-4714'


def raw(db, sql, *args):
    with sqlite3.connect(db.db_path) as conn:
        return conn.execute(sql, args).fetchone()


@pytest.fixture
def log(db):
    published = []
    db.attach_event_sink(published.append)
    db.published = published
    return db


def room_events(db, since):
    return [(e['type'], e['kind'], e['id']) for e in db.read_events(since).events]


class TestSettings:
    def test_no_row_until_configured(self, db):
        assert db.get_rooms() == [] and db.get_room(ROOM) is None
        assert db.get_room_password(ROOM) is None

    def test_save_creates_with_defaults_then_updates_given_fields(self, db):
        assert db.save_room_settings(ROOM.upper(), viewers='read') is True
        room = db.get_room(ROOM)
        assert {k: room[k] for k in ('public_key', 'auto_login', 'viewers', 'muted',
                                     'has_password', 'last_login_at')} == {
            'public_key': ROOM, 'auto_login': False, 'viewers': 'read', 'muted': False,
            'has_password': False, 'last_login_at': None}
        assert isinstance(room['created_at'], int)
        assert db.save_room_settings(ROOM, auto_login=True, muted=True) is True
        room = db.get_room(ROOM)
        assert (room['auto_login'], room['viewers'], room['muted']) == (True, 'read', True)
        assert db.save_room_settings(ROOM, viewers='read') is False      # no change
        assert [r['public_key'] for r in db.get_rooms()] == [ROOM]

    @pytest.mark.parametrize('kwargs', [{'viewers': 'all'}, {'viewers': 'READ'}])
    def test_bad_viewer_mode(self, db, kwargs):
        with pytest.raises(ValueError):
            db.save_room_settings(ROOM, **kwargs)
        assert db.get_room(ROOM) is None

    @pytest.mark.parametrize('key', ['', None, 'ab' * 6, 'zz' * 32])
    def test_bad_key(self, db, key):
        with pytest.raises(ValueError):
            db.save_room_settings(key, muted=True)

    def test_login_is_recorded(self, db):
        assert db.update_room_login(ROOM, 1764000000, 'read_write', 1763999000) is True
        room = db.get_room(ROOM)
        assert (room['last_login_at'], room['last_login_role'], room['last_login_server_ts']) == (
            1764000000, 'read_write', 1763999000)
        db.update_room_login(ROOM, 1764000100, 'guest', None)
        assert db.get_room(ROOM)['last_login_server_ts'] is None


class TestPassword:
    def test_sealed_at_rest_and_never_in_rows(self, db):
        db.attach_secret_box(SecretBox(KEY_A))
        assert db.set_room_password(ROOM, SECRET) is True
        stored = raw(db, "SELECT password FROM rooms")[0]
        assert stored.startswith(PREFIX) and SECRET not in stored
        assert SecretBox(KEY_A).open(stored, LABEL_ROOM_PASSWORD) == SECRET
        assert db.get_room_password(ROOM) == SECRET
        assert db.get_room(ROOM)['has_password'] is True
        assert 'password' not in db.get_room(ROOM)
        assert SECRET not in str(db.get_rooms())

    @pytest.mark.parametrize('cleared', [None, ''])
    def test_forget(self, db, cleared):
        db.set_room_password(ROOM, SECRET)
        assert db.set_room_password(ROOM, cleared) is True
        assert raw(db, "SELECT password FROM rooms")[0] is None
        assert db.get_room_password(ROOM) is None and not db.get_room(ROOM)['has_password']
        assert db.set_room_password(ROOM, None) is False             # nothing to forget

    def test_saved_before_the_key_is_sealed_by_the_startup_pass(self, db):
        db.set_room_password(ROOM, SECRET)                             # no key yet: plain
        assert raw(db, "SELECT password FROM rooms")[0] == SECRET
        assert db.attach_secret_box(SecretBox(KEY_A))['sealed'] == 1
        assert raw(db, "SELECT password FROM rooms")[0].startswith(PREFIX)
        assert db.get_room_password(ROOM) == SECRET

    def test_other_instance_key_reads_empty(self, db):
        db.attach_secret_box(SecretBox(KEY_A))
        db.set_room_password(ROOM, SECRET)
        db.secrets.box = SecretBox(b'B' * 32)
        assert db.get_room_password(ROOM) == ''
        assert db.seal_stored_secrets()['unreadable'] == 1


class TestEvents:
    def test_each_write_is_one_coalesced_room_changed(self, log):
        start = log.event_cursor()
        log.save_room_settings(ROOM, viewers='post')
        log.set_room_password(ROOM, SECRET)
        log.update_room_login(ROOM, 1764000000, 'admin', 1764000000)
        assert room_events(log, start) == [('room.changed', 'room', ROOM)]   # coalesced
        assert len(log.published) == 3
        assert SECRET not in str(log.read_events(start).events) + str(log.published)

    def test_no_change_no_event(self, log):
        log.save_room_settings(ROOM, muted=True)
        start = log.event_cursor()
        log.save_room_settings(ROOM, muted=True)
        log.set_room_password(ROOM, None)
        assert log.read_events(start).events == []

    def test_hidden_from_viewers(self):
        from app.services.sync import visible_to
        assert visible_to('owner', 'room.changed')
        assert not visible_to('viewer', 'room.changed')
