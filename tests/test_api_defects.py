"""
Route tests for defects found by the v3 backend audit.

Each test drives the real /api blueprint on a bare Flask app, with a real
Database on a temp file and a real DeviceManager whose firmware is a fake.

Run: python -m pytest tests/test_api_defects.py -v
"""

import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip('meshcore', reason='app.device_manager needs the meshcore lib')

from flask import Flask  # noqa: E402
from meshcore.events import Event, EventType  # noqa: E402

from app.database import Database  # noqa: E402
from app.device_manager import DeviceManager  # noqa: E402
from app.routes import api as api_module  # noqa: E402

SECRET = '5c' * 16
OK = Event(EventType.OK, {})
LOST = Event(EventType.ERROR, {'reason': 'no_event_received'})
REFUSED = Event(EventType.ERROR, {'error_code': 2, 'code_string': 'ERR_CODE_NOT_FOUND'})


class FakeFirmware:
    """Records every command and answers it with the scripted reply (OK by default)."""

    def __init__(self):
        self.replies = {}       # command name -> event
        self.calls = []         # (name, args)

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)

        def command(*args, **kwargs):
            return (name, args)
        return command

    def run(self, command):
        name, args = command
        self.calls.append((name, args))
        return self.replies.get(name, OK)

    def called(self, name):
        return [args for n, args in self.calls if n == name]


@pytest.fixture
def db():
    with tempfile.TemporaryDirectory() as tmp:
        yield Database(Path(tmp) / 'test.db')


@pytest.fixture
def firmware():
    return FakeFirmware()


@pytest.fixture
def dm(db, firmware):
    manager = DeviceManager(config=SimpleNamespace(MC_DEVICE_NAME='auto'), db=db)
    manager.mc = SimpleNamespace(commands=firmware, contacts={})
    manager._connected = True
    manager._device_name = 'MarWoj'
    manager.execute = lambda command, timeout=None: firmware.run(command)
    return manager


@pytest.fixture
def client(db, dm):
    app = Flask(__name__)
    app.register_blueprint(api_module.api_bp)
    app.db = db
    app.device_manager = dm
    api_module.invalidate_channels_cache()
    api_module.invalidate_contacts_cache()
    with app.test_client() as test_client:
        yield test_client


def channel_history(db, idx):
    return [m['content'] for m in db.get_channel_messages(channel_idx=idx)]


# ================================================================
# D1: channel delete
# ================================================================

class TestDeleteChannel:
    def test_public_channel_is_refused_and_keeps_its_history(self, client, db, firmware):
        """Regression: the history was wiped first and the refusal came after."""
        db.upsert_channel(0, 'Public', None)
        db.insert_channel_message(channel_idx=0, sender='Kosu', content='hello', timestamp=1)

        response = client.delete('/api/channels/0')

        assert response.status_code == 400
        assert channel_history(db, 0) == ['hello']
        assert firmware.calls == []

    @pytest.mark.parametrize('reply', [REFUSED, LOST])
    def test_history_survives_when_the_device_does_not_remove_the_channel(
            self, client, db, firmware, reply):
        db.upsert_channel(3, '#test', SECRET)
        db.insert_channel_message(channel_idx=3, sender='Kosu', content='keep me', timestamp=1)
        firmware.replies['set_channel'] = reply

        response = client.delete('/api/channels/3')

        assert response.status_code == 500
        assert response.get_json()['success'] is False
        assert channel_history(db, 3) == ['keep me']
        assert [ch['idx'] for ch in db.get_channels()] == [3]

    def test_removed_channel_takes_its_history_with_it(self, client, db, firmware):
        db.upsert_channel(3, '#test', SECRET)
        db.insert_channel_message(channel_idx=3, sender='Kosu', content='bye', timestamp=1)
        db.insert_channel_message(channel_idx=4, sender='Kosu', content='other', timestamp=1)

        response = client.delete('/api/channels/3')

        assert response.status_code == 200
        assert firmware.called('set_channel') == [(3, '', None)]
        assert channel_history(db, 3) == []
        assert channel_history(db, 4) == ['other']
        assert db.get_channels() == []


# ================================================================
# Repeater routes (D7, D8)
# ================================================================

REPEATER = 'c3' * 32


@pytest.fixture
def repeater(db, dm):
    """A saved repeater with an admin session; records the CLI text sent to it."""
    db.add_repeater(REPEATER)
    dm.mc.contacts = {REPEATER: {'public_key': REPEATER, 'adv_name': 'Hilltop RPT', 'type': 2}}
    dm.mc.contacts_dirty = False
    dm._repeater_sessions[REPEATER] = {'is_admin': True}
    sent = []

    def repeater_cmd_wait(name_or_key, cmd, timeout=45.0):
        sent.append(cmd)
        return {'success': True, 'reply': 'OK', 'elapsed_ms': 1}

    dm.repeater_cmd_wait = repeater_cmd_wait
    return sent


