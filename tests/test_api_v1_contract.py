"""R16: the /api/v1 contract (app/api/v1/openapi.py, docs/v3/openapi-v1.json).

- route parity: every /api/v1 rule in the url_map is documented, and back;
- the document is self-consistent ($refs resolve, operationIds unique) and its
  ``x-mc-role`` per operation matches app/auth/roles.py;
- the committed snapshot equals the served document (MC_UPDATE_SNAPSHOTS=1
  rewrites it);
- a case table drives the real app and validates every answer against the
  documented response schema (Draft 2020-12, ``nullable`` turned into type
  lists, objects closed with additionalProperties: false unless the document
  says otherwise, so an undocumented field fails);
- a coverage guard: every documented (operation, status) has a case, or a
  reason in ``NOT_COVERED``.

Adding an endpoint: document it in openapi.py and add rows to ``CASES``. The
401 (anonymous), 403 (viewer on an owner route) and 409 (/auth while
MC_AUTH=off) rows are generated from the document.
"""

import copy
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')
jsonschema = pytest.importorskip('jsonschema')

from app.api.v1 import openapi  # noqa: E402
from app.auth import roles  # noqa: E402

SNAPSHOT = Path(__file__).resolve().parents[1] / 'docs' / 'v3' / 'openapi-v1.json'
UPDATE = os.environ.get('MC_UPDATE_SNAPSHOTS') == '1'
PASSWORD = 'owner password 1'
METHODS = ('get', 'post', 'put', 'patch', 'delete')

DOC = openapi.build()


def flask_to_openapi(rule: str) -> str:
    return re.sub(r'<(?:[^:<>]+:)?([^<>]+)>', r'{\1}', rule)


def operations(doc=DOC):
    """(method, path, operation) for every documented operation."""
    for path, item in doc['paths'].items():
        for method in METHODS:
            if method in item:
                yield method, path, item[method]


def v1_rules(app):
    """{(method, openapi path): flask rule} of the app's /api/v1 routes."""
    found = {}
    for rule in app.url_map.iter_rules():
        if rule.rule.startswith('/api/v1/'):
            for method in rule.methods - {'HEAD', 'OPTIONS'}:
                found[(method.lower(), flask_to_openapi(rule.rule))] = rule.rule
    return found


# ---------------------------------------------------------------- the document

def test_route_parity(app):
    routes = set(v1_rules(app))
    documented = {(m, p) for m, p, _ in operations()}
    assert sorted(routes - documented) == [], 'v1 routes missing from app/api/v1/openapi.py'
    assert sorted(documented - routes) == [], 'documented operations with no route'


def test_refs_resolve_and_operation_ids_are_unique():
    def walk(node):
        if isinstance(node, dict):
            for k, v in node.items():
                if k == '$ref':
                    yield v
                else:
                    yield from walk(v)
        elif isinstance(node, list):
            for v in node:
                yield from walk(v)

    for target in set(walk(DOC)):
        assert target.startswith('#/'), target
        node = DOC
        for part in target[2:].split('/'):
            assert part in node, f'unresolved $ref {target}'
            node = node[part]
    ids = [o['operationId'] for _, _, o in operations()]
    assert len(ids) == len(set(ids))
    for _, path, o in operations():
        names = set(re.findall(r'{([^}]+)}', path))
        assert names == {p['name'] for p in o.get('parameters', []) if p['in'] == 'path'}, path


def expected_role(method: str, flask_rule: str) -> str:
    key = roles.rule_key(method.upper(), flask_rule)
    if key in roles.PUBLIC:
        return 'public'
    if method == 'get':
        return 'viewer' if key in roles.VIEWER_READ else 'owner'
    if key in roles.SELF_WRITE:
        return 'viewer'
    return 'viewer_send' if key in roles.VIEWER_SEND else 'owner'


def test_documented_roles_match_the_policy(app):
    rules = v1_rules(app)
    wrong = [(m, p, o['x-mc-role'], expected_role(m, rules[(m, p)]))
             for m, p, o in operations() if (m, p) in rules
             and o['x-mc-role'] != expected_role(m, rules[(m, p)])]
    assert wrong == []
    for m, p, o in operations():
        assert (o['x-mc-role'] == 'public') == (o.get('security') == []), (m, p)


def test_snapshot_matches_the_document():
    if UPDATE:
        SNAPSHOT.write_text(json.dumps(DOC, indent=2, sort_keys=True, ensure_ascii=False) + '\n',
                            encoding='utf-8', newline='\n')
        return
    assert SNAPSHOT.exists(), 'no snapshot; run with MC_UPDATE_SNAPSHOTS=1'
    assert json.loads(SNAPSHOT.read_text(encoding='utf-8')) == DOC, \
        'docs/v3/openapi-v1.json is stale; run with MC_UPDATE_SNAPSHOTS=1'


def test_served_document_is_the_module(client):
    resp = client.get('/api/v1/openapi.json')
    assert resp.status_code == 200 and resp.get_json() == DOC


# ---------------------------------------------------------------- schema checks

def to_json_schema(node):
    """OpenAPI 3.0 schema -> JSON Schema 2020-12, strict about unknown fields."""
    if isinstance(node, list):
        return [to_json_schema(v) for v in node]
    if not isinstance(node, dict):
        return node
    node = {k: to_json_schema(v) for k, v in node.items()}
    if '$ref' in node:
        node['$ref'] = node['$ref'].replace('#/components/schemas/', '#/$defs/')
    if 'properties' in node and 'additionalProperties' not in node:
        node['additionalProperties'] = False
    if node.pop('nullable', False):
        if 'enum' in node:
            node['enum'] = [v for v in node['enum'] if v is not None] + [None]
        if 'type' in node and 'allOf' not in node:
            node['type'] = [node['type'], 'null']
        else:
            node = {'anyOf': [{'type': 'null'}, node]}
    return node


DEFS = to_json_schema(DOC['components']['schemas'])


def matches_schema(name: str, value):
    """``value`` is what the component schema says; unknown fields are refused."""
    jsonschema.Draft202012Validator({'$ref': f'#/$defs/{name}', '$defs': DEFS}).validate(value)


