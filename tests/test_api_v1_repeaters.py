"""G9: repeaters and room servers on /api/v1."""

import json
import logging
import threading
import time
from types import SimpleNamespace

import jsonschema
import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.api.v1 import openapi  # noqa: E402
from app.auth.service import Principal, principal_key  # noqa: E402
from app.domain import repeater_cli as rules  # noqa: E402
from app.services import repeater_admin, repeaters as service  # noqa: E402
from app.services.capabilities import CAPABILITIES  # noqa: E402
from app.web.ws_hub import WsClient  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402
from tests.fakes import LOST, REFUSED, SELF_PUBKEY, contact  # noqa: E402
from tests.test_api_v1_contract import matches_schema, to_json_schema  # noqa: E402
from tests.test_auth_web import token_client  # noqa: E402
from tests.v1_cases_repeaters import CHAT, ROOM, RPT, STATUS, Node  # noqa: E402

V1 = '/api/v1'
OTHER_RADIO = 'cd' * 32
KINDS = sorted(k for k, c in CAPABILITIES.items() if c.exclusive and k.startswith('repeater.'))
SCHEMA = {'login': 'Login', 'logout': 'Logout', 'status': 'Status', 'telemetry': 'Telemetry',
          'neighbours': 'Neighbours', 'neighbour_remove': 'NeighbourRemove', 'clock': 'Clock',
          'settings.read': 'SettingsRead', 'settings.write': 'SettingsWrite',
          'regions.read': 'Regions', 'regions.edit': 'RegionEdit', 'action': 'Action',
          'cli': 'Cli', 'owner_info': 'OwnerInfo', 'regions.anonymous': 'RegionsAnonymous'}


@pytest.fixture
def node(device, db):
    db.set_device_info(SELF_PUBKEY, 'MarWoj', None)
    device.dm.device.radio_key = SELF_PUBKEY
    n = Node(device)
    db.add_repeater(RPT)
    return n


@pytest.fixture
def api(make_app, device, node):
    app = make_app(manager=device.dm)
    client = signed_in_client(app)
    client.mc_app = app
    return client


@pytest.fixture
def quick_silence(monkeypatch):
    """A node that does not answer is given up at once."""
    monkeypatch.setattr(service.RepeaterService, '_wait_reply',
                        staticmethod(lambda event, seconds, call: event.is_set()))


def start(api, kind, status=202, key=RPT, headers=None, **params):
    r = api.post(f'{V1}/operations', headers=headers, json={
        'kind': f'repeater.{kind}', 'params': {'public_key': key, **params}})
    if status == 202 and kind == 'logout':
        status = 200
    assert r.status_code == status, r.get_json()
    return r.get_json()['operation'] if status < 300 else r.get_json()['error']


def finish(api, op):
    api.mc_app.device_manager.operations.wait(op['id'], 10)
    done = api.get(f"{V1}/operations/{op['id']}").get_json()['operation']
    assert done['state'] != 'running'
    return done


def run(api, kind, **params):
    """The result, which is what the document says it is."""
    done = finish(api, start(api, kind, **params))
    assert done['state'] == 'succeeded', done
    doc = openapi.build()
    schema = to_json_schema({'$ref': f'#/components/schemas/Repeater{SCHEMA[kind]}Result'})
    schema['$defs'] = {n: to_json_schema(s) for n, s in doc['components']['schemas'].items()}
    jsonschema.Draft202012Validator(schema).validate(done['result'])
    return done['result']


def failure(api, kind, **params):
    done = finish(api, start(api, kind, **params))
    assert done['state'] == 'failed' and done['result'] is None, done
    return done['error_type']


def events(db, since):
    return [(e['type'], e['id']) for e in db.read_events(since).events
            if e['type'] != 'operation.finished']


CHANGED = ('repeater.changed', RPT)


# -- the list -------------------------------------------------------------------------------

def test_the_list_and_its_events(api, db):
    cursor = db.event_cursor()
    db.upsert_contact(ROOM, 'Room', type=3)
    start_ = db.event_cursor()
    r = api.post(f'{V1}/repeaters', json={'public_key': ROOM, 'password': 'pw'})
    assert r.status_code == 201 and r.get_json()['repeater']['type'] == 3
    assert set(events(db, start_)) == {('repeater.changed', ROOM)}
    assert db.get_repeater(ROOM)['password'] == 'pw'
    assert api.patch(f'{V1}/repeaters/{ROOM}', json={'password': ''}).get_json()[
        'repeater']['has_password'] is False
    assert api.delete(f'{V1}/repeaters/{ROOM}').status_code == 200
    assert events(db, start_)[-1] == ('repeater.removed', ROOM)
    assert 'pw' not in json.dumps([e for e in db.read_events(cursor).events])


def test_a_password_of_another_radio_never_lands_here(api, db, device, monkeypatch):
    """The radio is swapped between the request and the write."""
    from app.api.v1 import repeaters as routes
    from app.services.sends import Expected
    monkeypatch.setattr(routes, 'expected', lambda: Expected(OTHER_RADIO, 'elsewhere.db'))
    r = api.patch(f'{V1}/repeaters/{RPT}', json={'password': 'pw'})
    assert r.status_code == 409 and r.get_json()['error']['code'] == 'radio_changed'
    assert db.get_repeater(RPT)['password'] == ''


@pytest.mark.parametrize('value', [5, True, 'x' * 16, 'ż' * 8, 'a\nb', ' a', 'a\x00'])
def test_passwords_the_firmware_would_cut(api, value):
    r = api.patch(f'{V1}/repeaters/{RPT}', json={'password': value})
    assert r.status_code == 400
    r = api.post(f'{V1}/operations', json={'kind': 'repeater.login', 'params': {
        'public_key': RPT, 'password': value}})
    assert r.status_code == 400


def test_a_saved_password_of_another_key_is_told(api, db, node):
    with db._connect() as conn:
        conn.execute("UPDATE repeaters SET password = 'enc:v1:AAAA' WHERE public_key = ?", (RPT,))
    assert db.repeater_summaries(RPT)[0]['has_password'] is True
    assert start(api, 'login', 409)['code'] == 'password_unreadable'


def test_viewers_get_nothing(make_app, device, node):
    app = make_app(manager=device.dm, auth='on')
    viewer, _ = token_client(app, 'viewer')
    for method, path in (('get', '/repeaters'), ('get', f'/repeaters/{RPT}'),
                         ('post', '/repeaters'), ('patch', f'/repeaters/{RPT}'),
                         ('delete', f'/repeaters/{RPT}'), ('post', '/operations'),
                         ('get', '/operations')):
        assert getattr(viewer, method)(V1 + path).status_code == 403, path


# -- sessions ---------------------------------------------------------------------------------

def test_login_and_logout(api, db, node, device):
    node.takes_login()
    cursor = db.event_cursor()
    result = run(api, 'login', password='pw', save=True)
    assert result['role'] == 'admin' and result['password_saved'] is True
    assert device.commands.called('send_login')[0].args[1] == 'pw'
    assert db.get_repeater(RPT)['password'] == 'pw'
    got = api.get(f'{V1}/repeaters/{RPT}').get_json()['repeater']
    assert got['session']['is_admin'] and got['last_login_role'] == 'admin'
    assert events(db, cursor) == [CHANGED]
    cursor = db.event_cursor()
    assert run(api, 'logout') == {'logged_out': True}
    assert api.get(f'{V1}/repeaters/{RPT}').get_json()['repeater']['session']['logged_in'] is False
    assert events(db, cursor) == [CHANGED]