class TestRepeaterPowerOff:
    def power_off(self, client, confirm_name=None):
        body = {'action': 'poweroff'}
        if confirm_name is not None:
            body['confirm_name'] = confirm_name
        return client.post(f'/api/repeaters/{REPEATER}/action', json=body)

    def test_typing_the_repeater_name_powers_it_off(self, client, repeater):
        """Regression: the name was read from a column the repeaters table
        does not have, so every attempt was refused."""
        response = self.power_off(client, 'hilltop rpt ')

        assert response.status_code == 200
        assert repeater == ['poweroff']

    @pytest.mark.parametrize('typed', [None, '', 'Hilltop', 'Other RPT'])
    def test_wrong_or_missing_name_sends_nothing(self, client, repeater, typed):
        response = self.power_off(client, typed)

        assert response.status_code == 400
        assert repeater == []

    def test_repeater_without_a_name_cannot_be_powered_off(self, client, repeater, dm):
        dm.mc.contacts = {}

        response = self.power_off(client, '')

        assert response.status_code == 400
        assert repeater == []

    def test_other_actions_need_no_name(self, client, repeater):
        response = client.post(f'/api/repeaters/{REPEATER}/action', json={'action': 'flood_advert'})

        assert response.status_code == 200
        assert repeater == ['advert']


class TestNeighboursRemove:
    def remove(self, client, body):
        return client.post(f'/api/repeaters/{REPEATER}/neighbours/remove', json=body)

    @pytest.mark.parametrize('body', [{}, {'prefix': ''}, {'prefix': '  '}, {'prefix': None},
                                      {'all': 'yes'}, {'all': False}])
    def test_empty_prefix_is_refused(self, client, repeater, body):
        """Regression: an empty prefix went out as 'neighbor.remove ', which
        the firmware reads as "every neighbour"."""
        response = self.remove(client, body)

        assert response.status_code == 400
        assert repeater == []

    def test_prefix_removes_the_matching_neighbour(self, client, repeater):
        response = self.remove(client, {'prefix': 'a1b2c3d4'})

        assert response.status_code == 200
        assert response.get_json()['removed_all'] is False
        assert repeater == ['neighbor.remove a1b2c3d4']

    def test_remove_all_has_to_be_asked_for_explicitly(self, client, repeater):
        response = self.remove(client, {'all': True})

        assert response.status_code == 200
        assert response.get_json()['removed_all'] is True
        assert repeater == ['neighbor.remove ']

    @pytest.mark.parametrize('body', [{'prefix': 'a1b'}, {'prefix': 'zz'}, {'prefix': 12},
                                      {'prefix': 'a1b2', 'all': True}])
    def test_malformed_requests_are_refused(self, client, repeater, body):
        response = self.remove(client, body)

        assert response.status_code == 400
        assert repeater == []


# ================================================================
# D9: device coordinates
# ================================================================

class TestDeviceConfigCoordinates:
    @pytest.fixture(autouse=True)
    def position(self, firmware):
        # set_param drops its cached self_info and asks the device again
        firmware.replies['send_appstart'] = Event(EventType.SELF_INFO, {
            'public_key': 'd4' * 32, 'name': 'MarWoj', 'adv_lat': 50.06, 'adv_lon': 19.94})

    def test_lat_only_keeps_the_longitude(self, client, firmware):
        """Regression: the missing coordinate was sent as 0."""
        response = client.post('/api/device/config', json={'lat': 51.5})

        assert response.status_code == 200
        assert firmware.called('set_coords') == [(51.5, 19.94)]

    def test_lon_only_keeps_the_latitude(self, client, firmware):
        response = client.post('/api/device/config', json={'lon': 21.0})

        assert response.status_code == 200
        assert firmware.called('set_coords') == [(50.06, 21.0)]

    def test_both_coordinates_are_sent_as_given(self, client, firmware):
        response = client.post('/api/device/config', json={'lat': 0, 'lon': 0})

        assert response.status_code == 200
        assert firmware.called('set_coords') == [(0.0, 0.0)]

    def test_position_is_left_alone_when_the_other_coordinate_cannot_be_read(
            self, client, firmware):
        firmware.replies['send_appstart'] = LOST

        response = client.post('/api/device/config', json={'lat': 51.5})

        assert response.status_code == 500
        assert 'longitude' in response.get_json()['error']
        assert firmware.called('set_coords') == []

    def test_no_coordinates_sends_no_position(self, client, firmware):
        client.post('/api/device/config', json={'advert_loc_policy': True})

        assert firmware.called('set_coords') == []