def response_schema(method: str, path: str, status: int) -> dict:
    responses = DOC['paths'][path][method]['responses']
    resp = responses.get(str(status))
    assert resp is not None, f'{method.upper()} {path} does not document {status}'
    if '$ref' in resp:
        resp = DOC['components']['responses'][resp['$ref'].rsplit('/', 1)[1]]
    schema = to_json_schema(resp['content']['application/json']['schema'])
    return {**schema, '$defs': DEFS}


def validate(method: str, path: str, status: int, body):
    schema = response_schema(method, path, status)
    jsonschema.Draft202012Validator.check_schema(schema)
    errors = sorted(jsonschema.Draft202012Validator(schema).iter_errors(body), key=str)
    assert not errors, '\n'.join(f'{list(e.absolute_path)}: {e.message}' for e in errors[:5])


def test_the_converter():
    s = to_json_schema({'type': 'object', 'properties': {
        'a': {'type': 'string', 'nullable': True, 'enum': ['x']},
        'b': {'nullable': True, 'allOf': [{'$ref': '#/components/schemas/Error'}]}}})
    assert s['additionalProperties'] is False
    assert s['properties']['a'] == {'type': ['string', 'null'], 'enum': ['x', None]}
    assert s['properties']['b']['anyOf'][0] == {'type': 'null'}
    assert s['properties']['b']['anyOf'][1]['allOf'][0]['$ref'] == '#/$defs/Error'


def test_validation_is_strict():
    good = {'error': {'code': 'x', 'message': 'y'}}
    validate('get', '/api/v1/auth/devices', 401, good)
    for bad in ({'error': {'code': 'x'}}, {'error': {'code': 'x', 'message': 'y', 'extra': 1}},
                {'success': False, 'error': 'x'}):
        with pytest.raises(AssertionError):
            validate('get', '/api/v1/auth/devices', 401, bad)


# ---------------------------------------------------------------- the case table

@dataclass
class Case:
    """One request and the status it must answer with.

    ``who``: anon | owner (browser session) | owner_token | viewer (token) |
    auth_off (MC_AUTH=off, everyone is the owner). ``url`` defaults to the
    path with its parameters from ``ctx.vars``; ``setup(ctx)`` runs first and
    may fill ``ctx.vars``. ``radio`` builds the app on the connected fake radio.
    ``check(ctx, body)`` returns truthy when the body is right beyond its schema.
    """
    method: str
    path: str
    status: int
    who: str = 'owner'
    json: Any = None
    url: Optional[str] = None
    setup: Optional[Callable] = None
    check: Optional[Callable] = None
    radio: bool = False
    name: str = ''
    headers: Optional[Dict[str, str]] = None

    @property
    def id(self):
        return f'{self.method} {self.path} {self.status} {self.who}{" " + self.name if self.name else ""}'


@dataclass
class Ctx:
    app: Any
    db: Any
    client: Any = None
    device: Any = None
    vars: Dict[str, str] = field(default_factory=dict)

    def pair(self, role='viewer', name='paired') -> int:
        return self.app.auth.pair_with_password(PASSWORD, name, role=role)['device_id']


# A value every path converter accepts: the guard rows only need a route match.
PARAM_SAMPLES = {'device_id': '1', 'path_id': '1'}
DEFAULT_PARAM = '1'

V1 = '/api/v1'


def _pair_device(ctx):
    ctx.vars['device_id'] = str(ctx.pair())


def _issue_code(ctx):
    ctx.app.auth.create_pairing_code('viewer', 'phone')


def _some_events(ctx):
    """An owner-only event, then a read marker on a channel."""
    ctx.vars['start'] = ctx.db.event_cursor()
    ctx.db.upsert_channel(1, '#test', 'aa' * 16)
    ctx.db.add_repeater('ab' * 32)
    ctx.db.mark_read('chan_1', 100)


def _demo_on(ctx):
    """As if started with MC_DEMO (the app is built per case)."""
    ctx.app.auth.demo = True
    ctx.app.auth_guard.demo = True


def _issued_code(ctx):
    ctx.vars['code'] = ctx.app.auth.create_pairing_code('viewer', 'phone')['code']


from tests.fakes import LOST, REFUSED  # noqa: E402
from tests.fakes import contact as fake_contact  # noqa: E402


CONTACT_PK = 'c1' * 32


def _conversations(ctx):
    """A channel with two messages, a contact with a DM each way."""
    from app.domain.ids import channel_id
    db = ctx.db
    db.upsert_channel(1, '#test', 'aa' * 16)
    cid = channel_id('aa' * 16, '#test')
    first = db.insert_channel_message(1, 'Kosu', 'hello', 1000, raw_json='{"x": 1}')
    second = db.insert_channel_message(1, 'Me', 'hi', 1001, is_own=True)
    db.upsert_contact(CONTACT_PK, 'Kosu', type=1, adv_lat=52.1, adv_lon=21.0)
    dm_in = db.insert_direct_message(CONTACT_PK, 'in', 'psst', 1002)
    db.insert_direct_message(CONTACT_PK, 'out', 'yes', 1003)
    db.set_device_info('ee' * 32, 'MarWoj', '{"adv_lat": 52.0, "adv_lon": 21.0, "tx_power": 22}')
    ctx.vars.update(cid=cid, conv=f'c:{cid}', pk=CONTACT_PK, dconv=f'd:{CONTACT_PK}',
                    cm=f'cm:{first}', cm2=f'cm:{second}', dm=f'dm:{dm_in}')


def _profiles(ctx):
    """_conversations plus a profile on 'ping': of the channel's two unread
    messages from others one passes it."""
    _conversations(ctx)
    ctx.db.insert_channel_message(1, 'Kosu', 'ping all', 1004)
    ctx.db.set_setting_json('notification_profiles', [
        {'id': 'p1', 'name': 'Pings', 'match': 'any', 'rules': [{'type': 'text', 'value': 'ping'}]}])


def _radio_replies(reply):
    def setup(ctx):
        _conversations(ctx)
        ctx.device.commands.reply('send_chan_msg', reply)
    return setup


