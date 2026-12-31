"""B19: a radio this server meets for the first time gets 2 bytes per hop in
place of 1, once. Known radios and the user's later choice stay."""
import pytest

from app.database import Database
from app.device_manager import NEW_RADIO_HASH_SIZE
from app.main import _migrate_db_to_pubkey
from app.storage.server_db import ServerDatabase
from tests.fakes import SELF_PUBKEY
from tests.test_api_v1_device import connect
from tests.v1_cases_device import SELF, Settings

from meshcore.events import Event, EventType

LOST = Event(EventType.ERROR, {'reason': 'no_event_received'})
REFUSED = Event(EventType.ERROR, {'error_code': 1})


@pytest.fixture
def radio(device):
    settings = Settings(device)
    settings.about['path_hash_mode'] = 0
    return settings


@pytest.fixture
def link(tmp_path, device, radio, monkeypatch):
    """link(): one connect of the radio to a server with an empty data directory."""
    device.dm.db = db = Database(tmp_path / 'data' / 'mc-webui.db')
    registry = ServerDatabase(tmp_path / 'server' / 'mc-server.db').radios
    device.dm.on_device_identity = lambda key: _migrate_db_to_pubkey(db, key, registry=registry)

    def run():
        connect(device, monkeypatch, dict(SELF))
        assert device.dm.is_connected
    run.db, run.registry = db, registry
    return run


def writes(device):
    return [c.args[0] for c in device.commands.calls if c.name == 'set_path_hash_mode']


def test_a_new_radio_gets_two_bytes(link, device, radio):
    link()
    assert writes(device) == [1] and radio.about['path_hash_mode'] == 1
    assert device.dm.path_hash_size == 2
    assert '"path_hash_mode": 1' in link.db.get_device_info()['device_info']
    assert link.db.get_setting_json(NEW_RADIO_HASH_SIZE) is None


def test_a_later_choice_of_one_byte_stays(link, device, radio):
    link()
    assert device.dm.set_param('path_hash_mode', '0')['success']
    link()
    assert writes(device) == [1, 0] and radio.about['path_hash_mode'] == 0


def test_a_radio_in_the_registry_is_left_alone(link, device):
    link.registry.register_seen(SELF_PUBKEY, 'mc_gone.db')
    link()
    assert writes(device) == []


def test_a_radio_whose_file_is_older_than_the_registry_is_left_alone(link, device):
    link.db.set_device_info(SELF_PUBKEY, 'MarWoj')
    link()
    assert writes(device) == []


def test_a_failed_choice_of_the_file_makes_no_radio_new(link, device):
    def fail(key):
        raise OSError('disk')
    device.dm.on_device_identity = fail
    link()
    assert writes(device) == []


@pytest.mark.parametrize('mode', [1, 2])
def test_a_wider_size_is_kept_and_settles_it(link, device, radio, mode):
    radio.about['path_hash_mode'] = mode
    link()
    radio.about['path_hash_mode'] = 0       # chosen since, with another app
    link()
    assert writes(device) == []


def test_old_firmware_is_not_asked(link, device, radio):
    radio.about['fw ver'] = 9
    del radio.about['path_hash_mode']
    link()
    assert writes(device) == [] and link.db.get_setting_json(NEW_RADIO_HASH_SIZE) is None


@pytest.mark.parametrize('command, tries', [('send_device_query', [1]), ('set_path_hash_mode', [1, 1])])
def test_without_an_answer_the_next_connect_tries_again(link, device, radio, command, tries):
    device.commands.reply(command, LOST)
    link()
    assert radio.about['path_hash_mode'] == 0
    assert link.db.get_setting_json(NEW_RADIO_HASH_SIZE) == SELF_PUBKEY
    link()
    assert writes(device) == tries and radio.about['path_hash_mode'] == 1
    link()
    assert writes(device) == tries


def test_a_refusal_is_not_tried_again(link, device, radio):
    device.commands.reply('set_path_hash_mode', REFUSED)
    link()
    link()
    assert writes(device) == [1] and device.dm.path_hash_size == 1


def test_a_choice_made_while_it_waits_stays(link, device, radio):
    device.commands.reply('send_device_query', LOST)
    link()
    assert device.dm.set_param('path_hash_mode', '0')['success']
    link()
    assert writes(device) == [0] and radio.about['path_hash_mode'] == 0


def test_the_mark_is_no_setting_for_clients(link, device):
    device.commands.reply('send_device_query', LOST)
    link()
    page = link.db.read_events(link.db.event_cursor().split('.')[0] + '.0')
    assert not [e for e in page.events if e['id'] == NEW_RADIO_HASH_SIZE]
