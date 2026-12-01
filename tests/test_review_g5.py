"""Fixes from the review of the channel and device areas of /api/v1 (G2, G5)."""

import threading
import time

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.services import channels as channel_rules  # noqa: E402
from app.services import device as device_rules  # noqa: E402
from app.services.device_admin import DeviceAdmin  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402
from tests.fakes import LOST, OK, REFUSED, SELF_PUBKEY, contact  # noqa: E402
from tests.v1_cases_device import fill  # noqa: E402

V1 = '/api/v1'
OTHER = 'cd' * 32
RADIO = {'freq': 869.5, 'bw': 125, 'sf': 9, 'cr': 6}


@pytest.fixture
def radio(device, db):
    return fill(db, device)


@pytest.fixture
def api(make_app, device, radio):
    return signed_in_client(make_app(manager=device.dm))


def configure(api, **params):
    r = api.post(f'{V1}/operations', json={'kind': 'device.configure', 'params': params})
    op = r.get_json()['operation']
    assert op['state'] == 'succeeded', op
    return {n: f.get('error') or f['status'] for n, f in op['result']['fields'].items()}


# -- (1) a name belongs to its radio --------------------------------------------------------

def test_a_rename_never_writes_the_row_of_another_radio(device, db, radio):
    """The file was switched between the answer and the write."""
    db.set_device_info(OTHER, 'Theirs')
    device.dm._adopt_renamed('Mine', dict(radio.info, name='Mine'), SELF_PUBKEY)
    row = db.get_device_info()
    assert (row['public_key'], row['name']) == (OTHER, 'Theirs')


def test_a_rename_never_names_another_radio(device, db, radio):
    device.dm._set_device_name('Theirs')
    device.dm.device.radio_key = OTHER
    assert not device.dm._adopt_renamed('Mine', {}, SELF_PUBKEY)
    assert device.dm.device_name == 'Theirs'


def test_the_2x_rename_checks_whose_answer_it_is(device, db, radio):
    def swapped(call):
        device.dm.device.radio_key = OTHER
        device.dm._set_device_name('Theirs')
        device.commands.default('send_appstart', LOST)
        return OK
    device.commands.default('set_name', swapped)
    result = device.dm.set_param('name', 'Mine')
    assert result['success'] is False and device.dm.device_name == 'Theirs'
    assert db.get_device_info()['name'] == 'MarWoj'


def test_a_rename_still_works(api, device, db, radio):
    assert device.dm.set_param('name', 'New')['success']
    assert device.dm.device_name == 'New' and db.get_device_info()['name'] == 'New'
    assert configure(api, name='Newer') == {'name': 'applied'}
    assert device.dm.device_name == 'Newer' and db.get_device_info()['name'] == 'Newer'


# -- (2), (3) radio parameters and client repeat ----------------------------------------------

@pytest.mark.parametrize('reply, error', [(REFUSED, 'radio_rejected'), (LOST, 'radio_timeout'),
                                          (OK, 'radio_timeout')])
def test_unknown_repeat_sends_nothing(api, device, reply, error):
    device.commands.default('send_device_query', reply)
    assert configure(api, radio=RADIO) == {'radio': error}
    assert device.commands.called('set_radio') == []
    assert len(device.commands.called('send_device_query')) == 2


def test_one_lost_answer_is_asked_again(api, device, radio):
    radio.about['repeat'] = True
    device.commands.reply('send_device_query', LOST)
    assert configure(api, radio=RADIO) == {'radio': 'applied'}
    assert device.commands.called('set_radio')[0].kwargs == {'repeat': 1}


def test_firmware_without_client_repeat(api, device, radio):
    del radio.about['repeat']
    assert configure(api, radio=RADIO) == {'radio': 'applied'}
    assert device.commands.called('set_radio')[0].kwargs == {}


@pytest.mark.parametrize('had, asked, kwargs, has', [
    (True, None, {'repeat': 1}, True), (True, False, {}, False), (True, True, {'repeat': 1}, True),
    (False, True, {'repeat': 1}, True), (False, False, {}, False), (False, None, {}, False)])