def _sent_before(ctx):
    _conversations(ctx)
    r = ctx.client.post(f"{V1}/conversations/{ctx.vars['conv']}/messages",
                        json={'text': 'hi', 'client_id': 'a-1'})
    assert r.status_code == 201


def _sent_and_deleted(ctx):
    _sent_before(ctx)
    ctx.db.delete_channel_messages(1)


def _missed(ctx):
    _conversations(ctx)
    ctx.vars['start'] = ctx.db.event_cursor()
    ctx.db.insert_channel_message(1, 'Kosu', 'missed', 1004)


def _viewers_send(ctx):
    _conversations(ctx)
    ctx.app.auth.set_viewer_can_send(True)


def _operation(cancellable=False, finished=False):
    """An operation in the registry: still running (until 3 s pass) or done."""
    import threading

    def setup(ctx):
        gate = threading.Event()
        ops = ctx.app.device_manager.operations
        op = ops.submit('path.trace', '01', lambda o: {'hops': 1} if finished else gate.wait(3),
                        cancellable=cancellable)
        if finished:
            ops.wait(op.id, 5)
        ctx.vars['op'] = op.id
    return setup


ROOM_PK = 'e448c6c57203' + 'ab' * 26
HIDDEN_PK = 'e5' * 32


def _rooms(ctx):
    """_conversations plus a room shared with viewers (read, a saved password,
    one post by Kosu) and a hidden one."""
    _conversations(ctx)
    db = ctx.db
    db.upsert_contact(ROOM_PK, 'Room', type=3)
    db.upsert_contact(HIDDEN_PK, 'Hidden', type=3)
    db.save_room_settings(ROOM_PK, viewers='read')
    db.set_room_password(ROOM_PK, 'room secret')
    post = db.insert_direct_message(ROOM_PK, 'in', 'hello room', 1010, txt_type=2,
                                    author_prefix=CONTACT_PK[:8])
    ctx.vars.update(room=ROOM_PK, hidden=HIDDEN_PK, rconv=f'd:{ROOM_PK}', post=f'dm:{post}')


def _room_radio(viewers='read', acl=None, viewer_send=False):
    """_rooms with the room on the fake radio; ``acl``: a session with that role."""
    def setup(ctx):
        _rooms(ctx)
        ctx.db.save_room_settings(ROOM_PK, viewers=viewers)
        ctx.device.mc.add(fake_contact(ROOM_PK, 'Room', type=3))
        if acl is not None:
            ctx.device.dm.repeaters.sessions[ROOM_PK] = {'permissions': 0, 'acl_permissions': acl}
        if viewer_send:
            ctx.app.auth.set_viewer_can_send(True)
    return setup


def _login_finished(ctx, b):
    ops = ctx.app.device_manager.operations
    op = ops.wait(b['operation']['id'], 10)
    return b['operation']['kind'] == 'room.login' and b['operation']['target'] == ROOM_PK \
        and op.state == 'failed' and 'room secret' not in str(ops.result(op.id))


def _radio_answers(ctx):
    dm = ctx.device.dm
    dm.probes.trace = lambda path, op: {'path': path}
    dm.telemetry.self_telemetry = lambda: {'lpp': []}