def test_login_with_the_saved_password(api, db, node, device):
    node.takes_login(admin=False)
    db.set_repeater_password(RPT, 'guestpw')
    assert run(api, 'login')['role'] == 'guest'
    assert device.commands.called('send_login')[0].args[1] == 'guestpw'


@pytest.mark.parametrize('admin, acl, role, session_role', [
    (False, 1, 'read_only', 'read_only'), (False, 2, 'read_write', 'read_write'),
    (False, 0, 'guest', 'guest'), (True, 3, 'admin', 'admin'),
    (False, None, 'guest', None), (True, None, 'admin', None)])
def test_a_repeater_login_has_the_role_of_the_acl_byte(api, db, node, admin, acl, role,
                                                      session_role):
    """T18: read-only and read-write were guest; old firmware has no ACL byte."""
    node.takes_login(admin=admin, acl=acl)
    assert run(api, 'login', password='pw', save=False)['role'] == role
    got = api.get(f'{V1}/repeaters/{RPT}').get_json()['repeater']
    assert got['session']['role'] == session_role
    assert got['last_login_role'] == ('admin' if admin else 'guest'), 'v1 cannot widen the enum'


def test_a_wrong_password_saves_nothing(api, db, node):
    assert failure(api, 'login', password='wrong', save=True) == 'RadioTimeout'
    assert db.get_repeater(RPT)['password'] == '' and node.device.dm.repeaters.sessions == {}


@pytest.mark.parametrize('reply, error', [(REFUSED, 'RadioRejected'), (LOST, 'RadioTimeout')])
def test_the_reply_to_a_login_is_checked(api, device, node, reply, error):
    device.commands.reply('send_login', reply)
    assert failure(api, 'login', password='pw') == error


@pytest.mark.parametrize('reply, error', [(REFUSED, 'RadioRejected'), (LOST, 'RadioTimeout')])
def test_a_logout_ends_the_session_whatever_the_radio_says(api, device, node, reply, error):
    node.session()
    device.commands.reply('send_logout', reply)
    assert failure(api, 'logout') == error
    assert device.dm.repeaters.session(RPT) is None


def test_sessions_end_with_their_radio(api, device, node):
    node.takes_login()
    run(api, 'login', password='pw')
    dm = device.dm
    dm.repeaters.radio_is(SELF_PUBKEY)
    assert dm.repeaters.radio_is(SELF_PUBKEY) is False and dm.repeaters.session(RPT)
    dm.device.radio_key = OTHER_RADIO               # another one is on the line already
    assert dm.repeaters.session(RPT) is None
    assert dm.repeaters.radio_is(OTHER_RADIO) is True
    assert dm.repeaters.sessions == {}


def test_a_reconnect_makes_a_session_stale(api, device, node):
    node.session()
    device.loop.run(_disconnected(device))
    state = api.get(f'{V1}/repeaters/{RPT}').get_json()['repeater']['session']
    assert state['logged_in'] and state['stale']
    node.takes_login()
    run(api, 'login', password='pw')
    assert device.dm.repeaters.is_stale(RPT) is False


def test_a_connect_without_a_disconnect(api, device, node, monkeypatch):
    """The real _connect(): stale with the same radio, gone with another one."""
    from tests.test_api_v1_device import connect
    from tests.v1_cases_device import SELF, fill
    fill(device.db, device)
    connect(device, monkeypatch, dict(SELF))
    node.session()
    connect(device, monkeypatch, dict(SELF))
    assert device.dm.repeaters.session(RPT) and device.dm.repeaters.is_stale(RPT)
    device.dm.rooms._login_ts[ROOM] = 1
    connect(device, monkeypatch, dict(SELF, public_key=OTHER_RADIO))
    assert device.dm.radio_key == OTHER_RADIO
    assert device.dm.repeaters.sessions == {} and device.dm.rooms._login_ts == {}


async def _disconnected(device):
    async def nothing(event):
        return None
    device.dm._gateway.on_disconnected = nothing
    await device.dm._on_disconnected(SimpleNamespace(payload={}))
    device.dm.device.radio_key = SELF_PUBKEY


def test_a_login_that_outlives_its_radio_leaves_no_session(api, device, node, db):
    node.takes_login()
    answer = device.dispatcher.on_wait

    def swapped(wait):
        device.dm.device.radio_key = OTHER_RADIO
        return answer(wait)
    device.dispatcher.on_wait = swapped
    assert failure(api, 'login', password='pw', save=True) == 'RadioChanged'
    assert device.dm.repeaters.sessions == {} and db.get_repeater(RPT)['password'] == ''


# -- what is checked before anything is sent ----------------------------------------------------

def test_every_kind_is_owner_only_and_one_at_a_time():
    assert len(KINDS) == 15
    plain = {'repeater.logout', 'repeater.status', 'repeater.telemetry', 'repeater.neighbours',
             'repeater.clock', 'repeater.owner_info', 'repeater.regions.anonymous'}
    for kind in KINDS:
        cap = CAPABILITIES[kind]
        assert cap.owner_only and cap.exclusive and cap.sensitive == (kind not in plain), kind


BAD = [
    ('login', {'save': True}), ('login', {'password': 'a', 'save': 'yes'}),
    ('neighbour_remove', {}), ('neighbour_remove', {'prefix': ''}),
    ('neighbour_remove', {'prefix': 'abc'}), ('neighbour_remove', {'prefix': 'zz'}),
    ('neighbour_remove', {'prefix': 'ab', 'all': True}), ('neighbour_remove', {'all': 'yes'}),
    ('settings.read', {}), ('settings.read', {'fields': []}),
    ('settings.read', {'fields': ['password']}), ('settings.read', {'fields': [{}]}),
    ('settings.write', {}), ('settings.write', {'values': {}}),
    ('settings.write', {'values': {'prv.key': 'x'}}), ('settings.write', {'values': {'tx': None}}),
    ('settings.write', {'values': {'tx': True}}), ('settings.write', {'values': {'tx': ' '}}),
    ('settings.write', {'values': {'name': 'a\nreboot'}}),
    ('settings.write', {'values': {'name': 'x' * 32}}),
    ('settings.write', {'values': {'guest.password': 'x' * 16}}),
    ('settings.write', {'values': {'owner.info': 'x' * 150}}),
    ('settings.write', {'values': {'owner.info': '\ud800'}}),
    ('regions.edit', {}), ('regions.edit', {'action': 'nope', 'name': 'pl'}),
    ('regions.edit', {'action': 'add'}), ('regions.edit', {'action': 'add', 'name': 'a b'}),
    ('regions.edit', {'action': 'remove', 'name': '*'}),
    ('regions.edit', {'action': 'move', 'name': '*'}),
    ('regions.edit', {'action': 'move', 'name': 'pl', 'parent': 'a b'}),
    ('regions.edit', {'action': ['add'], 'name': 'pl'}),
    ('action', {}), ('action', {'action': 'erase'}), ('action', {'action': 'poweroff'}),
    ('action', {'action': 'poweroff', 'confirm_name': 'Hill'}),
    ('cli', {}), ('cli', {'command': ' '}), ('cli', {'command': 'ver\nreboot'}),
    ('cli', {'command': 'x' * 161}), ('cli', {'command': 'ż' * 81}),
]