def test_repeat_can_be_turned_off_and_on(api, device, radio, had, asked, kwargs, has):
    radio.about['repeat'] = had
    params = dict(RADIO) if asked is None else dict(RADIO, repeat=asked)
    assert configure(api, radio=params) == {'radio': 'applied'}
    assert device.commands.called('set_radio')[0].kwargs == kwargs
    assert radio.about['repeat'] is has and radio.info['radio_sf'] == 9


def test_a_repeat_the_radio_did_not_take(api, device, radio):
    def keeps(call):
        out = radio._set_radio(call)
        radio.about['repeat'] = True
        return out
    device.commands.default('set_radio', keeps)
    assert configure(api, radio=dict(RADIO, repeat=False)) == {'radio': 'not_stored'}


@pytest.mark.parametrize('bad', [1, 'false', None])
def test_repeat_is_a_boolean(api, device, bad):
    r = api.post(f'{V1}/operations', json={'kind': 'device.configure',
                                           'params': {'radio': dict(RADIO, repeat=bad)}})
    assert r.status_code == 400 and device.commands.calls == []


# -- (4) one change of the parameter block at a time --------------------------------------------

def test_every_writer_of_the_parameters_waits_for_the_lock(api, device):
    dm = device.dm
    device.commands.default('get_autoadd_config', Event(EventType.AUTOADD_CONFIG, {'config': 0}))
    writers = [lambda p=p: dm.set_param(p, '1') for p in (
        'telemetry_mode_base', 'telemetry_mode_loc', 'telemetry_mode_env', 'advert_loc_policy',
        'manual_add_contacts', 'multi_acks')]
    writers += [lambda: dm.contacts.set_manual_add(True),
                lambda: dm.contacts.set_auto_add_policy(manual=True),
                lambda: dm.device_admin.set_manual_approval(False),
                lambda: dm.device_admin.configure({'multi_acks': True})]
    writes = ('set_telemetry', 'set_advert_loc', 'set_manual', 'set_multi', 'set_other')

    def sent():
        return [n for n in device.commands.names() if n.startswith(writes)]
    for write in writers:
        before = len(sent())
        with dm._send_lock:
            t = threading.Thread(target=write, daemon=True)
            t.start()
            time.sleep(0.05)
            assert len(sent()) == before
        t.join(10)
        assert not t.is_alive() and len(sent()) == before + 1


# -- (5) an answer about another slot is none ----------------------------------------------------

def info(idx, name, key='aa' * 16):
    return Event(EventType.CHANNEL_INFO, {
        'channel_idx': idx, 'channel_name': name, 'channel_secret': bytes.fromhex(key)})


def test_get_channel_info_wants_its_slot(device):
    device.commands.reply('get_channel', info(2, '#other'), info(3, '#mine'),
                          Event(EventType.CHANNEL_INFO, {'channel_name': '', 'channel_secret': b''}))
    assert device.dm.get_channel_info(3) is None
    assert device.dm.get_channel_info(3)['name'] == '#mine'
    assert device.dm.get_channel_info(3) is None


def test_2x_join_does_not_take_a_slot_it_could_not_read(api, device, db):
    db.upsert_channel(0, 'Public', 'bb' * 16)
    device.dm._max_channels = 3
    device.commands.default('get_channel', lambda c: info(c.args[0] - 1, '', '00' * 16))
    r = api.post('/api/channels/join', json={'name': '#new', 'key': 'cc' * 16})
    assert r.status_code == 400 and device.commands.called('set_channel') == []