CASES = [
    # -- server -----------------------------------------------------------------
    Case('GET', f'{V1}/server', 200, 'anon',
         check=lambda ctx, b: (b['auth']['enabled'] and not b['auth']['setup_required']
                               and b['instance'] == ctx.app.instance_keys.instance_id)),
    Case('GET', f'{V1}/server', 200, 'auth_off', name='auth off',
         check=lambda ctx, b: b['auth'] == {'enabled': False, 'setup_required': False,
                                            'demo': False, 'methods': [],
                                            'token_header': 'X-MC-Token'}),
    Case('GET', f'{V1}/openapi.json', 200, 'anon'),
    # -- auth -------------------------------------------------------------------
    Case('POST', f'{V1}/auth/pair', 201, 'anon', setup=_issued_code,
         json=lambda ctx: {'code': ctx.vars['code'], 'device_name': 'Pixel'}),
    Case('POST', f'{V1}/auth/pair', 401, 'anon', json={'code': 'NOPE0-NOPE0'}),
    Case('POST', f'{V1}/auth/token', 201, 'anon', json={'password': PASSWORD, 'role': 'viewer'}),
    Case('POST', f'{V1}/auth/token', 400, 'anon', json={'password': PASSWORD, 'role': 'root'}),
    Case('POST', f'{V1}/auth/token', 401, 'anon', json={'password': 'wrong'}),
    Case('POST', f'{V1}/auth/demo-device', 201, 'anon', setup=_demo_on,
         json={'device_name': 'Pixel'}, check=lambda ctx, b: b['role'] == 'viewer'),
    Case('POST', f'{V1}/auth/demo-device', 404, 'anon', json={'device_name': 'Pixel'}),
    # revision 8: app sign-on code (device tokens; anonymous demo visitor 403)
    Case('POST', f'{V1}/auth/web-session-code', 201, 'owner_token', json={},
         check=lambda ctx, b: len(b['code']) >= 40 and b['expires_in'] == 60
         and b['signin_path'] == '/auth/app-signin'),
    Case('POST', f'{V1}/auth/web-session-code', 201, 'viewer', name='viewer', json={}),
    Case('POST', f'{V1}/auth/web-session-code', 403, 'owner', name='browser session', json={},
         check=lambda ctx, b: b['error']['code'] == 'token_required'),
    Case('POST', f'{V1}/auth/web-session-code', 201, 'auth_off', name='auth off', json={}),
    Case('POST', f'{V1}/auth/web-session-code', 403, 'anon', name='demo visitor',
         setup=_demo_on, json={}, check=lambda ctx, b: b['error']['code'] == 'token_required'),
    Case('GET', f'{V1}/auth/me', 200, 'owner'),
    Case('GET', f'{V1}/auth/me', 200, 'viewer', name='viewer'),
    Case('GET', f'{V1}/auth/me', 200, 'auth_off', name='auth off'),
    Case('GET', f'{V1}/auth/devices', 200, 'owner', setup=_pair_device),
    Case('PATCH', f'{V1}/auth/devices/{{device_id}}', 200, 'owner', setup=_pair_device,
         json={'name': 'renamed'}),
    Case('PATCH', f'{V1}/auth/devices/{{device_id}}', 400, 'owner', setup=_pair_device,
         json={'role': 'root'}),
    Case('PATCH', f'{V1}/auth/devices/{{device_id}}', 404, 'owner', url=f'{V1}/auth/devices/999',
         json={'name': 'x'}),
    Case('DELETE', f'{V1}/auth/devices/{{device_id}}', 200, 'owner', setup=_pair_device),
    Case('DELETE', f'{V1}/auth/devices/{{device_id}}', 404, 'owner',
         url=f'{V1}/auth/devices/999'),
    Case('POST', f'{V1}/auth/devices/revoke-all', 200, 'owner', setup=_pair_device),
    Case('POST', f'{V1}/auth/pairing-codes', 201, 'owner', json={'role': 'viewer'}),
    Case('POST', f'{V1}/auth/pairing-codes', 400, 'owner', json={'role': 'root'}),
    Case('GET', f'{V1}/auth/pairing-codes/current', 200, 'owner', name='none'),
    Case('GET', f'{V1}/auth/pairing-codes/current', 200, 'owner', setup=_issue_code,
         name='pending', check=lambda ctx, b: b['pairing']['state'] == 'pending'),
    Case('DELETE', f'{V1}/auth/pairing-codes/current', 200, 'owner', setup=_issue_code),
    Case('PUT', f'{V1}/auth/password', 200, 'owner',
         json={'current': PASSWORD, 'new': 'another password 2'}),
    Case('PUT', f'{V1}/auth/password', 400, 'owner', json={'current': PASSWORD, 'new': 'short'}),
    Case('PUT', f'{V1}/auth/password', 401, 'owner', name='wrong current',
         json={'current': 'wrong', 'new': 'another password 2'}),
    Case('GET', f'{V1}/auth/settings', 200, 'owner'),
    Case('PUT', f'{V1}/auth/settings', 200, 'owner', json={'viewer_can_send': True}),
    Case('PUT', f'{V1}/auth/settings', 400, 'owner', json={'viewer_can_send': 'yes'}),
    Case('POST', f'{V1}/auth/sessions/logout-others', 200, 'owner'),
    Case('GET', f'{V1}/auth/me', 200, 'owner_token', name='token'),
    # -- sync -------------------------------------------------------------------
    Case('GET', f'{V1}/sync', 200, 'owner', name='no cursor',
         check=lambda ctx, b: b['resync_required'] and b['events'] == []),
    Case('GET', f'{V1}/sync', 200, 'viewer', name='events', setup=_some_events,
         url=f'{V1}/sync?since={{start}}',
         check=lambda ctx, b: 'repeater.changed' not in [e['type'] for e in b['events']]
         and b['events'][-1]['type'] == 'read_marker.moved'
         and b['events'][-1]['conversation'].startswith('c:')
         and b['cursor'] == ctx.db.event_cursor()),
    Case('GET', f'{V1}/sync', 200, 'auth_off', name='auth off', setup=_some_events,
         url=f'{V1}/sync?since={{start}}&limit=1',
         check=lambda ctx, b: len(b['events']) == 1 and b['more']),
    Case('GET', f'{V1}/sync', 400, 'owner', url=f'{V1}/sync?limit=0'),
    # -- read model -------------------------------------------------------------
    Case('GET', f'{V1}/conversations', 200, 'viewer', setup=_conversations,
         check=lambda ctx, b: {c['id'] for c in b['conversations']}
         == {ctx.vars['conv'], ctx.vars['dconv']}
         and next(c for c in b['conversations'] if c['kind'] == 'direct')['unread_count'] == 1),
    Case('GET', f'{V1}/conversations/{{conversation_id}}', 200, 'viewer', setup=_conversations,
         url=f'{V1}/conversations/{{conv}}',
         check=lambda ctx, b: b['conversation']['last_message']['id'] == ctx.vars['cm2']
         and b['conversation']['unread_count'] == 1),
    Case('GET', f'{V1}/conversations/{{conversation_id}}', 200, 'owner', setup=_conversations,
         url=f'{V1}/conversations/{{dconv}}', name='direct',
         check=lambda ctx, b: b['conversation']['last_message']['delivery']['status']
         == 'pending'),
    Case('GET', f'{V1}/conversations/{{conversation_id}}', 404, 'viewer',
         url=f'{V1}/conversations/c:k0000000000000000'),
    Case('GET', f'{V1}/conversations/{{conversation_id}}/messages', 200, 'viewer',
         setup=_conversations, url=f'{V1}/conversations/{{conv}}/messages?limit=1',
         check=lambda ctx, b: [m['id'] for m in b['messages']] == [ctx.vars['cm2']]
         and b['has_more']),
    Case('GET', f'{V1}/conversations/{{conversation_id}}/messages', 200, 'viewer',
         setup=_conversations, url=f'{V1}/conversations/{{conv}}/messages?before={{cm2}}',
         name='before',
         check=lambda ctx, b: [m['id'] for m in b['messages']] == [ctx.vars['cm']]
         and not b['has_more']),
    Case('GET', f'{V1}/conversations/{{conversation_id}}/messages', 400, 'viewer',
         setup=_conversations, url=f'{V1}/conversations/{{conv}}/messages?before={{dm}}'),
    Case('GET', f'{V1}/conversations/{{conversation_id}}/messages', 404, 'viewer',
         url=f'{V1}/conversations/d:{"0" * 64}/messages'),
    Case('GET', f'{V1}/messages', 200, 'viewer', setup=_conversations,
         url=f'{V1}/messages?ids={{dm}},{{cm}},cm:999',
         check=lambda ctx, b: [m['id'] for m in b['messages']] == [ctx.vars['dm'], ctx.vars['cm']]),
    Case('GET', f'{V1}/messages', 400, 'viewer', url=f'{V1}/messages?ids=x:1'),
    Case('GET', f'{V1}/messages/{{message_id}}', 200, 'viewer', setup=_conversations,
         url=f'{V1}/messages/{{cm}}',
         check=lambda ctx, b: b['message']['sender'] == 'Kosu' and b['message']['text'] == 'hello'),
    Case('GET', f'{V1}/messages/{{message_id}}', 404, 'viewer', url=f'{V1}/messages/cm:999'),
    Case('GET', f'{V1}/contacts', 200, 'viewer', setup=_conversations,
         check=lambda ctx, b: b['contacts'][0]['public_key'] == CONTACT_PK),
    Case('GET', f'{V1}/contacts', 400, 'viewer', url=f'{V1}/contacts?limit=0'),
    Case('GET', f'{V1}/contacts/{{public_key}}', 200, 'viewer', setup=_conversations,
         url=f'{V1}/contacts/{CONTACT_PK}',
         check=lambda ctx, b: b['contact']['lat'] == 52.1),
    Case('GET', f'{V1}/contacts/{{public_key}}', 404, 'viewer', url=f'{V1}/contacts/{"0" * 64}'),
    Case('GET', f'{V1}/channels', 200, 'viewer', setup=_conversations,
         check=lambda ctx, b: b['channels'] == [{'id': ctx.vars['cid'], 'slot': 1,
                                                 'name': '#test', 'conversation': ctx.vars['conv'],
                                                 'region': None, 'is_public': False}]),
    Case('GET', f'{V1}/channels/{{channel_id}}', 200, 'viewer', setup=_conversations,
         url=f'{V1}/channels/{{cid}}'),
    Case('GET', f'{V1}/channels/{{channel_id}}', 404, 'viewer', url=f'{V1}/channels/nope'),
    Case('GET', f'{V1}/device', 200, 'viewer', setup=_conversations,
         check=lambda ctx, b: b['device']['name'] == 'MarWoj' and b['device']['tx_power'] == 22
         and b['device']['connected'] is False and b['device']['lat'] is None),
    Case('GET', f'{V1}/device', 200, 'owner', setup=_conversations, name='owner',
         check=lambda ctx, b: (b['device']['lat'], b['device']['lon']) == (52.0, 21.0)),
    Case('GET', f'{V1}/device', 200, 'auth_off', name='empty',
         check=lambda ctx, b: b['device']['public_key'] is None),
    # -- notifications (R17) ------------------------------------------------------
    Case('PATCH', f'{V1}/channels/{{channel_id}}', 200, 'owner', setup=_profiles,
         url=f'{V1}/channels/{{cid}}', json={'notify_profile': 'p1'},
         check=lambda ctx, b: b['conversation']['notify_profile'] == 'p1'
         and b['conversation']['muted'] is False and b['conversation']['attention_count'] == 1
         and b['conversation']['unread_count'] == 2),
    Case('PATCH', f'{V1}/channels/{{channel_id}}', 200, 'owner', setup=_profiles, name='any profile',
         url=f'{V1}/channels/{{cid}}', json={'notify_profile': '*'},
         check=lambda ctx, b: b['conversation']['notify_profile'] == '*'
         and b['conversation']['attention_count'] == 1
         and b['conversation']['unread_count'] == 2),
    Case('PATCH', f'{V1}/channels/{{channel_id}}', 200, 'owner', setup=_profiles, name='mute',
         url=f'{V1}/channels/{{cid}}', json={'muted': True, 'favorite': True},
         check=lambda ctx, b: b['conversation']['muted'] and b['conversation']['favorite']
         and b['conversation']['notify_profile'] is None
         and b['conversation']['attention_count'] == 0),
    Case('PATCH', f'{V1}/channels/{{channel_id}}', 400, 'owner', setup=_profiles,
         url=f'{V1}/channels/{{cid}}', json={'notify_profile': 'nope'}),
    Case('PATCH', f'{V1}/channels/{{channel_id}}', 400, 'owner', setup=_profiles, name='bool',
         url=f'{V1}/channels/{{cid}}', json={'muted': 'yes'}),
    Case('PATCH', f'{V1}/channels/{{channel_id}}', 404, 'owner', url=f'{V1}/channels/nope',
         json={'muted': True}),
    Case('PATCH', f'{V1}/channels/{{channel_id}}', 403, 'viewer', setup=_profiles,
         url=f'{V1}/channels/{{cid}}', json={'muted': True}),
    Case('GET', f'{V1}/notification-profiles', 200, 'viewer', setup=_profiles,
         check=lambda ctx, b: [p['id'] for p in b['profiles']] == ['p1']),
    Case('GET', f'{V1}/notifications', 200, 'viewer', setup=_missed,
         url=f'{V1}/notifications?since={{start}}',
         check=lambda ctx, b: [n['preview'] for n in b['notifications']] == ['missed']
         and b['cursor'] == ctx.db.event_cursor()),
    Case('GET', f'{V1}/notifications', 400, 'viewer', url=f'{V1}/notifications?limit=0'),
    Case('GET', f'{V1}/notifications/settings', 200, 'viewer',
         check=lambda ctx, b: b['settings'] == {'enabled': True, 'sound': True, 'stored': True}),
    Case('GET', f'{V1}/notifications/settings', 200, 'owner', name='session',
         check=lambda ctx, b: b['settings']['stored'] is False),
    Case('PATCH', f'{V1}/notifications/settings', 200, 'viewer', json={'sound': False},
         check=lambda ctx, b: b['settings'] == {'enabled': True, 'sound': False, 'stored': True}),
    Case('PATCH', f'{V1}/notifications/settings', 200, 'owner_token', name='owner token',
         json={'enabled': False, 'device_id': 999},
         check=lambda ctx, b: b['settings']['enabled'] is False),
    Case('PATCH', f'{V1}/notifications/settings', 400, 'viewer', json={'enabled': 1}),
    Case('PATCH', f'{V1}/notifications/settings', 400, 'viewer', name='empty', json={}),
    Case('PATCH', f'{V1}/notifications/settings', 409, 'owner', json={'enabled': False}),
    Case('PATCH', f'{V1}/notifications/settings', 403, 'owner', name='no csrf',
         setup=lambda ctx: ctx.client.environ_base.pop('HTTP_X_CSRF_TOKEN'),
         json={'enabled': False}),
    Case('PATCH', f'{V1}/notifications/settings', 409, 'auth_off', name='auth off',
         json={'enabled': False}),
    Case('PATCH', f'{V1}/auth/devices/{{device_id}}', 200, 'owner', setup=_pair_device,
         name='notify', json={'notify_sound': False},
         check=lambda ctx, b: b['device']['notify_sound'] is False
         and b['device']['notify_enabled'] is True),
    # -- sending ----------------------------------------------------------------
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 201, 'owner', radio=True,
         setup=_conversations, url=f'{V1}/conversations/{{conv}}/messages',
         json={'text': '  hello mesh  '},
         check=lambda ctx, b: b['message']['own'] and b['message']['text'] == 'hello mesh'
         and b['message']['conversation'] == ctx.vars['conv']),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 200, 'owner', radio=True,
         setup=_sent_before, url=f'{V1}/conversations/{{conv}}/messages', name='repeat',
         json={'text': 'hi', 'client_id': 'a-1'},
         check=lambda ctx, b: len(ctx.device.commands.called('send_chan_msg')) == 1),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 409, 'owner', radio=True,
         setup=_sent_before, url=f'{V1}/conversations/{{conv}}/messages', name='reused id',
         json={'text': 'other', 'client_id': 'a-1'}),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 410, 'owner', radio=True,
         setup=_sent_and_deleted, url=f'{V1}/conversations/{{conv}}/messages',
         json={'text': 'hi', 'client_id': 'a-1'}),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 201, 'viewer', radio=True,
         setup=_viewers_send, url=f'{V1}/conversations/{{conv}}/messages', name='viewer may send',
         json={'text': 'hi'}),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 400, 'owner',
         setup=_conversations, url=f'{V1}/conversations/{{conv}}/messages',
         json={'text': 'ż' * 101}),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 404, 'owner',
         url=f'{V1}/conversations/c:k0000000000000000/messages', json={'text': 'hi'}),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 503, 'owner',
         setup=_conversations, url=f'{V1}/conversations/{{conv}}/messages', json={'text': 'hi'}),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 502, 'owner', radio=True,
         setup=_radio_replies(REFUSED), url=f'{V1}/conversations/{{conv}}/messages',
         json={'text': 'hi'}),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 504, 'owner', radio=True,
         setup=_radio_replies(LOST), url=f'{V1}/conversations/{{conv}}/messages',
         json={'text': 'hi'}),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/read', 200, 'viewer',
         setup=_viewers_send, url=f'{V1}/conversations/{{conv}}/read',
         json=lambda ctx: {'message_id': ctx.vars['cm2']},
         check=lambda ctx, b: b['conversation']['read_ts'] == 1001
         and b['conversation']['unread_count'] == 0),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/read', 200, 'owner', name='ts clamped',
         setup=_conversations, url=f'{V1}/conversations/{{dconv}}/read', json={'ts': 10 ** 12},
         check=lambda ctx, b: b['conversation']['read_ts'] == 1003),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/read', 400, 'owner',
         setup=_conversations, url=f'{V1}/conversations/{{conv}}/read', json={'ts': True}),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/read', 404, 'owner',
         url=f'{V1}/conversations/d:{"0" * 64}/read', json={'ts': 1}),
    # -- room servers (R18) -------------------------------------------------------
    Case('GET', f'{V1}/rooms', 200, 'owner', setup=_rooms,
         check=lambda ctx, b: [r['name'] for r in b['rooms']] == ['Hidden', 'Room']
         and b['rooms'][1]['has_password'] and b['rooms'][1]['session']['logged_in'] is False
         and b['rooms'][1]['conversation'] == ctx.vars['rconv']),
    Case('GET', f'{V1}/rooms', 200, 'viewer', setup=_rooms, name='viewer',
         check=lambda ctx, b: b['rooms'] == [{
             'public_key': ROOM_PK, 'name': 'Room', 'conversation': ctx.vars['rconv'],
             'viewers': 'read', 'can_post': False}]),
    Case('GET', f'{V1}/rooms/{{public_key}}', 200, 'viewer', setup=_rooms,
         url=f'{V1}/rooms/{{room}}', check=lambda ctx, b: 'has_password' not in b['room']),
    Case('GET', f'{V1}/rooms/{{public_key}}', 404, 'viewer', setup=_rooms,
         url=f'{V1}/rooms/{{hidden}}'),
    Case('GET', f'{V1}/rooms/{{public_key}}', 404, 'owner', setup=_rooms, name='a chat contact',
         url=f'{V1}/rooms/{CONTACT_PK}'),
    Case('PATCH', f'{V1}/rooms/{{public_key}}', 200, 'owner', setup=_rooms,
         url=f'{V1}/rooms/{{hidden}}',
         json={'viewers': 'post', 'auto_login': True, 'muted': True, 'password': 'pw'},
         check=lambda ctx, b: (b['room']['viewers'], b['room']['auto_login'], b['room']['muted'],
                               b['room']['has_password']) == ('post', True, True, True)
         and ctx.db.get_room_password(HIDDEN_PK) == 'pw' and 'pw' not in str(b)),
    Case('PATCH', f'{V1}/rooms/{{public_key}}', 200, 'owner', setup=_rooms, name='forget',
         url=f'{V1}/rooms/{{room}}', json={'password': None},
         check=lambda ctx, b: b['room']['has_password'] is False),
    Case('PATCH', f'{V1}/rooms/{{public_key}}', 400, 'owner', setup=_rooms,
         url=f'{V1}/rooms/{{room}}', json={'viewers': 'all'}),
    Case('PATCH', f'{V1}/rooms/{{public_key}}', 400, 'owner', setup=_rooms, name='empty',
         url=f'{V1}/rooms/{{room}}', json={}),
    Case('PATCH', f'{V1}/rooms/{{public_key}}', 404, 'owner', setup=_rooms,
         url=f'{V1}/rooms/{CONTACT_PK}', json={'muted': True},
         check=lambda ctx, b: ctx.db.get_room(CONTACT_PK) is None),
    Case('POST', f'{V1}/rooms/{{public_key}}/login', 202, 'owner', radio=True,
         setup=_room_radio(), url=f'{V1}/rooms/{{room}}/login', json={},
         check=_login_finished),
    Case('POST', f'{V1}/rooms/{{public_key}}/login', 400, 'owner', radio=True,
         setup=_room_radio(), url=f'{V1}/rooms/{{room}}/login', json={'password': 5}),
    Case('POST', f'{V1}/rooms/{{public_key}}/login', 404, 'owner', radio=True,
         setup=_room_radio(), url=f'{V1}/rooms/{CONTACT_PK}/login', json={}),
    Case('POST', f'{V1}/rooms/{{public_key}}/login', 503, 'owner', setup=_rooms,
         url=f'{V1}/rooms/{{room}}/login', json={'password': 'x'}),
    Case('POST', f'{V1}/rooms/{{public_key}}/logout', 200, 'owner', radio=True,
         setup=_room_radio(acl=2), url=f'{V1}/rooms/{{room}}/logout',
         check=lambda ctx, b: b['room']['session']['logged_in'] is False
         and b['room']['auto_login'] is False),
    Case('POST', f'{V1}/rooms/{{public_key}}/logout', 404, 'owner', setup=_rooms,
         url=f'{V1}/rooms/{{hidden}}0/logout'),
    Case('GET', f'{V1}/conversations/{{conversation_id}}', 200, 'viewer', setup=_rooms,
         url=f'{V1}/conversations/{{rconv}}', name='room',
         check=lambda ctx, b: b['conversation']['kind'] == 'room'
         and b['conversation']['room'] == {'can_post': False}
         and b['conversation']['last_message']['author'] == {
             'prefix': CONTACT_PK[:8], 'public_key': CONTACT_PK, 'name': 'Kosu'}),
    Case('GET', f'{V1}/conversations/{{conversation_id}}', 200, 'owner', radio=True,
         setup=_room_radio(acl=0), url=f'{V1}/conversations/{{rconv}}', name='room owner',
         check=lambda ctx, b: b['conversation']['room'] == {
             'can_post': False, 'logged_in': True, 'role': 'guest', 'viewers': 'read'}),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 201, 'owner', radio=True,
         setup=_room_radio(acl=2), url=f'{V1}/conversations/{{rconv}}/messages', name='room',
         json={'text': 'a post'},
         check=lambda ctx, b: b['message']['own'] and b['message']['conversation']
         == ctx.vars['rconv']),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 409, 'owner', radio=True,
         setup=_room_radio(), url=f'{V1}/conversations/{{rconv}}/messages',
         json={'text': 'hi'}, check=lambda ctx, b: b['error']['code'] == 'login_required'
         and ctx.device.commands.called('send_msg') == []),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 409, 'owner', radio=True,
         setup=_room_radio(acl=0), url=f'{V1}/conversations/{{rconv}}/messages',
         name='guest', json={'text': 'hi'},
         check=lambda ctx, b: b['error']['code'] == 'read_only'),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 201, 'viewer', radio=True,
         setup=_room_radio('post', acl=2, viewer_send=True), name='viewer room post',
         url=f'{V1}/conversations/{{rconv}}/messages', json={'text': 'hi'}),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 403, 'viewer', radio=True,
         setup=_room_radio('read', acl=2, viewer_send=True), name='viewer read-only room',
         url=f'{V1}/conversations/{{rconv}}/messages', json={'text': 'hi'},
         check=lambda ctx, b: ctx.device.commands.called('send_msg') == []),
    Case('POST', f'{V1}/conversations/{{conversation_id}}/messages', 403, 'viewer', radio=True,
         setup=_room_radio('hidden', viewer_send=True), name='viewer hidden room',
         url=f'{V1}/conversations/{{rconv}}/messages', json={'text': 'hi'}),
    # -- operations -------------------------------------------------------------
    Case('GET', f'{V1}/capabilities', 200, 'owner',
         check=lambda ctx, b: {'kind': 'device.cli', 'cancellable': False, 'sensitive': True,
                               'owner_only': True, 'quick': True} in b['capabilities']),
    Case('GET', f'{V1}/operations', 200, 'owner', setup=_operation(),
         url=f'{V1}/operations?state=running',
         check=lambda ctx, b: [o['id'] for o in b['operations']] == [ctx.vars['op']]),
    Case('GET', f'{V1}/operations', 400, 'owner', url=f'{V1}/operations?state=bogus'),
    Case('GET', f'{V1}/operations/{{op_id}}', 200, 'owner', setup=_operation(finished=True),
         url=f'{V1}/operations/{{op}}',
         check=lambda ctx, b: b['operation']['state'] == 'succeeded'
         and b['operation']['result'] == {'hops': 1}),
    Case('GET', f'{V1}/operations/{{op_id}}', 404, 'owner', url=f'{V1}/operations/1-nope'),
    Case('POST', f'{V1}/operations', 202, 'owner', radio=True, setup=_radio_answers,
         json={'kind': 'path.trace', 'params': {'path': '5e,d1'}},
         check=lambda ctx, b: b['operation']['kind'] == 'path.trace'
         and ctx.app.device_manager.operations.operation(b['operation']['id']).started_by
         .startswith('session:')),
    Case('POST', f'{V1}/operations', 200, 'owner_token', radio=True, setup=_radio_answers,
         json={'kind': 'device.telemetry'}, name='quick',
         check=lambda ctx, b: b['operation']['state'] == 'succeeded'
         and b['operation']['result'] == {'lpp': []}
         and ctx.app.device_manager.operations.operation(b['operation']['id']).started_by
         .startswith('device:')),
    Case('POST', f'{V1}/operations', 400, 'owner', json={'kind': 'nope'}),
    Case('POST', f'{V1}/operations', 400, 'owner', radio=True, name='bad params',
         json={'kind': 'path.trace', 'params': {'path': 'zz'}}),
    Case('POST', f'{V1}/operations', 503, 'owner', json={'kind': 'device.telemetry'}),
    Case('POST', f'{V1}/operations/{{op_id}}/cancel', 200, 'owner',
         setup=_operation(cancellable=True), url=f'{V1}/operations/{{op}}/cancel'),
    Case('POST', f'{V1}/operations/{{op_id}}/cancel', 404, 'owner',
         url=f'{V1}/operations/1-nope/cancel'),
    Case('POST', f'{V1}/operations/{{op_id}}/cancel', 409, 'owner', setup=_operation(),
         url=f'{V1}/operations/{{op}}/cancel'),
]