@pytest.mark.parametrize('kind, params', BAD, ids=lambda v: str(v)[:40])
def test_bad_params_send_nothing(api, node, device, kind, params):
    node.session()
    assert start(api, kind, 400, **params)['code'] == 'invalid_request'
    assert device.commands.calls == [] and device.dm.operations.list() == []


@pytest.mark.parametrize('kind', KINDS)
def test_bad_keys_and_other_nodes(api, node, device, kind):
    params = {'repeater.login': {'password': 'x'}, 'repeater.cli': {'command': 'ver'},
              'repeater.action': {'action': 'reboot'}, 'repeater.neighbour_remove': {'all': True},
              'repeater.settings.read': {'fields': ['tx']},
              'repeater.settings.write': {'values': {'tx': 1}},
              'repeater.regions.edit': {'action': 'save'}}.get(kind, {})
    name = kind.split('.', 1)[1]
    device.mc.add(contact(CHAT, 'Kosu', type=1))
    assert start(api, name, 400, key='ab', **params)
    assert start(api, name, 400, key=CHAT, **params)
    assert start(api, name, 409, key='00' * 32, **params)['code'] == 'not_on_device'
    if name not in ('login', 'logout', 'clock', 'regions.anonymous'):
        assert start(api, name, 409, **params)['code'] == 'login_required'
        node.session(admin=False)
        if CAPABILITIES[kind].sensitive:
            assert start(api, name, 409, **params)['code'] == 'admin_required'
    assert device.commands.calls == []


def test_a_session_that_ends_meanwhile(api, node, device):
    """Waiting for the slot while somebody logs out: nothing is sent."""
    node.session()
    device.dm.repeaters.lock.acquire()
    op = start(api, 'cli', command='ver')
    device.dm.repeaters.drop_session(RPT)
    device.dm.repeaters.lock.release()
    assert finish(api, op)['error_type'] == 'LoginRequired'
    assert node.sent == []


def test_another_radio_meanwhile(api, node, device):
    node.session()
    device.dm.repeaters.lock.acquire()
    ops = [start(api, 'cli', command='ver'), start(api, 'status'),
           start(api, 'settings.write', values={'tx': 5}), start(api, 'login', password='x')]
    device.dm.device.radio_key = OTHER_RADIO
    device.dm.repeaters.lock.release()
    for op in ops:
        assert finish(api, op)['error_type'] == 'RadioChanged'
    assert device.commands.calls == []


def test_another_radio_between_two_fields(api, node, device):
    node.session()
    node.answers.update({'set tx 5': 'OK', 'set lat 1': 'OK'})
    real = node.send_cmd

    def swap(call):
        reply = real(call)
        device.dm.device.radio_key = OTHER_RADIO
        return reply
    device.commands.default('send_cmd', swap)
    op = finish(api, start(api, 'settings.write', values={'tx': 5, 'lat': 1}))
    assert {n: f['error'] for n, f in op['result']['fields'].items()} == {
        'lat': None, 'tx': 'radio_changed'}
    assert node.sent == ['set lat 1']


def test_the_slot_is_waited_for_30_seconds(api, node, device, monkeypatch):
    node.session()
    waits = []

    def busy(self, wait, op=None, what=''):
        from app.services.base import RadioBusy
        waits.append(wait)
        raise RadioBusy('busy')
    monkeypatch.setattr(service.RequestSlot, 'acquire', busy)
    for kind, params in (('status', {}), ('cli', {'command': 'ver'}), ('login', {'password': 'x'}),
                         ('settings.read', {'fields': ['tx', 'lat']}), ('regions.read', {})):
        assert failure(api, kind, **params) == 'RadioBusy'
    assert waits == [30.0] * 5


def test_one_of_a_kind_per_node(api, node, device):
    node.session()
    other = 'ef' * 32
    device.mc.add(contact(other, 'Other', type=2))
    device.dm.repeaters.sessions[other] = {'is_admin': True}
    device.dm.repeaters.lock.acquire()
    ops = [start(api, 'status'), start(api, 'status', key=other), start(api, 'clock')]
    assert start(api, 'status', 429)['code'] == 'too_many_operations'
    device.dm.repeaters.lock.release()
    for op in ops:
        assert finish(api, op)['state'] == 'succeeded'
    assert run(api, 'status')


def test_a_wait_can_be_cancelled(api, node, device):
    node.session()
    device.dm.repeaters.lock.acquire()
    op = start(api, 'status')
    assert api.post(f"{V1}/operations/{op['id']}/cancel").status_code == 200
    assert finish(api, op)['state'] == 'cancelled'
    device.dm.repeaters.lock.release()
    assert device.commands.calls == []


# -- requests ------------------------------------------------------------------------------------

def test_status_of_a_repeater_and_of_a_room(api, node, device, db):
    node.session()
    got = run(api, 'status')
    assert got['battery_mv'] == 4100 and got['rx_air_secs'] == 2 + (3 << 16)
    assert got['recv_errors'] == 9 and got['posts'] is None
    room = Node(device, ROOM, 3, 'Room')
    room.session()
    got = run(api, 'status', key=ROOM)
    assert (got['posts'], got['post_pushes'], got['rx_air_secs']) == (2, 3, None)


def test_telemetry_neighbours_and_clock(api, node, device, db):
    node.session(admin=False)
    assert run(api, 'telemetry') == {'lpp': [{'type': 'voltage', 'value': 4.1}]}
    got = run(api, 'neighbours')
    assert (got['total'], got['fetched']) == (2, 2)
    assert got['neighbours'][0]['name'] == 'Hilltop' and got['neighbours'][1]['name'] is None
    assert got['neighbours'][0]['lat'] is None, 'the 0,0 of a node without a position'
    assert run(api, 'clock') == {'repeater_time': 1764000100, 'server_time': int(device.clock.now),
                                 'offset': 1764000100 - int(device.clock.now)}
    assert device.commands.called('req_basic_sync')[0].kwargs == {'min_timeout': 15}
    device.commands.default('req_basic_sync', {'data': ''})
    assert failure(api, 'clock') == 'RadioRejected'
    device.commands.default('req_telemetry_sync', lambda call: None)
    assert failure(api, 'telemetry') == 'RadioTimeout'


def test_fw_ver_level_is_kept_and_gates_owner_info(api, node, device):
    """T18 item 2: level 1 firmware does not know request 0x07."""
    node.takes_login(admin=False, fw_ver_level=1)
    assert run(api, 'login', password='', save=False)['fw_ver_level'] == 1
    got = api.get(f'{V1}/repeaters/{RPT}/session').get_json()['session']
    assert got['fw_ver_level'] == 1 and got['role'] == 'guest'
    assert failure(api, 'owner_info') == 'RadioRejected'
    assert device.commands.called('req_owner_info_sync') == []
    node.session(admin=False, fw_ver_level=2)
    device.commands.default('req_owner_info_sync', {'firmware_version': 'v', 'name': 'n',
                                                    'owner': ''})
    assert run(api, 'owner_info')['owner'] == ''