def test_the_scan_neither_stores_nor_removes_by_a_wrong_answer(device, db):
    db.upsert_channel(1, '#one', 'aa' * 16)
    db.upsert_channel(2, '#two', 'bb' * 16)
    device.dm._max_channels = 3

    def late(call):         # every answer is the one before; asked again it is right
        idx = call.args[0]
        asked = len([c for c in device.commands.called('get_channel') if c.args[0] == idx])
        names = {0: ('Public', 'dd' * 16), 1: ('#one', 'aa' * 16), 2: ('#two', 'bb' * 16)}
        if idx and asked < 2:
            return info(idx - 1, '', '00' * 16)
        return info(idx, *names[idx])
    device.commands.default('get_channel', late)
    device.loop.run(device.dm._load_channel_secrets())
    assert {c['idx']: c['name'] for c in db.get_channels()} == {
        0: 'Public', 1: '#one', 2: '#two'}
    device.commands.default('get_channel', lambda c: info(c.args[0] + 1, '', '00' * 16))
    device.loop.run(device.dm._load_channel_secrets())
    assert len(db.get_channels()) == 3


# -- (6) 'starting' is the channel scan only -----------------------------------------------------

def test_starting_has_its_own_code_and_lasts_for_the_scan(api, device, db, monkeypatch):
    monkeypatch.setattr(channel_rules, 'SCAN_WAIT', 0.05)
    device.dm.messaging.scanning = True
    r = api.post(f'{V1}/channels', json={'name': '#waw'})
    assert (r.status_code, r.get_json()['error']['code']) == (503, 'starting')
    assert r.headers['Retry-After'] and device.commands.calls == []
    device.dm.messaging.scanning = False
    assert not device.dm.messaging.scanning


def test_a_write_waits_for_the_end_of_the_scan(api, device, db):
    table = {}

    def write(call):
        table[call.args[0]] = call.args[1:]
        return OK

    def read(call):
        name, key = table.get(call.args[0], ('', bytes(16)))
        return info(call.args[0], name, key.hex())
    device.commands.default('set_channel', write)
    device.commands.default('get_channel', read)
    device.dm.messaging.scanning = True
    threading.Timer(0.2, lambda: setattr(device.dm.messaging, 'scanning', False)).start()
    r = api.post(f'{V1}/channels', json={'name': '#waw'})
    assert r.status_code == 201, r.get_json()


def test_the_contact_list_does_not_block_channel_writes(device, db, monkeypatch):
    """scanning is on during the scan, not from the connect on."""
    seen = []
    real = device.dm.messaging._scan_channels

    async def scan():
        seen.append(device.dm.messaging.scanning)
        await real()
    monkeypatch.setattr(device.dm.messaging, '_scan_channels', scan)
    import inspect
    assert 'scanning = True' not in inspect.getsource(type(device.dm)._connect)
    device.loop.run(device.dm._load_channel_secrets())
    assert seen == [True] and not device.dm.messaging.scanning


# -- (7) the contact list is not cut off ---------------------------------------------------------

@pytest.fixture
def downloading(device, monkeypatch):
    monkeypatch.setattr(device_rules, 'DOWNLOAD_WAIT', 0.2)
    device.dm.device.download.hold(True)
    yield
    device.dm.device.download.hold(False)


def test_configure_during_the_download(api, device, db, radio, downloading):
    assert configure(api, tx_power=10, telemetry={'base': 'nobody'}, name='New', lat=10) == {
        'tx_power': 'applied', 'telemetry': 'applied', 'name': 'applied', 'lat': 'applied'}
    assert device.commands.called('send_appstart') == []
    d = api.get(f'{V1}/device').get_json()['device']
    assert (d['tx_power'], d['telemetry']['base'], d['name'], d['lat'], d['lon']) == (
        10, 'nobody', 'New', 10.0, 21.0)
    sent = device.commands.called('set_other_params_from_infos')[0].args[0]
    assert sent['telemetry_mode_env'] == 2 and sent['manual_add_contacts'] is True


def test_two_changes_during_the_download_do_not_undo_each_other(api, device, radio, downloading):
    configure(api, telemetry={'base': 'nobody'})
    configure(api, multi_acks=True)
    assert (radio.info['telemetry_mode_base'], radio.info['multi_acks']) == (0, 1)
    device.dm.set_param('tx', '10')
    device.dm._self_info = None                     # only the stored row is left
    configure(api, advert_location='none')
    assert (radio.info['telemetry_mode_base'], radio.info['multi_acks'],
            radio.info['adv_loc_policy']) == (0, 1, 0)