from tests import (v1_cases_channels, v1_cases_contacts, v1_cases_device,  # noqa: E402
                   v1_cases_messages, v1_cases_observer, v1_cases_repeaters,
                   v1_cases_search)

CASES += v1_cases_messages.cases(Case)
CASES += v1_cases_channels.cases(Case)
CASES += v1_cases_contacts.cases(Case)
CASES += v1_cases_device.cases(Case)
CASES += v1_cases_search.cases(Case)
CASES += v1_cases_repeaters.cases(Case)
CASES += v1_cases_observer.cases(Case)

# (operationId, status): why no case drives it
NOT_COVERED = {
    ('pairWithCode', '429'): 'rate limit, tests/test_auth_web.py',
    ('issueToken', '429'): 'rate limit, tests/test_auth_web.py',
    ('joinDemo', '429'): 'join limits, tests/test_auth_demo_device.py',
    ('createWebSessionCode', '429'): 'per-device limit, tests/test_auth_app_signin.py',
    ('changePassword', '429'): 'rate limit, tests/test_auth.py',
    ('startOperation', '429'): 'operation caps, tests/test_operations.py',
    ('approvePendingContacts', '429'): 'operation caps, tests/test_operations.py',
    ('startContactCleanup', '429'): 'one at a time, tests/test_contact_cleanup.py',
    ('searchMessages', '429'): 'searches at a time, tests/test_review_g3.py',
    ('loginRoom', '429'): 'operation caps, tests/test_operations.py',
    ('openEventStream', '101'): 'a WebSocket, tests/test_ws_live.py',
}