def test_owner_info_for_a_guest(api, node, device):
    node.session(admin=False)
    device.commands.default('req_owner_info_sync', {
        'firmware_version': 'v1.19.0 (Build: 01-Dec-2026)', 'name': 'Hilltop',
        'owner': 'SP9ABC\nKraków'})
    assert run(api, 'owner_info') == {'name': 'Hilltop', 'owner': 'SP9ABC\nKraków',
                                      'firmware_version': 'v1.19.0 (Build: 01-Dec-2026)'}
    assert device.commands.called('req_owner_info_sync')[0].kwargs == {'min_timeout': 15}
    assert 'repeater.owner_info' in api.get(f'{V1}/server').get_json()['features']
    device.commands.default('req_owner_info_sync', lambda call: None)
    assert failure(api, 'owner_info') == 'RadioTimeout'


def test_the_session_counts_its_unanswered_requests(api, node, device, quick_silence):
    """T18 item 5: an evicted guest session answers nothing of its own."""
    def session():
        return api.get(f'{V1}/repeaters/{RPT}/session').get_json()['session']
    node.takes_login(admin=False)
    run(api, 'login', password='', save=False)
    first = session()
    assert first['unanswered'] == 0 and first['last_answer_at'] == first['logged_in_at']
    device.commands.default('req_status_sync', lambda call: None)
    device.commands.default('req_basic_sync', lambda call: None)
    assert failure(api, 'status') == 'RadioTimeout'
    assert failure(api, 'clock') == 'RadioTimeout', 'anonymous: not the session'
    assert failure(api, 'status') == 'RadioTimeout'
    assert session()['unanswered'] == 2
    device.commands.default('req_status_sync', dict(STATUS))
    run(api, 'status')
    assert session()['unanswered'] == 0 and session()['last_answer_at'] >= first['last_answer_at']
    run(api, 'logout')
    assert session()['unanswered'] == 0 and session()['last_answer_at'] is None


def test_the_clock_needs_no_login(api, node, device):
    """T18 item 4: anonymous request 0x03, as the firmware answers it."""
    assert device.dm.repeaters.session(RPT) is None
    assert run(api, 'clock')['repeater_time'] == 1764000100
    assert 'repeater.clock.anonymous' in api.get(f'{V1}/server').get_json()['features']


def test_regions_need_no_login(api, node, device):
    """T19: the anonymous request 0x01, for any role or none."""
    assert device.dm.repeaters.session(RPT) is None
    assert run(api, 'regions.anonymous') == {'regions': ['*', 'pl', 'kra'],
                                             'repeater_time': 1764000200}
    assert device.commands.called('req_regions_async')[0].args[1:] == (0, 15)
    assert 'repeater.regions.anonymous' in api.get(f'{V1}/server').get_json()['features']
    node.session(admin=False)
    node.regions = (1764000300).to_bytes(4, 'little') + b'\x00\x00'
    assert run(api, 'regions.anonymous') == {'regions': [], 'repeater_time': 1764000300}
    assert device.dm.repeaters.answers(RPT)['at'] is None, 'anonymous: not the session'
    node.regions = b'\x01'
    assert failure(api, 'regions.anonymous') == 'RadioRejected'
    node.regions = None
    assert failure(api, 'regions.anonymous') == 'RadioTimeout'
    device.commands.default('req_regions_async', REFUSED)
    assert failure(api, 'regions.anonymous') == 'RadioTimeout'


@pytest.mark.parametrize('kind, params', [('neighbours', {}), ('clock', {}), ('owner_info', {}),
                                          ('neighbour_remove', {'all': True}),
                                          ('regions.anonymous', {})])
def test_what_a_room_server_does_not_have(api, device, node, kind, params):
    Node(device, ROOM, 3, 'Room').session()
    start(api, kind, 400, key=ROOM, **params)
    assert device.commands.calls == []


# -- commands -------------------------------------------------------------------------------------

def test_cli(api, node, device, quick_silence):
    node.session()
    node.answers['ver'] = '1.18'
    got = run(api, 'cli', command=' ver ')
    assert got['reply'] == '1.18' and node.sent == ['ver']
    assert failure(api, 'cli', command='nothing') == 'RadioTimeout'
    device.commands.default('send_cmd', REFUSED)
    assert failure(api, 'cli', command='ver') == 'RadioRejected'


def test_a_lost_confirmation_still_takes_the_reply(api, node, device):
    node.session()
    node.answers['ver'] = '1.18'
    real = node.send_cmd
    device.commands.default('send_cmd', lambda call: real(call) and LOST)
    assert run(api, 'cli', command='ver')['reply'] == '1.18'


def test_late_replies_are_not_stored(api, node, device, db, quick_silence):
    """A reply after the wait ended may hold a password: not a message."""
    node.session()
    assert failure(api, 'cli', command='get guest.password') == 'RadioTimeout'
    late = Event(EventType.CONTACT_MSG_RECV, {
        'type': 'PRIV', 'pubkey_prefix': RPT[:12], 'txt_type': 1, 'text': '> hunter2',
        'sender_timestamp': 1764000000, 'path_len': 1})
    device.receive(late)
    assert db.get_dm_messages(RPT) == [] and 'hunter2' not in str(device.socketio.emits)
    device.clock.advance(service.LATE_REPLY + 1)
    assert not device.dm.repeaters.offer_cli_reply(RPT[:12], '> x')     # as 2.x: a message


def test_neighbour_remove(api, node):
    node.session()
    node.answers.update({'neighbor.remove ab12': 'OK', 'neighbor.remove ': 'ERR: bad pubkey'})
    assert run(api, 'neighbour_remove', prefix='AB12') == {
        'all': False, 'outcome': 'applied', 'message': 'OK'}
    assert run(api, 'neighbour_remove', all=True)['outcome'] == 'refused'
    assert node.sent == ['neighbor.remove ab12', 'neighbor.remove ']


def test_actions(api, node, device, quick_silence):
    node.session()
    node.answers.update({'advert': 'OK - Advert sent', 'advert.zerohop': 'OK - zerohop advert sent',
                         f'time {int(device.clock.now)}': '(ERR: clock cannot go backwards)'})
    assert run(api, 'action', action='flood_advert')['outcome'] == 'applied'
    assert run(api, 'action', action='zerohop_advert')['outcome'] == 'applied'
    assert run(api, 'action', action='clock_sync')['outcome'] == 'refused'
    assert run(api, 'action', action='reboot')['outcome'] == 'sent'
    assert run(api, 'action', action='poweroff', confirm_name=' hilltop ')['outcome'] == 'sent'
    assert failure(api, 'action', action='discover_neighbours') == 'RadioTimeout'
    device.commands.default('send_cmd', LOST)
    assert failure(api, 'action', action='reboot') == 'RadioTimeout'       # maybe not even sent
    device.commands.default('send_cmd', REFUSED)
    assert failure(api, 'action', action='reboot') == 'RadioRejected'


# -- settings ---------------------------------------------------------------------------------------