def test_2x_settings_and_the_refresh_during_the_download(api, device, db, radio, downloading):
    assert device.dm.set_param('tx', '10')['success']
    assert device.dm.set_param('name', 'New')['success']
    assert device.commands.called('send_appstart') == []
    assert device.dm.get_device_info()['tx_power'] == 10
    assert device.commands.called('send_appstart') == []
    d = api.get(f'{V1}/device').get_json()['device']
    assert (d['tx_power'], d['name']) == (10, 'New')


def test_manual_approval_during_the_download(api, device, db, radio, downloading):
    r = api.patch(f'{V1}/settings', json={'contacts': {'manual_approval': False}})
    assert r.status_code == 200 and device.commands.called('send_appstart') == []
    assert radio.info['manual_add_contacts'] is False
    assert api.get(f'{V1}/device').get_json()['device']['manual_add'] is False


def test_a_short_wait_is_enough_for_its_end(api, device, radio):
    device.dm.device.download.hold(True)
    threading.Timer(0.2, lambda: device.dm.device.download.hold(False)).start()
    assert configure(api, tx_power=10) == {'tx_power': 'applied'}
    assert device.commands.called('send_appstart')


def test_the_events_of_a_list_open_and_close_it(device, monkeypatch):
    download = device.dm.device.download
    assert not download.running
    device.receive(Event(EventType.NEXT_CONTACT, contact('c1' * 32)))
    assert download.running
    device.receive(Event(EventType.CONTACTS, {}))
    assert not download.running
    device.receive(Event(EventType.NEXT_CONTACT, contact('c1' * 32)))
    monkeypatch.setattr(device_rules, 'DOWNLOAD_QUIET', 0.0)    # a single contact: no end follows
    assert not download.running and download.over(0)


def test_the_first_download_is_held_whole(device, monkeypatch):
    seen = []

    async def ensure(follow=False):
        seen.append(device.dm.device.download.running)
        await device.dm._on_contacts_list(Event(EventType.CONTACTS, {}))
        seen.append(device.dm.device.download.running)
        device.mc.contacts = {'c1' * 32: contact('c1' * 32)}
    monkeypatch.setattr(device.mc, 'ensure_contacts', ensure)
    device.loop.run(device.dm._load_initial_contacts())
    assert seen == [True, True] and not device.dm.device.download.running


# -- (8) an early ACK of a retry whose radio is gone -----------------------------------------------

def test_an_early_ack_after_a_swap_leaves_the_retry_to_the_sweep(device, db):
    direct = device.dm.direct
    home = direct._home(device.mc)
    direct._homes[7] = home

    async def other(*a, **k):
        return 'other'
    direct.confirm = other
    started = []
    device.loop.run(direct._confirm_or_retry('a1', {}, 7, home, lambda: started.append(1)))
    assert 7 in direct._abandoned[home.db_path] and 7 not in direct._homes and started == []


# -- (9) the 2.x join says what is wrong -----------------------------------------------------------

@pytest.mark.parametrize('reply, text', [
    (LOST, 'Could not read the channel slots of the device'),
    (lambda c: info(c.args[0], f'#n{c.args[0]}', f'{c.args[0]:02x}' * 16),
     'No free channel slots available (max 40 channels)')])
def test_2x_join_tells_unreadable_from_full(api, device, db, reply, text):
    device.dm._max_channels = 3
    device.commands.default('get_channel', reply)
    r = api.post('/api/channels/join', json={'name': '#new', 'key': 'cc' * 16})
    assert (r.status_code, r.get_json()['error']) == (400, text)
    assert device.commands.called('set_channel') == []


def test_the_v1_admin_is_what_the_manager_uses(device):
    assert isinstance(device.dm.device_admin, DeviceAdmin)