def guard_cases():
    """The 401/403/409 rows every operation of a kind has, from the document."""
    out = []
    for method, path, o in operations():
        responses = o['responses']
        if '401' in responses and o['x-mc-role'] != 'public':
            out.append(Case(method.upper(), path, 401, 'anon', name='guard'))
        if '403' in responses and o['x-mc-role'] in ('owner', 'viewer_send'):
            out.append(Case(method.upper(), path, 403, 'viewer', name='guard'))
        if '409' in responses and path.startswith(f'{V1}/auth/') and path != f'{V1}/auth/me':
            out.append(Case(method.upper(), path, 409, 'auth_off', name='auth off',
                            json={} if method not in openapi.SAFE else None))
        if any(p['name'] == openapi.RADIO_HEADER for p in o.get('parameters', [])):
            out.append(Case(method.upper(), path, 409, 'owner', name='another radio', json={},
                            headers={openapi.RADIO_HEADER: 'cd' * 32},
                            check=lambda ctx, b: b['error']['code'] == 'radio_changed'))
    return out


ALL_CASES = CASES + guard_cases()


def _url(case: Case, ctx: Ctx) -> str:
    if case.url:
        return case.url.format(**ctx.vars)
    return re.sub(r'{([^}]+)}',
                  lambda m: ctx.vars.get(m.group(1), PARAM_SAMPLES.get(m.group(1), DEFAULT_PARAM)),
                  case.path)