def test_settings_read(api, node, device, quick_silence):
    node.session()
    node.answers.update({'get name': '> Hilltop', 'get cad': '??: cad', 'get tx': 'what?'})
    got = run(api, 'settings.read', fields=['name', 'cad', 'tx', 'lat', 'name'])['fields']
    assert {n: (f['status'], f['value'], f['error']) for n, f in got.items()} == {
        'name': ('value', 'Hilltop', None), 'cad': ('unsupported', None, None),
        'tx': ('failed', None, 'unexpected_reply'), 'lat': ('failed', None, 'radio_timeout')}
    got = run(api, 'settings.read', fields=['lat', 'name'])['fields']
    assert got['name']['error'] == 'not_tried' and node.sent[-1] == 'get lat'


def test_settings_write(api, node, db, device, quick_silence):
    node.session()
    db.set_repeater_password(RPT, 'old')
    node.answers.update({
        'set tx 5': 'OK', 'set cad 1': 'OK - reboot to apply', 'set radio.rxgain on':
        'Error: unsupported', 'set lat x': 'Error, min is -90', 'password n3w': 'password now: n3w'})
    progress, whole = [], []
    device.bus.subscribe(lambda t, p: (progress.append(p['info']), whole.append(p)),
                         topics=['operation.progress'])
    got = run(api, 'settings.write', values={
        'password': 'n3w', 'tx': 5, 'cad': '1', 'radio.rxgain': 'on', 'lat': 'x'})
    assert {n: f['error'] or f['status'] for n, f in got['fields'].items()} == {
        'tx': 'applied', 'cad': 'reboot_required', 'radio.rxgain': 'unsupported', 'lat': 'refused',
        'password': 'applied'}
    assert got['fields']['lat']['message'] == 'Error, min is -90'
    assert node.sent[-1] == 'password n3w'                  # last
    assert got['saved_password'] == 'updated' and db.get_repeater(RPT)['password'] == 'n3w'
    assert 'n3w' not in str(got)
    assert progress[0] == {'field': 'cad', 'status': 'reboot_required', 'done': 1,
                           'total': 5}
    assert all(set(p) == {'field', 'status', 'done', 'total'} for p in progress)
    for frame in whole:
        matches_schema('OperationProgress', frame)


@pytest.mark.parametrize('reply', ['OK', 'password now: other', ''])
def test_a_password_is_changed_when_the_node_says_so(api, node, db, reply):
    """A late reply of another command is not the one to `password`."""
    node.session()
    db.set_repeater_password(RPT, 'old')
    node.answers['password n3w'] = reply
    got = run(api, 'settings.write', values={'password': 'n3w'})
    assert got['fields']['password']['status'] == 'failed'
    assert got['saved_password'] is None and db.get_repeater(RPT)['password'] == 'old'


def test_an_unsaved_password_stays_unsaved(api, node, db):
    node.session()
    node.answers['password n3w'] = 'password now: n3w'
    assert run(api, 'settings.write', values={'password': 'n3w'})['saved_password'] is None
    assert db.get_repeater(RPT)['password'] == ''


def test_a_cancel_keeps_what_was_written(api, node, device):
    node.session()
    gate, sent = threading.Event(), threading.Event()
    real = node.send_cmd
    node.answers.update({'set tx 5': 'OK', 'set lat 1': 'OK'})

    def slow(call):
        node.sent.append(call.args[1])
        sent.set()
        gate.wait(5)
        node.sent.pop()
        return real(call)
    device.commands.default('send_cmd', slow)
    op = start(api, 'settings.write', values={'tx': 5, 'lat': 1})
    assert sent.wait(5)
    api.post(f"{V1}/operations/{op['id']}/cancel")
    gate.set()
    done = finish(api, op)
    assert done['state'] == 'succeeded'
    assert {n: f['error'] or f['status'] for n, f in done['result']['fields'].items()} == {
        'lat': 'applied', 'tx': 'cancelled'}
    assert node.sent == ['set lat 1']


# -- regions -----------------------------------------------------------------------------------------

def test_regions_read(api, node, quick_silence):
    node.session()
    got = run(api, 'regions.read')
    assert [e['name'] for e in got['entries']] == ['*', 'pl', 'kra', 'de']
    assert got['default_known'] and got['default_scope'] == 'pl' and not got['truncated']
    del node.answers['region default']
    assert run(api, 'regions.read')['default_known'] is False
    node.answers['region'] = 'Err - secret'
    assert failure(api, 'regions.read') == 'RepeaterRefused'


def test_regions_edit(api, node):
    node.session()
    node.answers.update({
        'region put at de': 'OK - (flood allowed)', 'region remove pl': 'Err - not empty',
        'region default <null>': ' default scope is now <null>', 'region save': 'OK',
        'region put kra de': 'OK', 'region denyf kra': 'OK'})
    got = run(api, 'regions.edit', action='add', name='at', parent='de')
    assert (got['outcome'], got['unsaved']) == ('applied', True)
    got = run(api, 'regions.edit', action='remove', name='pl')
    assert (got['outcome'], got['unsaved'], got['message']) == ('refused', False, 'Err - not empty')
    assert run(api, 'regions.edit', action='clear_default')['unsaved'] is False
    assert run(api, 'regions.edit', action='save')['outcome'] == 'applied'
    got = run(api, 'regions.edit', action='move', name='kra', parent='de')
    assert got['outcome'] == 'applied' and got['flood_restored'] is True
    got = run(api, 'regions.edit', action='move', name='pl', parent='kra')
    assert got['outcome'] == 'refused' and got['unsaved'] is False


# -- rooms -------------------------------------------------------------------------------------------

def test_a_login_to_a_room_counts_for_its_chat(api, node, device, db):
    room = Node(device, ROOM, 3, 'Room')
    room.takes_login()
    db.set_room_password(ROOM, 'room pw')
    device.commands.default('get_time', Event(EventType.CURRENT_TIME, {'time': 1764000500}))
    assert run(api, 'login', key=ROOM)['role'] == 'admin'
    assert device.commands.called('send_login')[0].args[1] == 'room pw'
    assert db.get_room(ROOM)['last_login_role'] == 'admin'
    assert device.dm.rooms.can_post(ROOM)
    assert device.dm.rooms.next_timestamp(ROOM) > 1764000501
    assert db.repeater_summaries(ROOM) == []                # not added without save
    db.save_room_settings(ROOM, auto_login=True)
    run(api, 'logout', key=ROOM)
    assert not device.dm.rooms.can_post(ROOM) and db.get_room(ROOM)['auto_login'] is True


def test_a_guest_password_of_a_room_is_not_kept(api, node, device, db):
    room = Node(device, ROOM, 3, 'Room')
    room.takes_login(admin=False)
    got = run(api, 'login', key=ROOM, password='wrong', save=True)
    assert got['role'] == 'guest' and got['password_saved'] is False
    assert db.repeater_summaries(ROOM) == []


# -- secrets -------------------------------------------------------------------------------------------

SECRET = 'mArK3rS3cr3t'