# ================================================================
# D10: contact cleanup
# ================================================================

class TestContactCleanup:
    def test_duplicate_names_delete_only_the_matched_contact(self, client, db, dm, firmware):
        """Regression: cleanup deleted by display name, so with two contacts
        called the same the first one found went, whichever was meant."""
        keep, drop = 'aa' * 32, 'bb' * 32
        db.upsert_contact(keep, name='Node', type=1, source='device')
        db.upsert_contact(drop, name='Node', type=2, source='device')
        dm.mc.contacts = {
            keep: {'public_key': keep, 'adv_name': 'Node', 'type': 1, 'last_advert': 1},
            drop: {'public_key': drop, 'adv_name': 'Node', 'type': 2, 'last_advert': 1},
        }
        dm.mc.contacts_dirty = False

        response = client.post('/api/contacts/cleanup', json={'types': [2]})

        assert response.get_json()['deleted_count'] == 1
        assert firmware.called('remove_contact') == [(drop,)]
        assert list(dm.mc.contacts) == [keep]


# ================================================================
# Saved repeater passwords (audit 10.7 item 3)
# ================================================================

class TestSavedRepeaterPassword:
    @pytest.fixture
    def logins(self, db, dm, repeater):
        """Passwords the app tried to log in with."""
        db.set_repeater_password(REPEATER, 's3cret')
        tried = []

        def repeater_login(name_or_key, password):
            tried.append(password)
            return {'success': True, 'is_admin': True, 'permissions': 3}

        dm.repeater_login = repeater_login
        return tried

    def test_no_route_returns_the_saved_password(self, client, logins):
        response = client.get(f'/api/repeaters/{REPEATER}/password')

        assert response.status_code == 404
        assert b's3cret' not in response.data

    def test_repeater_listing_says_only_that_a_password_is_saved(self, client, logins):
        one = client.get(f'/api/repeaters/{REPEATER}')
        listing = client.get('/api/repeaters')

        assert one.get_json()['repeater']['password_set'] is True
        assert b's3cret' not in one.data
        assert b's3cret' not in listing.data

    def test_login_without_a_password_uses_the_saved_one(self, client, logins):
        """What the retry prompt relies on now that it cannot prefill."""
        response = client.post(f'/api/repeaters/{REPEATER}/login', json={})

        assert response.status_code == 200
        assert logins == ['s3cret']
        assert b's3cret' not in response.data

    def test_typed_password_wins_over_the_saved_one(self, client, logins, db):
        client.post(f'/api/repeaters/{REPEATER}/login', json={'password': 'n3w', 'save': True})

        assert logins == ['n3w']
        assert db.get_repeater(REPEATER)['password'] == 'n3w'

    def test_an_empty_password_is_a_blank_guest_login(self, client, logins, db):
        """T18: a repeater with default settings lets a guest in with no password."""
        response = client.post(f'/api/repeaters/{REPEATER}/login',
                               json={'password': '', 'save': True})

        assert response.status_code == 200 and response.get_json()['role'] in ('admin', 'guest')
        assert logins == ['']
        assert db.get_repeater(REPEATER)['password'] == 's3cret', 'a blank one is never saved'


# ================================================================
# GET /api/advertisements (was a 500 whenever an advert existed)
# ================================================================

class TestAdvertisements:
    KEY = 'ab' * 32
    OTHER = 'cd' * 32

    def test_adverts_carry_the_contact_name_or_their_own(self, client, db):
        db.upsert_contact(self.KEY, name='Kosu Now', source='advert')
        db.insert_advertisement(self.KEY, 'Kosu Then', timestamp=100)
        db.insert_advertisement(self.OTHER, 'Stranger', timestamp=200)

        response = client.get('/api/advertisements')

        assert response.status_code == 200
        body = response.get_json()
        assert body['count'] == 2
        assert [(a['public_key'], a['name'], a['contact_name'])
                for a in body['advertisements']] == [
            (self.OTHER, 'Stranger', 'Stranger'),
            (self.KEY, 'Kosu Then', 'Kosu Now'),
        ]

    def test_filter_by_public_key(self, client, db):
        db.insert_advertisement(self.KEY, 'Kosu', timestamp=100)
        db.insert_advertisement(self.OTHER, 'Stranger', timestamp=200)

        body = client.get(f'/api/advertisements?pubkey={self.KEY.upper()}').get_json()

        assert [a['public_key'] for a in body['advertisements']] == [self.KEY]