def _client(app, who):
    c = app.test_client()
    if who == 'owner':
        sid = app.auth.create_session('127.0.0.1', 'pytest')
        c.set_cookie(app.auth_guard.cookie_name, sid)
        c.environ_base['HTTP_X_CSRF_TOKEN'] = app.auth.csrf_token(sid)
    elif who in ('owner_token', 'viewer'):
        role = 'owner' if who == 'owner_token' else 'viewer'
        token = app.auth.pair_with_password(PASSWORD, who, role=role)['token']
        c.environ_base['HTTP_X_MC_TOKEN'] = token
    return c


def run_case(case: Case, request, make_app, db):
    device = request.getfixturevalue('device') if case.radio else None
    manager = device.dm if device else None
    if case.who == 'auth_off':
        app = make_app(manager=manager, auth='off')
    else:
        app = make_app(manager=manager, auth='on')
        app.auth.reset_password(PASSWORD)
    ctx = Ctx(app=app, db=db, device=device)
    ctx.client = _client(app, case.who)
    if case.setup:
        case.setup(ctx)
    body = case.json(ctx) if callable(case.json) else case.json
    kwargs = {} if body is None else {'json': body}
    if case.headers:
        kwargs['headers'] = case.headers
    resp = ctx.client.open(_url(case, ctx), method=case.method, **kwargs)
    return ctx, resp


@pytest.mark.parametrize('case', ALL_CASES, ids=lambda c: c.id)
def test_case(case, request, make_app, db):
    ctx, resp = run_case(case, request, make_app, db)
    assert resp.status_code == case.status, resp.get_data(as_text=True)[:500]
    assert resp.is_json, resp.content_type
    body = resp.get_json()
    validate(case.method.lower(), case.path, case.status, body)
    if case.check:
        assert case.check(ctx, body), 'check failed'


def test_every_documented_status_has_a_case():
    documented = {(o['operationId'], status) for _, _, o in operations()
                  for status in o['responses'] if status != 'default'}
    by_path = {(m.upper(), p): o['operationId'] for m, p, o in operations()}
    covered = set()
    for case in ALL_CASES:
        key = (case.method, case.path)
        assert key in by_path, f'case for an undocumented operation: {case.id}'
        covered.add((by_path[key], str(case.status)))
    missing = sorted(documented - covered - set(NOT_COVERED))
    assert missing == [], f'documented statuses with no case: {missing}'
    stale = sorted(set(NOT_COVERED) - documented)
    assert stale == [], f'NOT_COVERED entries for undocumented statuses: {stale}'
    assert not set(NOT_COVERED) & covered, 'a status is both covered and excused'