def test_no_secret_anywhere(make_app, device, db, node, caplog, quick_silence):
    """Every sensitive kind with the secret in what is sent and in every
    reply, working and failing; only the owner's GET of a result shows it."""
    app = make_app(manager=device.dm, auth='on')
    owner, paired = token_client(app)
    owner.mc_app = app
    caplog.set_level(logging.DEBUG)
    caplog.set_level(logging.DEBUG, 'app')
    seen = []
    device.bus.subscribe(lambda t, p: seen.append((t, p)))
    hub = app.ws_hub
    hub.attach(device.bus)
    sockets = [WsClient(SimpleNamespace(role='owner'), f"device:{paired['device_id']}", 'owner')]
    for s in sockets:
        hub.register(s)
    cursor = db.event_cursor()
    node.takes_login()
    run(owner, 'login', password=SECRET, save=True)
    assert device.commands.called('send_login')[0].args[1] == SECRET
    device.dispatcher.on_wait = None
    failure(owner, 'login', password=SECRET)
    node.session()
    leaked = f'> {SECRET}'
    node.answers.update({
        f'password {SECRET}': f'password now: {SECRET}', f'set guest.password {SECRET}': 'OK',
        'get guest.password': leaked, f'set owner.info {SECRET}': f'Error {SECRET}',
        'region': f'Err {SECRET}', 'region save': f'Err {SECRET}', 'advert': f'OK {SECRET}',
        'neighbor.remove ab': f'OK {SECRET}', f'get {SECRET}': leaked})
    shown = [
        run(owner, 'settings.write', values={'password': SECRET, 'guest.password': SECRET,
                                             'owner.info': SECRET}),
        run(owner, 'settings.read', fields=['guest.password']),
        run(owner, 'regions.edit', action='save'), run(owner, 'action', action='flood_advert'),
        run(owner, 'neighbour_remove', prefix='ab'), run(owner, 'cli', command=f'get {SECRET}')]
    assert SECRET in str(shown[1]) and SECRET in str(shown[-1])
    assert SECRET not in str(shown[0]['fields']['password'])
    assert SECRET not in run(owner, 'cli', command=f'password {SECRET}')['reply']
    failure(owner, 'regions.read')
    failure(owner, 'cli', command=f'echo {SECRET}')
    device.commands.default('send_cmd', RuntimeError(f'broken {SECRET}'))
    failure(owner, 'cli', command=f'password {SECRET}')
    got = run(owner, 'settings.write', values={'guest.password': SECRET})
    assert got['fields']['guest.password']['error'] == 'failed'
    device.commands.default('send_cmd', node.send_cmd)
    assert sum(SECRET in text for text in node.sent) >= 5   # it really went out

    # error bodies
    bodies = []
    for kind, params in (
            ('login', {'password': SECRET * 2}), ('login', {'password': SECRET, 'save': SECRET}),
            ('settings.write', {'values': {'password': SECRET * 2}}),
            ('settings.write', {'values': {SECRET: 'x'}}),
            ('settings.write', {'values': {'tx': [SECRET]}}),
            ('settings.read', {'fields': [SECRET]}),
            ('cli', {'command': f'password {SECRET}\n'}), ('cli', {'command': SECRET * 20}),
            ('cli', {'command': {SECRET: 1}}), ('action', {'action': SECRET}),
            ('action', {'action': 'poweroff', 'confirm_name': SECRET})):
        if kind == 'cli' and params['command'] == f'password {SECRET}\n':
            params = {'command': f'password {SECRET}\nx'}
        bodies.append(start(owner, kind, 400, **params))
    for method, path, body in (
            ('post', '/repeaters', {'public_key': RPT, 'password': SECRET}),
            ('post', '/repeaters', {'public_key': RPT, 'password': SECRET * 2}),
            ('patch', f'/repeaters/{RPT}', {'password': SECRET * 2}),
            ('patch', f'/repeaters/{"0" * 64}', {'password': SECRET})):
        r = getattr(owner, method)(V1 + path, json=body)
        assert r.status_code >= 400
        bodies.append(r.get_json())
    assert SECRET not in json.dumps(bodies)

    # everywhere else
    assert any(r.levelno == logging.DEBUG and r.name.startswith('app.services.repeaters')
               for r in caplog.records)
    time.sleep(0.05)
    frames = [item[2] for s in sockets for item in s.get(0)[0]]
    assert any('repeater.settings.write' in (f or '') for f in frames)
    assert any('operation.progress' in (f or '') for f in frames)
    assert 'operation.result' not in str(frames)
    for name, text in {
            'ws': str(frames), 'bus': str(seen), 'socketio': str(device.socketio.emits),
            'events': json.dumps(db.read_events(cursor).events),
            'list': json.dumps(owner.get(f'{V1}/operations').get_json()),
            'repeaters': json.dumps(owner.get(f'{V1}/repeaters').get_json()),
            'messages': str(db.get_dm_messages(RPT)),
            'logs': '\n'.join(r.getMessage() + str(r.exc_info or '') for r in caplog.records
                              if not r.name.startswith('meshcore')),
            'log text': caplog.text}.items():
        assert SECRET not in text, name
    with db._connect() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' "
                                             "AND name != 'repeaters'")]
        dump = {t: str([tuple(r) for r in conn.execute(f'SELECT * FROM "{t}"')]) for t in tables}
    assert [t for t, text in dump.items() if SECRET in text] == []


def test_results_are_lost_to_a_revoked_device(make_app, device, db, node):
    app = make_app(manager=device.dm, auth='on')
    phone, paired = token_client(app)
    phone.mc_app = app
    other, _ = token_client(app)
    node.session()
    hub = app.ws_hub
    hub.attach(device.bus)
    principal = Principal('owner', 'token', device_id=paired['device_id'])
    socket = WsClient(principal, principal_key(principal), 'owner')
    hub.register(socket)
    # As app/api/v1/ws.py registers a live socket for the guard's revocations
    app.auth_guard.register_ws(
        'ws-1', principal, None, lambda: socket.request_close(4001, 'revoked'))
    under_way, gate = threading.Event(), threading.Event()
    node.answers['ver'] = '1.18'

    def slow(call):
        under_way.set()
        assert gate.wait(5)
        return node.send_cmd(call)
    device.commands.default('send_cmd', slow)
    cli = start(phone, 'cli', command='ver')
    assert under_way.wait(5)
    waiting = start(phone, 'status')
    app.auth.revoke_device(paired['device_id'])
    assert socket.closing and socket.closing[0] == 4001
    gate.set()
    for o in (cli, waiting):
        device.dm.operations.wait(o['id'], 10)
        assert phone.get(f"{V1}/operations/{o['id']}").status_code == 401
    done = other.get(f"{V1}/operations/{cli['id']}").get_json()['operation']
    assert done['state'] == 'succeeded' and done['result']          # it was on its way
    done = other.get(f"{V1}/operations/{waiting['id']}").get_json()['operation']
    assert done['error_type'] == 'Revoked'                          # and nothing after it
    assert device.commands.called('req_status_sync') == []
    assert 'operation.result' not in str(socket.get(0)[0])
    _, again = token_client(app)
    assert again['device_id'] != paired['device_id']                # ids are never reused


def test_the_older_kinds_still_work(api, node, device):
    device.commands.default('req_mma_sync', [])
    device.commands.default('req_acl_sync', [{'key': 'ab', 'perm': 3}])
    device.commands.default('req_owner_sync', {'owner': 'Marek'})
    for kind, result in (('mma', []), ('acl', [{'key': 'ab', 'perm': 3}]),
                         ('owner', {'owner': 'Marek'})):
        r = api.post(f'{V1}/operations', json={'kind': f'repeater.{kind}',
                                               'params': {'contact': 'Hilltop'}})
        done = finish(api, r.get_json()['operation'])
        assert done['state'] == 'succeeded' and done['result'] == result
    assert device.commands.called('req_mma_sync')[0].args[1:3] == (3600, 0)


