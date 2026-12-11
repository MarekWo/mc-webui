"""G5, J5: the own device in /api/v1."""

import threading

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.domain import device as rules  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402
from tests.fakes import LOST, OK, REFUSED, SELF_PUBKEY, contact  # noqa: E402
from tests.v1_cases_device import SELF, fill  # noqa: E402

V1 = '/api/v1'
OTHER_RADIO = 'cd' * 32


@pytest.fixture
def radio(device, db):
    return fill(db, device)


@pytest.fixture
def api(make_app, device, radio):
    app = make_app(manager=device.dm)
    client = signed_in_client(app)
    client.mc_app = app
    return client


def get(api):
    r = api.get(f'{V1}/device')
    assert r.status_code == 200
    return r.get_json()['device']


def run(api, kind, status=200, headers=None, **params):
    r = api.post(f'{V1}/operations', json={'kind': kind, 'params': params}, headers=headers)
    assert r.status_code == status, r.get_json()
    return r.get_json()['operation'] if status < 300 else r.get_json()['error']


def configure(api, **params):
    op = run(api, 'device.configure', **params)
    assert op['state'] == 'succeeded', op
    return op['result']


def statuses(result):
    return {n: f.get('error') or f['status'] for n, f in result['fields'].items()}


def events(db, since):
    return [(e['type'], e['id']) for e in db.read_events(since).events
            if e['type'] != 'operation.finished']


CHANGED = [('device.changed', 'self')]


# -- the limits --------------------------------------------------------------------------

def test_what_fits_in_a_channel_message():
    assert rules.channel_text_max('MarWoj') == 160 - len('MarWoj: ')
    assert rules.channel_text_max('ż' * 15) == 160 - 32
    assert rules.channel_text_max('x' * 31) == 127
    assert rules.channel_text_max(None) is None and rules.channel_text_max('') is None
    # Four bytes of transport codes more, and the longest path still fits
    assert rules.channel_text_max('MarWoj', scoped=True) == rules.channel_text_max('MarWoj')


