"""R18: room server rules (app/domain/rooms.py) and the login fields they read."""
import pytest

from app.domain import rooms
from tests.fakes import contact, login_success

ROOM = 'cd' * 32


class TestRoleFromLogin:
    @pytest.mark.parametrize('acl, role', [
        (3, 'admin'), (2, 'read_write'), (1, 'read_only'), (0, 'guest'),
        # upper bits are other ACL flags; only the low two are the role
        (0x83, 'admin'), (0x40, 'guest'), (0xFE, 'read_write')])
    def test_acl_permissions_wins(self, acl, role):
        # the legacy byte disagrees on purpose: acl_permissions decides
        assert rooms.role_from_login({'permissions': 1, 'acl_permissions': acl}) == role

    @pytest.mark.parametrize('legacy, role', [
        (1, 'admin'), (2, 'guest'), (0, 'read_write'), (None, 'read_write')])
    def test_legacy_byte_without_acl(self, legacy, role):
        assert rooms.role_from_login({'permissions': legacy}) == role

    def test_acl_none_falls_back(self):
        assert rooms.role_from_login({'permissions': 1, 'acl_permissions': None}) == 'admin'

    @pytest.mark.parametrize('payload', [None, {}, {'permissions': True},
                                         {'acl_permissions': '3'}])
    def test_garbage_is_read_write(self, payload):
        assert rooms.role_from_login(payload) == 'read_write'

    def test_reads_the_library_event_payload(self):
        assert rooms.role_from_login(login_success(ROOM[:12], 0, 1).payload) == 'read_only'
        assert rooms.role_from_login(
            login_success(ROOM[:12], 2, None, None).payload) == 'guest'


class TestCanPost:
    @pytest.mark.parametrize('role, allowed', [
        ('admin', True), ('read_write', True),
        # simple_room_server drops plain posts only for role 0 (no ACK)
        ('read_only', True), ('guest', False), (None, False), ('bogus', False)])
    def test_matrix(self, role, allowed):
        assert rooms.can_post(role) is allowed


def test_viewer_modes():
    assert rooms.VIEWER_MODES == ('hidden', 'read', 'post')
    assert rooms.DEFAULT_VIEWER_MODE == 'hidden'
    assert rooms.is_viewer_mode('read') and not rooms.is_viewer_mode('READ')
    assert not rooms.is_viewer_mode(None)


class TestLoginCarriesTheNewFields:
    @pytest.fixture
    def room(self, device):
        device.mc.add(contact(ROOM, 'Room', type=3))
        device.mc.wait_for_event = device.dispatcher.wait_for_event
        return device

    def answer(self, device, **kwargs):
        def on_wait(wait):
            prefix = wait.attribute_filters.get('pubkey_prefix')
            return login_success(prefix, **kwargs)
        device.dispatcher.on_wait = on_wait

    def test_new_firmware(self, room):
        self.answer(room, permissions=0, acl_permissions=1, server_timestamp=1763990000)
        assert room.dm.repeater_login('Room', 'x') == {
            'success': True, 'is_admin': False, 'permissions': 0, 'acl_permissions': 1,
            'server_timestamp': 1763990000, 'fw_ver_level': 1, 'name': 'Room'}
        assert room.dm.get_repeater_session(ROOM) == {
            'is_admin': False, 'permissions': 0, 'acl_permissions': 1,
            'server_timestamp': 1763990000, 'fw_ver_level': 1, 'logged_in_at': room.clock.now}

    def test_old_firmware_has_none(self, room):
        self.answer(room, permissions=1, acl_permissions=None, server_timestamp=None)
        result = room.dm.repeater_login('Room', 'x')
        assert result['is_admin'] is True
        assert result['acl_permissions'] is None and result['server_timestamp'] is None
        assert result['fw_ver_level'] is None
        assert rooms.role_from_login(result) == 'admin'