# -- the security review ---------------------------------------------------------------------------------

@pytest.mark.parametrize('command', ['region load', ' region load x', 'ab|region load',
                                     'ż|region load', 'regions load', 'ab|cd| region load'])
def test_region_load_is_never_sent(api, node, device, command):
    node.session()
    error = start(api, 'cli', 400, command=command, confirm_name='Hilltop')
    assert 'swallows' in error['message'] and device.commands.calls == []


@pytest.mark.parametrize('command', [
    'poweroff', 'shutdown now', 'ab|poweroff', '  ab|shutdown', 'ż|poweroff', 'PowerOff', 'erase',
    'start ota', 'clkreboot', 'tempradio 869,62,8,8,5', 'set radio 869.5,62.5,8,8', 'set freq 1',
    'set prv.key ab'])
def test_commands_a_node_may_not_come_back_from_need_its_name(api, node, device, quick_silence,
                                                             command):
    node.session()
    start(api, 'cli', 400, command=command)
    start(api, 'cli', 400, command=command, confirm_name='Hill')
    assert device.commands.calls == []
    assert failure(api, 'cli', command=command, confirm_name='hilltop') == 'RadioTimeout'
    assert node.sent == [command.strip()]


@pytest.mark.parametrize('command', ['power', 'reboot', 'region', 'region save', 'set radio.rxgain on',
                                     'region put load', 'get radio'])
def test_other_commands_need_no_name(api, node, command):
    node.session()
    node.answers[command] = 'OK'
    assert run(api, 'cli', command=command)['reply'] == 'OK'


def room_with(device, db, own='old', listed=None):
    room = Node(device, ROOM, 3, 'Room')
    room.takes_login()
    room.answers['password n3w'] = 'password now: n3w'
    db.set_room_password(ROOM, own)
    db.save_room_settings(ROOM, auto_login=True)
    if listed:
        db.add_repeater(ROOM)
        db.set_repeater_password(ROOM, listed)
    return room


@pytest.mark.parametrize('listed, login, saved, own', [
    (None, None, None, 'updated'), ('old', None, 'updated', 'updated'),
    ('other', 'old', 'updated', 'updated'), ('other', None, 'updated', None),
    (None, 'other', None, None)])
def test_the_password_of_a_room_follows_when_it_is_the_one_in_use(api, node, device, db, listed,
                                                                 login, saved, own):
    room_with(device, db, listed=listed)
    run(api, 'login', key=ROOM, **({'password': login} if login else {}))
    got = run(api, 'settings.write', key=ROOM, values={'password': 'n3w'})
    assert (got['saved_password'], got['room_password'], got['warning']) == (saved, own, None)
    assert db.get_room_password(ROOM) == ('n3w' if own else 'old')
    assert db.get_room(ROOM)['auto_login'] is True


def test_a_room_password_that_cannot_be_stored_ends_auto_login(api, node, device, db, monkeypatch):
    room_with(device, db)
    run(api, 'login', key=ROOM)

    def broken(*a):
        raise RuntimeError('disk full')
    monkeypatch.setattr(db, 'set_room_password', broken)
    got = run(api, 'settings.write', key=ROOM, values={'password': 'n3w'})
    assert (got['room_password'], got['warning']) == ('not_stored', 'auto_login_off')
    assert db.get_room(ROOM)['auto_login'] is False


def test_an_unanswered_field_ends_the_batch(api, node, db, quick_silence):
    """Its reply may still come: it must not be taken for the next one's."""
    node.session()
    node.answers['set tx 5'] = 'OK'
    got = run(api, 'settings.write', values={'lat': 1, 'tx': 5, 'password': 'n3w'})['fields']
    assert {n: f['error'] for n, f in got.items()} == {
        'lat': 'radio_timeout', 'tx': 'not_tried', 'password': 'not_tried'}
    assert node.sent == ['set lat 1']


LATE = {'type': 'PRIV', 'pubkey_prefix': RPT[:12], 'txt_type': 1, 'text': '> hunter2',
        'sender_timestamp': 1764000000, 'path_len': 1}


def test_a_late_reply_is_dropped_after_a_console_command_too(api, node, device, db, quick_silence):
    node.session()
    assert failure(api, 'cli', command='get guest.password') == 'RadioTimeout'
    assert device.dm.repeater_cmd('Hilltop', 'ver')['success']
    device.receive(Event(EventType.CONTACT_MSG_RECV, dict(LATE)))
    assert db.get_dm_messages(RPT) == []


def test_nothing_is_dropped_when_nothing_was_sent(api, node, device, quick_silence):
    """Refused, not allowed, or answered: later texts are the console's."""
    node.session()
    late = device.dm.repeaters
    device.commands.reply('send_cmd', REFUSED)
    assert failure(api, 'cli', command='ver') == 'RadioRejected'
    assert not late.offer_cli_reply(RPT[:12], 'x')
    node.answers['ver'] = '1.18'
    run(api, 'cli', command='ver')
    assert not late.offer_cli_reply(RPT[:12], 'x')
    late.lock.acquire()
    op = start(api, 'cli', command='ver')
    late.drop_session(RPT)
    late.lock.release()
    assert finish(api, op)['error_type'] == 'LoginRequired'
    assert not late.offer_cli_reply(RPT[:12], 'x')
    node.session()
    assert failure(api, 'cli', command='nothing') == 'RadioTimeout'
    assert late.offer_cli_reply(RPT[:12], 'x')


@pytest.mark.parametrize('reply, outcome', [
    ('Unknown command', 'unsupported'), ('1.18', 'failed'), ('', 'failed'),
    ('password now: x', 'failed'), ('home is now pl', 'failed'), ('Err - not found', 'refused')])
def test_only_known_replies_count_as_applied(api, node, reply, outcome):
    node.session()
    node.answers.update({'region save': reply, 'region put kra de': reply,
                         'region denyf kra': 'OK'})
    got = run(api, 'regions.edit', action='save')
    assert (got['outcome'], got['unsaved']) == (outcome, False)
    got = run(api, 'regions.edit', action='move', name='kra', parent='de')
    assert (got['outcome'], got['unsaved']) == (outcome, False)
    # A reply nobody knows: the move may be done, so flood is denied again
    unsure = outcome == 'failed'
    assert node.sent[-1] == ('region denyf kra' if unsure else 'region put kra de')
    assert got['flood_restored'] is (True if unsure else None)


@pytest.mark.parametrize('denied, error', [(True, 'RadioTimeout'), (False, 'FloodUnsure')])
def test_a_move_without_an_answer(api, node, monkeypatch, denied, error):
    from app.services.repeaters import RepeaterService
    monkeypatch.setattr(RepeaterService, '_wait_reply',
                        staticmethod(lambda event, seconds, call: event.is_set()))
    node.session()
    if denied:
        node.answers['region denyf kra'] = 'OK'
    assert failure(api, 'regions.edit', action='move', name='kra', parent='de') == error
    assert node.sent[:3] == ['region', 'region put kra de', 'region denyf kra']