def test_the_firmware_agrees_about_the_longest_text():
    """createGroupDatagram: channel hash, MAC, the text block padded to 16."""
    plain = 5 + 160
    payload = 1 + 2 + -(-plain // 16) * 16
    assert payload <= rules.MAX_PACKET_PAYLOAD
    assert 1 + 4 + 1 + rules.MAX_PATH_SIZE + payload <= rules.MAX_TRANS_UNIT


def test_every_attempt_of_a_dm_fits():
    assert rules.dm_text_max() == 158


# -- GET /device -----------------------------------------------------------------------------

def test_details(api, db, device):
    device.mc.add(contact('c1' * 32, 'Kosu'))
    db.upsert_channel(0, 'Public', 'aa' * 16)
    d = get(api)
    assert (d['model'], d['firmware'], d['hash_size']) == (
        'Heltec V3', {'version': 'v1.18.0', 'code': 14}, 2)
    assert d['limits'] == {'contacts_max': 350, 'contacts_used': 1, 'channels_max': 40,
                           'channels_used': 1, 'text_max_bytes': 200,
                           'channel_text_max': 152, 'dm_text_max': 158}
    assert d['advert_location'] == 'share' and d['multi_acks'] is False and d['manual_add'] is True
    assert d['telemetry'] == {'base': 'contacts', 'location': 'nobody', 'environment': 'everyone'}
    assert device.commands.calls == []


def test_without_a_radio_the_stored_row_answers(make_app, db):
    db.set_device_info(SELF_PUBKEY, 'MarWoj')
    db.update_device_info(SELF_PUBKEY, device_info={'model': 'X', 'path_hash_mode': 0})
    db.upsert_contact('c1' * 32, 'Kosu', source='device')
    db.upsert_contact('c2' * 32, 'Cached')
    d = get(signed_in_client(make_app()))
    assert (d['model'], d['hash_size'], d['limits']['contacts_used']) == ('X', 1, 1)
    assert d['limits']['contacts_max'] is None and d['telemetry'] is None


def test_nothing_known(make_app):
    d = get(signed_in_client(make_app()))
    assert d['limits']['contacts_used'] is None and d['limits']['channel_text_max'] is None
    assert d['firmware'] == {'version': None, 'code': None} and d['hash_size'] is None


def test_the_pin_is_kept_nowhere(api, db, device, radio):
    assert device.dm.query_device()['data']['ble_pin'] == 123456         # 2.x `ver`
    configure(api, hash_size=1)
    assert '123456' not in str(db.get_device_info())


def test_viewers(make_app, device, db, radio):
    app = make_app(manager=device.dm, auth='on')
    app.auth.reset_password('owner password 1')
    viewer = app.test_client()
    viewer.environ_base['HTTP_X_MC_TOKEN'] = app.auth.pair_with_password(
        'owner password 1', 'phone', role='viewer')['token']
    d = viewer.get(f'{V1}/device').get_json()['device']
    for key in ('lat', 'lon', 'advert_location', 'telemetry', 'multi_acks', 'manual_add'):
        assert d[key] is None, key
    assert d['model'] == 'Heltec V3' and d['limits']['contacts_max'] == 350
    assert viewer.get(f'{V1}/device/stats').status_code == 200
    for kind in ('device.stats', 'device.configure', 'device.advert', 'device.reboot',
                 'device.time', 'device.sync_clock'):
        assert viewer.post(f'{V1}/operations', json={'kind': kind}).status_code == 403
    assert device.commands.calls == []


# -- J5: every change reaches the stored row -----------------------------------------------------

@pytest.mark.parametrize('param,value,field,want', [
    ('name', 'New', 'name', 'New'), ('tx', '10', 'tx_power', 10.0),
    ('coords', '50.5,19.5', 'lat', 50.5), ('lat', '51.5', 'lat', 51.5),
    ('lon', '20.5', 'lon', 20.5), ('radio', '868.5,125,9,5', 'radio_sf', 9.0),
    ('path_hash_mode', '2', 'hash_size', 3),
    ('telemetry_mode_base', '2', 'telemetry', {'base': 'everyone', 'location': 'nobody',
                                               'environment': 'everyone'}),
    ('advert_loc_policy', '0', 'advert_location', 'none'),
    ('multi_acks', 'on', 'multi_acks', True), ('manual_add_contacts', 'off', 'manual_add', False),
])
@pytest.mark.parametrize('answers', [True, False])
def test_a_2x_change_is_stored(api, db, device, radio, param, value, field, want, answers):
    """Read back; by what was set when the radio does not answer that."""
    library = {'telemetry_mode_base': ('set_telemetry_mode_base', 'telemetry_mode_base', 2),
               'advert_loc_policy': ('set_advert_loc_policy', 'adv_loc_policy', 0),
               'multi_acks': ('set_multi_acks', 'multi_acks', 1),
               'manual_add_contacts': ('set_manual_add_contacts', 'manual_add_contacts', False)}
    if param in library:
        command, key, new = library[param]
        device.commands.default(command, lambda c: radio.info.update({key: new}) or OK)
    if param == 'tx':
        device.commands.default('set_tx_power', lambda c: radio.info.update(tx_power=10) or OK)
    start = db.event_cursor()
    if not answers:
        device.commands.default('send_appstart', LOST)
        if param in ('lat', 'lon'):
            device.commands.reply('send_appstart', Event(EventType.SELF_INFO, dict(SELF)))
    assert device.dm.set_param(param, value)['success']
    assert get(api)[field] == want
    assert events(db, start) == CHANGED


@pytest.mark.parametrize('reply', [LOST, REFUSED])
def test_a_failed_2x_change_is_not(api, db, device, reply):
    start = db.event_cursor()
    device.commands.reply('set_tx_power', reply)
    assert not device.dm.set_param('tx', '10')['success']
    assert get(api)['tx_power'] == 20 and events(db, start) == []


def test_the_cli_and_manual_approval_too(api, db, device, radio):
    device.dm._fw_ver_code = 14
    start = db.event_cursor()

    def cli(call):
        radio.info['tx_power'] = 5
        return Event(EventType.CLI_REPLY, {'text': 'OK'})
    device.commands.default('run_cli_command', cli)
    assert device.dm.run_device_cli('set tx 5')['success']
    assert get(api)['tx_power'] == 5 and events(db, start) == CHANGED
    device.commands.default('set_manual_add_contacts',
                            lambda c: radio.info.update(manual_add_contacts=c.args[0]) or OK)
    start = db.event_cursor()
    assert device.dm.set_manual_add_contacts(False)['success']
    assert get(api)['manual_add'] is False and events(db, start) == CHANGED


def test_the_2x_settings_page_answers_as_before(api, device):
    r = api.post('/api/device/config', json={'name': 'New', 'lat': 50, 'lon': 19, 'tx_power': 11,
                                             'path_hash_mode': 2})
    assert r.get_json() == {'success': True, 'message': 'Device config updated', 'name': 'New'}
    d = get(api)
    assert (d['name'], d['lat'], d['tx_power'], d['hash_size']) == ('New', 50.0, 11, 3)


def test_the_row_of_another_radio_stays(db, device, radio):
    start = db.event_cursor()
    assert not db.update_device_info(OTHER_RADIO, self_info={'tx_power': 1})
    assert events(db, start) == []
    device.dm.device.remember({'tx_power': 1}, OTHER_RADIO)
    assert events(db, start) == []


def test_what_is_stored_of_a_radio_goes_with_it(db):
    db.set_device_info(SELF_PUBKEY, 'A')
    db.update_device_info(SELF_PUBKEY, device_info={'model': 'X'})
    db.set_device_info(SELF_PUBKEY.upper(), 'A')
    assert 'X' in db.get_device_info()['device_info']
    db.set_device_info(OTHER_RADIO, 'B')
    assert db.get_device_info()['device_info'] is None


# -- device.configure ---------------------------------------------------------------------------

def test_everything_at_once(api, db, device, radio):
    result = configure(api, name='Żaba', lat=50.061947, lon=-19.936856, advert_location='none',
                       tx_power=-5, radio={'freq': 869.618, 'bw': 41.7, 'sf': 10, 'cr': 5},
                       hash_size=3, telemetry={'base': 'everyone', 'location': 'contacts'},
                       multi_acks=True)
    assert set(statuses(result).values()) == {'applied'} and result['name'] == 'Żaba'
    d = get(api)
    assert (d['name'], d['lat'], d['lon'], d['tx_power'], d['hash_size']) == (
        'Żaba', 50.061947, -19.936856, -5, 3)
    assert (d['radio_freq'], d['radio_bw'], d['radio_sf'], d['radio_cr']) == (869.618, 41.7, 10, 5)
    assert d['advert_location'] == 'none' and d['multi_acks'] is True and d['manual_add'] is True
    assert d['telemetry'] == {'base': 'everyone', 'location': 'contacts',
                              'environment': 'everyone'}
    assert d['limits']['channel_text_max'] == 160 - len('Żaba: '.encode())
    assert device.dm.device_name == 'Żaba' and device.dm._path_hash_mode == 2
    assert len(device.commands.called('set_other_params_from_infos')) == 1


def test_it_is_an_event(api, db):
    start = db.event_cursor()
    configure(api, tx_power=7)
    assert events(db, start) == CHANGED
    start = db.event_cursor()
    configure(api, tx_power=7)
    assert events(db, start) == []


@pytest.mark.parametrize('params', [
    {}, {'nme': 'x'}, {'name': ''}, {'name': 'a\nb'}, {'name': 'x' * 32}, {'name': None},
    {'name': '\ud800'}, {'lat': 91}, {'lat': True}, {'lat': '50'}, {'lon': -181},
    {'lon': float('nan')}, {'lat': float('inf')}, {'lat': 10 ** 400}, {'tx_power': 1.5},
    {'tx_power': 23}, {'tx_power': -10}, {'tx_power': None}, {'hash_size': 0}, {'hash_size': 4},
    {'advert_location': 1}, {'advert_location': 'x'}, {'advert_location': ['none']},
    {'multi_acks': 1}, {'telemetry': {}}, {'telemetry': {'base': 'all'}},
    {'telemetry': {'x': 'nobody'}}, {'telemetry': 'nobody'},
    {'radio': {'freq': 869, 'bw': 62.5, 'sf': 8}}, {'radio': None},
    {'radio': {'freq': 100, 'bw': 62.5, 'sf': 8, 'cr': 5}},
    {'radio': {'freq': float('nan'), 'bw': 62.5, 'sf': 8, 'cr': 5}},
    {'radio': {'freq': 869, 'bw': 501, 'sf': 8, 'cr': 5}},
    {'radio': {'freq': 869, 'bw': 62.5, 'sf': 13, 'cr': 5}},
    {'radio': {'freq': 869, 'bw': 62.5, 'sf': 8, 'cr': 9}},
    {'radio': {'freq': 869, 'bw': 62.5, 'sf': 8.0, 'cr': 5}},
])
def test_a_bad_setting_sends_nothing(api, device, params):
    run(api, 'device.configure', 400, **params)
    run(api, 'device.configure', 400, **{**params, 'multi_acks': params.get('multi_acks', True),
                                         **({} if params else {'x': 1})})
    assert device.commands.calls == [] and device.dm.operations.list() == []


def test_the_maximum_is_known_without_the_cache(api, device):
    device.dm._self_info = None
    assert run(api, 'device.configure', 400, tx_power=23)['code'] == 'invalid_request'
    configure(api, tx_power=22)


def test_one_failure_stops_no_other(api, device, radio):
    device.commands.reply('set_tx_power', REFUSED)
    result = configure(api, name='New', tx_power=5, hash_size=3)
    assert statuses(result) == {'name': 'applied', 'tx_power': 'radio_rejected',
                                'hash_size': 'applied'}
    assert get(api)['tx_power'] == 20


def test_the_radio_itself_decides(api, device, radio):
    """A lost answer, a foreign error, and a foreign OK."""
    device.commands.reply('set_tx_power', lambda c: radio._set_tx_power(c) and LOST)
    device.commands.reply('set_path_hash_mode', lambda c: radio._set_path_hash_mode(c) and REFUSED)
    device.commands.reply('set_coords', OK)
    result = configure(api, tx_power=5, hash_size=3, lat=1, lon=1)
    assert statuses(result) == {'tx_power': 'applied', 'hash_size': 'applied',
                                'lat': 'not_stored', 'lon': 'not_stored'}
    assert get(api)['lat'] == 52.1


def test_nothing_read_back(api, db, device, radio):
    device.commands.default('send_appstart', LOST)
    device.commands.default('send_device_query', LOST)
    device.commands.reply('set_path_hash_mode', LOST)
    result = configure(api, tx_power=5, hash_size=3)
    assert statuses(result) == {'tx_power': 'applied', 'hash_size': 'radio_timeout'}
    assert get(api)['tx_power'] == 5


def test_the_name_the_radio_kept(api, device, radio):
    device.commands.reply('set_name', lambda c: radio.info.update(name='Other') or OK)
    result = configure(api, name='New')
    assert result['name'] == 'Other' and statuses(result) == {'name': 'not_stored'}
    assert device.dm.device_name == 'Other' and get(api)['name'] == 'Other'
    device.commands.reply('set_name', REFUSED)
    result = configure(api, name='New')
    assert result['name'] == 'Other' and statuses(result) == {'name': 'radio_rejected'}


def test_one_coordinate_keeps_the_other(api, device, radio):
    configure(api, lat=1.5)
    assert (radio.info['adv_lat'], radio.info['adv_lon']) == (1.5, 21.0)
    device.commands.reply('send_appstart', LOST)
    result = configure(api, lon=2.5)
    assert statuses(result) == {'lon': 'radio_timeout'}
    assert len(device.commands.called('set_coords')) == 1


def test_client_repeat_survives_new_radio_parameters(api, device, radio):
    radio.about['repeat'] = True
    configure(api, radio={'freq': 869.0, 'bw': 62.5, 'sf': 8, 'cr': 8})
    assert radio.about['repeat'] is True
    device.commands.reply('send_device_query', LOST, LOST)
    result = configure(api, radio={'freq': 868.0, 'bw': 62.5, 'sf': 8, 'cr': 8})
    assert statuses(result) == {'radio': 'radio_timeout'}
    assert len(device.commands.called('set_radio')) == 1


@pytest.mark.parametrize('freq', [868.3, 869.618, 869.525, 433.65, 915.1])
def test_no_kilohertz_is_lost(api, device, radio, freq):
    configure(api, radio={'freq': freq, 'bw': 62.5, 'sf': 8, 'cr': 8})
    assert radio.info['radio_freq'] == freq


def test_the_rest_is_not_tried_on_another_radio(api, db, device, radio):
    def leave(call):
        radio._set_path_hash_mode(call)
        device.dm._self_info = {'public_key': OTHER_RADIO}
        radio.info['public_key'] = OTHER_RADIO
        return OK
    device.commands.reply('set_path_hash_mode', leave)
    result = configure(api, hash_size=3, tx_power=5, radio={'freq': 869, 'bw': 62.5, 'sf': 8,
                                                            'cr': 8})
    assert statuses(result) == {'hash_size': 'applied', 'tx_power': 'radio_changed',
                                'radio': 'radio_changed'}
    assert device.commands.called('set_tx_power') == [] and \
        device.commands.called('set_radio') == []


def test_the_rest_is_not_tried_without_a_radio(api, device, radio):
    def leave(call):
        radio._set_path_hash_mode(call)
        device.dm._connected = False
        return OK
    device.commands.reply('set_path_hash_mode', leave)
    result = configure(api, hash_size=3, tx_power=5)
    assert statuses(result) == {'hash_size': 'applied', 'tx_power': 'not_connected'}


def test_the_send_lock_is_held(api, device, radio):
    held = []
    for name in ('set_name', 'set_coords', 'set_radio', 'set_tx_power', 'set_path_hash_mode',
                 'set_other_params_from_infos'):
        real = getattr(radio, f'_{name}')
        device.commands.default(name, lambda c, real=real: (
            held.append(device.dm._send_lock.locked()), real(c))[1])
    configure(api, name='N', lat=1, lon=1, multi_acks=True, hash_size=1, tx_power=1,
              radio={'freq': 869, 'bw': 62.5, 'sf': 8, 'cr': 8})
    assert held == [True] * 6


# -- the radio the request saw ---------------------------------------------------------------------

@pytest.mark.parametrize('kind,params', [
    ('device.configure', {'tx_power': 5}), ('device.advert', {}), ('device.reboot', {}),
    ('device.time', {}), ('device.sync_clock', {}), ('device.stats', {}), ('device.telemetry', {})])
def test_a_swap_before_it_runs_sends_nothing(api, device, kind, params):
    ops = device.dm.operations
    real = ops.submit

    def later(*args, **kw):
        device.dm._self_info = {'public_key': OTHER_RADIO}
        return real(*args, **kw)
    ops.submit = later
    before = len(device.commands.calls)
    op = run(api, kind, headers={'X-MC-Radio': SELF_PUBKEY}, **params)
    assert (op['state'], op['error_type']) == ('failed', 'RadioChanged')
    assert len(device.commands.calls) == before


def test_a_swap_right_before_the_command(api, device):
    """The operation is past its first check and waits for a send."""
    device.dm._send_lock.acquire()
    try:
        op = run(api, 'device.advert', 202)
    finally:
        device.dm._self_info = {'public_key': OTHER_RADIO}
        device.dm._send_lock.release()
    done = device.dm.operations.wait(op['id'], 10)
    assert done.error_type == 'RadioChanged' and device.commands.called('send_advert') == []


def test_a_send_after_a_settings_change(api, db, device):
    """2.x dropped its SELF_INFO then, and every v1 write was a 409."""
    device.commands.default('send_appstart', LOST)
    db.upsert_channel(1, '#test', 'aa' * 16)
    conv = next(c['id'] for c in api.get(f'{V1}/conversations').get_json()['conversations'])
    assert device.dm.set_param('tx', '10')['success']
    r = api.post(f'{V1}/conversations/{conv}/messages', json={'text': 'hi'})
    assert r.status_code == 201


# -- actions ----------------------------------------------------------------------------------------

@pytest.mark.parametrize('flood', [None, False, True])
def test_advert(api, device, flood):
    result = run(api, 'device.advert', **({} if flood is None else {'flood': flood}))['result']
    assert result == {'sent': True, 'flood': bool(flood)}
    assert device.commands.called('send_advert')[0].kwargs == {'flood': bool(flood)}
    run(api, 'device.advert', 400, flood='yes')


@pytest.mark.parametrize('reply,error', [(LOST, 'RadioTimeout'), (REFUSED, 'RadioRejected')])
def test_replies_are_checked(api, device, reply, error):
    device.commands.default('send_advert', reply)
    device.commands.default('get_time', reply)
    for kind in ('device.advert', 'device.time', 'device.sync_clock'):
        op = run(api, kind)
        assert (op['state'], op['error_type']) == ('failed', error)


def test_reboot_needs_no_answer(api, device):
    device.commands.reply('reboot', LOST)
    assert run(api, 'device.reboot')['state'] == 'succeeded'
    device.dm._connected = False
    run(api, 'device.reboot', 503)
    assert len(device.commands.called('reboot')) == 1


def test_both_clocks(api, device, radio):
    radio.clock = int(device.clock.now) + 100
    assert run(api, 'device.time')['result'] == {
        'radio_time': radio.clock, 'server_time': int(device.clock.now), 'offset': 100}


@pytest.mark.parametrize('offset,outcome', [(-5000, 'set'), (-1, 'set'), (0, 'in_sync'),
                                            (30, 'in_sync'), (31, 'ahead')])
def test_the_clock_goes_forward_only(api, device, radio, offset, outcome):
    radio.clock = int(device.clock.now) + offset
    result = run(api, 'device.sync_clock')['result']
    assert result['outcome'] == outcome and result['radio_time'] == radio.clock
    assert len(device.commands.called('set_time')) == (outcome == 'set')
    if outcome == 'set':
        assert result['offset'] == 0


def test_a_clock_that_was_not_set_is_a_failure(api, device, radio):
    radio.clock = int(device.clock.now) - 100
    device.commands.reply('set_time', OK)
    assert run(api, 'device.sync_clock')['error_type'] == 'RadioRejected'
    device.commands.reply('set_time', lambda c: radio._set_time(c) and LOST)
    assert run(api, 'device.sync_clock')['result']['outcome'] == 'set'


# -- statistics ----------------------------------------------------------------------------------------

def stats(api):
    return api.get(f'{V1}/device/stats').get_json()['stats']


def test_stats_are_read_only_when_asked(api, db, device):
    assert stats(api)['read_at'] is None and device.commands.calls == []
    result = run(api, 'device.stats')['result']
    s = stats(api)
    assert s == {**result, 'database': s['database']}
    assert s['read_at'] == device.clock.now and s['battery_mv'] == 4100
    assert s['radio'] == {'noise_floor': -110, 'last_rssi': -90, 'last_snr': 5.25,
                          'tx_air_secs': 3, 'rx_air_secs': 4}
    db.upsert_contact('c1' * 32, 'Kosu')
    before = len(device.commands.calls)
    assert stats(api)['database']['contacts'] == 1 and len(device.commands.calls) == before
    device.dm._connected = False
    assert stats(api)['battery_mv'] == 4100


def test_battery_has_its_own_time(api, device):
    """Revision 9: battery_read_at, also when only the battery was read."""
    s = stats(api)
    assert s['battery_mv'] is None and s['battery_read_at'] is None
    device.loop.run(device.dm.device.refresh_battery_once())
    s = stats(api)
    assert s['battery_mv'] == 4100 and s['battery_read_at'] == device.clock.now
    assert s['read_at'] is None and s['radio'] is None        # the counters were not read
    device.clock.advance(100)
    run(api, 'device.stats')                                    # the owner's full read
    s = stats(api)
    assert s['read_at'] == s['battery_read_at'] == device.clock.now
    device.clock.advance(50)
    device.commands.default('get_bat', REFUSED)
    run(api, 'device.stats')                                    # counters new, battery not
    s = stats(api)
    assert s['battery_mv'] == 4100 and s['battery_read_at'] == s['read_at'] - 50


def test_the_battery_is_read_in_the_background_every_five_minutes(api, device):
    from app.services import device as service
    svc = device.dm.device
    bat = lambda: [c for c in device.commands.calls if c.name == 'get_bat']
    stop = []

    async def on_sleep(n, delay):
        stop.append(delay)
        if n >= 4:
            svc.battery_task.cancel()
    device.clock.on_sleep = on_sleep

    async def start():
        svc.start_battery_loop()
    device.loop.run(start())
    device.settle()
    assert len(bat()) == 4 and stop == [service.BATTERY_REFRESH_SEC] * 4
    assert stats(api)['battery_read_at'] == device.clock.now - service.BATTERY_REFRESH_SEC
    # fresh from another read (the web UI, the owner's op): no second read
    assert svc.battery()['level'] == 4100
    before = len(bat())
    assert device.loop.run(svc.refresh_battery_once()) is False and len(bat()) == before


def test_the_background_read_skips_a_busy_or_gone_radio(api, device):
    from app.services import device as service
    svc = device.dm.device
    bat = lambda: [c for c in device.commands.calls if c.name == 'get_bat']
    with device.dm._send_lock:                                  # a channel send in flight
        assert device.loop.run(svc.refresh_battery_once()) is False
    assert bat() == []
    device.dm._connected = False
    assert device.loop.run(svc.refresh_battery_once()) is False and bat() == []
    assert stats(api)['battery_read_at'] is None
    device.dm._connected = True
    # a busy round comes back sooner than five minutes
    sleeps = []

    async def on_sleep(n, delay):
        sleeps.append(delay)
        svc.battery_task.cancel()
    device.clock.on_sleep = on_sleep
    device.dm._send_lock.acquire()
    try:
        async def start():
            svc.start_battery_loop()
        device.loop.run(start())
        device.settle()
    finally:
        device.dm._send_lock.release()
    assert sleeps == [service.BATTERY_BUSY_RETRY_SEC] and bat() == []
    # a radio that does not answer: nothing kept, no crash
    device.commands.default('get_bat', LOST)
    assert device.loop.run(svc.refresh_battery_once()) is False
    assert stats(api)['battery_read_at'] is None


def test_older_firmware_has_battery_only(api, device):
    for name in ('core', 'radio', 'packets'):
        device.commands.default(f'get_stats_{name}', REFUSED)
    s = run(api, 'device.stats')['result']
    assert s['battery_mv'] == 4100 and s['radio'] is None and s['uptime_secs'] is None


def test_no_answer_at_all_keeps_the_last(api, device):
    run(api, 'device.stats')
    for name in ('get_stats_core', 'get_stats_radio', 'get_stats_packets', 'get_bat'):
        device.commands.default(name, LOST)
    assert run(api, 'device.stats')['error_type'] == 'RadioTimeout'
    assert stats(api)['battery_mv'] == 4100


def test_the_2x_page_fills_them_too(api, device):
    r = api.get('/api/device/stats')
    assert r.status_code == 200 and r.get_json()['stats']['radio']['secret'] == 'x'
    s = stats(api)
    assert s['storage'] == {'used_kb': 10, 'total_kb': 100} and 'secret' not in s['radio']


def test_another_radio_starts_without(api, db, device):
    run(api, 'device.stats')
    db.set_device_info(OTHER_RADIO, 'B')
    assert stats(api)['read_at'] is None


def test_stats_do_not_run_on_the_loop(api, device):
    seen = []
    real = device.dm.execute

    def execute(coro, timeout=30):
        seen.append(threading.current_thread().name)
        return real(coro, timeout)
    device.dm.execute = execute
    run(api, 'device.stats')
    assert all(n.startswith('op-device.stats') for n in seen) and len(seen) == 4


# -- at connect ----------------------------------------------------------------------------------------

def connect(device, monkeypatch, self_info):
    """The real _connect() on the fake radio."""
    import meshcore
    from types import SimpleNamespace
    mc = device.mc
    mc.self_info = self_info
    mc.start_auto_message_fetching = lambda: _nothing()
    mc.contacts = {'c1' * 32: contact('c1' * 32)}

    async def create_tcp(**kw):
        return mc
    monkeypatch.setattr(meshcore.MeshCore, 'create_tcp', create_tcp)
    device.dm.config = SimpleNamespace(use_ble=False, use_tcp=True, MC_TCP_HOST='x', MC_TCP_PORT=1,
                                       MC_DEVICE_NAME='auto')
    device.dm.clock.start = lambda: None
    started = []
    device.dm.device.start_battery_loop = lambda: started.append('battery')
    device.battery_loop_started = started
    device.dm.rooms.on_connected = lambda: None

    async def no_watch():
        return None
    monkeypatch.setattr(device.dm._gateway, '_liveness_watcher_loop', no_watch)
    device.loop.run(device.dm._connect())


async def _nothing():
    return None


def test_a_connect_stores_what_the_radio_says(api, db, device, radio, monkeypatch):
    radio.about.update(model='Other board', path_hash_mode=2)
    seen = []
    table = device.dm.messaging

    def read(call):
        seen.append((table.scanning, device.dm.is_connected, device.dm.radio_key))
        return Event(EventType.CHANNEL_INFO, {
            'channel_idx': call.args[0], 'channel_name': '', 'channel_secret': bytes(16)})
    device.commands.default('get_channel', read)
    connect(device, monkeypatch, dict(SELF, tx_power=3))
    assert device.battery_loop_started == ['battery']        # revision 9, every connect
    assert device.dm.is_connected and not table.scanning
    assert set(seen) == {(True, True, SELF_PUBKEY)} and len(seen) == 40
    d = get(api)
    assert (d['model'], d['hash_size'], d['tx_power']) == ('Other board', 3, 3)
    assert '123456' not in str(db.get_device_info())


def test_a_connect_without_an_answer_is_no_other_radio(api, device, radio, monkeypatch):
    connect(device, monkeypatch, {})
    assert device.dm.radio_key == '' and not device.dm.is_connected
    r = api.post(f'{V1}/operations', json={'kind': 'device.advert'})
    assert r.status_code == 503