@pytest.mark.parametrize('action, name, command, reply, outcome', [
    ('set_home', 'pl', 'region home pl', ' home is now pl', 'applied'),
    ('set_home', 'pl', 'region home pl', 'OK', 'failed'),
    ('set_default', 'pl', 'region default pl', ' default scope is now pl', 'applied'),
    ('set_default', 'pl', 'region default pl', ' default scope is now <null>', 'failed'),
    ('clear_default', None, 'region default <null>', ' default scope is now pl', 'failed'),
])
def test_replies_of_home_and_default(api, node, action, name, command, reply, outcome):
    node.session()
    node.answers[command] = reply
    assert run(api, 'regions.edit', action=action, name=name)['outcome'] == outcome


@pytest.mark.parametrize('tree, outcome', [('Unknown command', 'unsupported'), ('OK', 'failed')])
def test_a_move_without_a_tree_sends_nothing(api, node, tree, outcome):
    node.session()
    node.answers['region'] = tree
    assert run(api, 'regions.edit', action='move', name='kra', parent='de')['outcome'] == outcome
    assert node.sent == ['region']
    assert failure(api, 'regions.read') == 'RepeaterRefused'


@pytest.mark.parametrize('change, error', [('radio', 'RadioChanged'), ('session', 'LoginRequired')])
def test_regions_read_tells_what_happened_in_between(api, node, device, change, error):
    node.session()
    real = node.send_cmd

    def send(call):
        reply = real(call)
        if change == 'radio':
            device.dm.device.radio_key = OTHER_RADIO
        else:
            device.dm.repeaters.drop_session(RPT)
        return reply
    device.commands.default('send_cmd', send)
    assert failure(api, 'regions.read') == error
    assert node.sent == ['region']


def test_regions_read_can_be_cancelled_in_between(api, node, device):
    node.session()
    del node.answers['region default']
    op = start(api, 'regions.read')
    deadline = time.monotonic() + 5
    while 'region default' not in node.sent and time.monotonic() < deadline:
        time.sleep(0.01)
    api.post(f"{V1}/operations/{op['id']}/cancel")
    assert finish(api, op)['state'] == 'cancelled'


def test_an_answer_that_may_be_to_an_earlier_login_saves_nothing(api, node, device, db):
    answer = node.takes_login() or device.dispatcher.on_wait
    device.dispatcher.on_wait = None
    assert failure(api, 'login', password='first') == 'RadioTimeout'
    device.dispatcher.on_wait = answer
    got = run(api, 'login', password='second', save=True)
    assert (got['password_saved'], got['warning']) == (False, 'not_saved')
    assert db.get_repeater(RPT)['password'] == ''
    assert device.dm.repeaters.opened_with(RPT, 'second') is False
    device.clock.advance(service.LATE_REPLY + 1)
    got = run(api, 'login', password='second', save=True)
    assert (got['password_saved'], got['warning']) == (True, None)
    assert device.dm.repeaters.opened_with(RPT, 'second')


def test_the_same_password_can_be_told(api, node, device, db):
    answer = node.takes_login() or device.dispatcher.on_wait
    device.dispatcher.on_wait = None
    assert failure(api, 'login', password='pw') == 'RadioTimeout'
    device.dispatcher.on_wait = answer
    assert run(api, 'login', password='pw', save=True)['password_saved'] is True


@pytest.mark.parametrize('how', ['revoked', 'role', 'session'])
def test_a_revoked_starter_sends_nothing_more(make_app, device, db, node, how):
    app = make_app(manager=device.dm, auth='on')
    other, paired = token_client(app)
    other.mc_app = app
    if how == 'session':
        starter = app.test_client()
        sid = app.auth.create_session('127.0.0.1', 'pytest')
        starter.set_cookie(app.auth_guard.cookie_name, sid)
        starter.environ_base['HTTP_X_CSRF_TOKEN'] = app.auth.csrf_token(sid)
    else:
        starter, paired = token_client(app)
    node.session()
    node.answers.update({'set lat 1': 'OK', 'set tx 5': 'OK'})
    gate, sent, real, progress = threading.Event(), threading.Event(), node.send_cmd, []
    device.bus.subscribe(lambda t, p: progress.append((p['info']['field'], p['info']['status'])),
                         topics=['operation.progress'])

    def send(call):
        sent.set()
        assert gate.wait(5)
        return real(call)
    device.commands.default('send_cmd', send)
    op = start(starter, 'settings.write', values={'lat': 1, 'tx': 5})
    assert sent.wait(5)
    if how == 'session':
        app.auth.logout(sid)
    elif how == 'role':
        app.auth.repo.update_device(paired['device_id'], role='viewer')
    else:
        app.auth.revoke_device(paired['device_id'])
    gate.set()
    done = finish(other, op)
    assert (done['state'], done['error_type']) == ('failed', 'Revoked')
    assert node.sent == ['set lat 1']
    assert progress == [('lat', 'applied'), ('tx', 'not_tried')]


def test_an_owner_who_still_is_one_goes_on(make_app, device, node):
    app = make_app(manager=device.dm, auth='on')
    owner, _ = token_client(app)
    owner.mc_app = app
    node.session()
    node.answers.update({'set lat 1': 'OK', 'set tx 5': 'OK'})
    assert {f['status'] for f in run(owner, 'settings.write', values={'lat': 1, 'tx': 5})[
        'fields'].values()} == {'applied'}


@pytest.mark.parametrize('code, limit', [(None, 159), (11, 159), (13, 160), (14, 160)])
def test_a_command_fits_the_frames_of_the_radio(api, node, device, quick_silence, code, limit):
    node.session()
    device.dm._fw_ver_code = code
    assert failure(api, 'cli', command='x' * limit) == 'RadioTimeout'
    start(api, 'cli', 400, command='x' * (limit + 1))


def test_settings_the_node_would_store_wrong_send_nothing(api, node, device):
    node.session()
    for values in ({'owner.info': 'x' * 120}, {'flood.max': 300}, {'tx': '200'}):
        start(api, 'settings.write', 400, values=values)
    assert device.commands.calls == []
    node.answers['set owner.info ' + 'x' * 119] = 'OK'
    assert run(api, 'settings.write', values={'owner.info': 'x' * 119})[
        'fields']['owner.info']['status'] == 'applied'


@pytest.mark.parametrize('field, value', [
    ('tx', float('nan')), ('tx', float('inf')), ('lat', 'NaN'), ('lon', '-inf'),
    ('radio', '869.5,nan,8,8'), ('name', float('nan'))])
def test_numbers_are_finite(api, node, device, field, value):
    node.session()
    start(api, 'settings.write', 400, values={field: value})
    assert device.commands.calls == []


def test_names_may_look_like_no_number():
    assert rules.check_setting('name', 'Nancy') == 'set name Nancy'
    assert rules.check_setting('owner.info', 'info') == 'set owner.info info'
    assert rules.check_setting('loop.detect', 'minimal') == 'set loop.detect minimal'


def test_rules():
    assert rules.applied_status('tx', '5', 'password now: x') == ('failed', 'unexpected_reply')
    assert rules.applied_status('tx', '5', '') == ('failed', 'empty_reply')
    assert rules.check_setting('owner.info', '') == 'set owner.info '
    assert repeater_admin._code(RuntimeError()) == 'failed'
