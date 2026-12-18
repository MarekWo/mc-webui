"""Contract cases of the administered repeaters (G9), and a fake one to talk to."""

from meshcore.events import Event, EventType

from tests.fakes import contact, msg_sent

V1 = '/api/v1'
RPT = 'ab' * 32
ROOM = 'c7' * 32
CHAT = 'c1' * 32
STATUS = {'pubkey_pre': RPT[:12], 'bat': 4100, 'tx_queue_len': 0, 'noise_floor': -110,
          'last_rssi': -90, 'nb_recv': 5, 'nb_sent': 6, 'airtime': 7, 'uptime': 8,
          'sent_flood': 1, 'sent_direct': 2, 'recv_flood': 3, 'recv_direct': 4, 'full_evts': 0,
          'last_snr': 5.25, 'direct_dups': 1, 'flood_dups': 2, 'rx_airtime': 2 + (3 << 16),
          'recv_errors': 9}
TREE = '*^ F\n pl F\n  kra\n de F\n'
REGIONS_TAG = '0a0b0c0d'


class Node:
    """A repeater behind the fake radio: ``answers`` maps a CLI text to its
    reply (missing: silence); ``sent`` is what reached it."""

    def __init__(self, device, key=RPT, type=2, name='Hilltop'):
        self.device, self.key, self.sent = device, key, []
        self.answers = {'region': TREE, 'region default': ' default scope is #pl'}
        device.mc.add(contact(key, name, type=type))
        device.db.upsert_contact(key, name, type=type)
        device.mc.wait_for_event = device.dispatcher.wait_for_event
        device.commands.default('send_cmd', self.send_cmd)
        device.commands.default('req_status_sync', dict(STATUS))
        device.commands.default('req_telemetry_sync', [{'type': 'voltage', 'value': 4.1}])
        device.commands.default('req_basic_sync', {'data': (1764000100).to_bytes(4, 'little').hex()})
        # anonymous request 0x01: data after the tag, as the firmware writes it
        self.regions = (1764000200).to_bytes(4, 'little') + b'*,pl,kra'
        device.commands.default('req_regions_async', msg_sent(REGIONS_TAG, 4000))
        device.dispatcher.on_wait = self.binary
        device.commands.default('fetch_all_neighbours', {
            'neighbours_count': 2, 'results_count': 2, 'neighbours': [
                {'pubkey': RPT[:8], 'secs_ago': 5, 'snr': 7.25},
                {'pubkey': '00000000', 'secs_ago': 9, 'snr': -3.0}]})

    def binary(self, wait):
        """The BINARY_RESPONSE of the regions request, while ``regions`` is not None."""
        if (wait.event_type == EventType.BINARY_RESPONSE and self.regions is not None
                and wait.attribute_filters.get('tag') == REGIONS_TAG):
            payload = {'tag': REGIONS_TAG, 'data': self.regions.hex()}
            return Event(EventType.BINARY_RESPONSE, payload, {'tag': REGIONS_TAG})

    def send_cmd(self, call):
        text = call.args[1]
        self.sent.append(text)
        if text in self.answers:
            self.device.dm.repeaters.offer_cli_reply(self.key[:12], self.answers[text])
        return msg_sent('01020304', txt_type=1)

    def session(self, admin=True, fw_ver_level=None):
        self.device.dm.repeaters.sessions[self.key] = {
            'is_admin': admin, 'permissions': 1 if admin else 0, 'acl_permissions': 3 if admin else 0,
            'server_timestamp': None, 'fw_ver_level': fw_ver_level, 'logged_in_at': 1764000000.0}

    def takes_login(self, admin=True, acl='default', fw_ver_level=None):
        """``acl`` None: firmware before the ACL byte."""
        if acl == 'default':
            acl = 3 if admin else 0

        def answer(wait):
            if wait.event_type == EventType.LOGIN_SUCCESS:
                prefix = wait.attribute_filters.get('pubkey_prefix')
                payload = {'pubkey_prefix': prefix, 'is_admin': admin, 'permissions': int(admin)}
                if acl is not None:
                    payload.update(acl_permissions=acl, server_timestamp=1764000050)
                if fw_ver_level is not None:
                    payload['fw_ver_level'] = fw_ver_level
                return Event(EventType.LOGIN_SUCCESS, payload, {'pubkey_prefix': prefix})
            return self.binary(wait)
        self.device.dispatcher.on_wait = answer


def _node(admin=None, listed=True):
    def setup(ctx):
        ctx.node = Node(ctx.device)
        if listed:
            ctx.db.add_repeater(RPT)
        if admin is not None:
            ctx.node.session(admin)
    return setup


def _listed(ctx):
    ctx.db.upsert_contact(RPT, 'Hilltop', type=2)
    ctx.db.upsert_contact(CHAT, 'Kosu', type=1)
    ctx.db.add_repeater(RPT)
    ctx.db.set_repeater_password(RPT, 'saved secret')


def _known(ctx):
    ctx.db.upsert_contact(RPT, 'Hilltop', type=2)


def cases(Case):
    many, one = f'{V1}/repeaters', f'{V1}/repeaters/{{public_key}}'
    url, gone = f'{V1}/repeaters/{RPT}', f'{V1}/repeaters/{"0" * 64}'
    never = {'session': {'logged_in': False, 'is_admin': False, 'permissions': None,
                         'role': None, 'fw_ver_level': None, 'logged_in_at': None,
                         'stale': False, 'last_answer_at': None, 'unanswered': 0}}

    def refused(name, kind, code, setup, **params):
        return Case('POST', f'{V1}/operations', 409, 'owner', radio=True, setup=setup, name=name,
                    json={'kind': f'repeater.{kind}', 'params': {'public_key': RPT, **params}},
                    check=lambda ctx, b: b['error']['code'] == code
                    and ctx.device.commands.calls == []
                    and ctx.device.dm.operations.list() == [])

    return [
        Case('GET', many, 200, 'owner', setup=_listed, check=lambda ctx, b: [
            {k: r[k] for k in ('public_key', 'name', 'type', 'conversation', 'has_password',
                               'last_login_at', 'last_login_role', 'session')}
            for r in b['repeaters']] == [{
                'public_key': RPT, 'name': 'Hilltop', 'type': 2, 'conversation': f'd:{RPT}',
                'has_password': True, 'last_login_at': None, 'last_login_role': None, **never}]
             and b['repeaters'][0]['added_at'] > 1.6e9),
        Case('GET', many, 200, 'owner', radio=True, setup=_node(True), name='logged in',
             check=lambda ctx, b: b['repeaters'][0]['session'] == {
                 'logged_in': True, 'is_admin': True, 'permissions': 3, 'role': 'admin',
                 'fw_ver_level': None, 'logged_in_at': 1764000000.0, 'stale': False,
                 'last_answer_at': None, 'unanswered': 0}),
        Case('GET', one, 200, 'owner', setup=_listed, url=url,
             check=lambda ctx, b: 'saved secret' not in str(b)),
        Case('GET', one, 404, 'owner', setup=_listed, url=gone),
        # revision 7: sessions of any repeater, saved or not
        Case('GET', f'{V1}/repeaters/sessions', 200, 'owner', radio=True,
             setup=_node(True, listed=False),
             check=lambda ctx, b: [(s['public_key'], s['saved'], s['session']['is_admin'])
                                   for s in b['sessions']] == [(RPT, False, True)]),
        Case('GET', f'{one}/session', 200, 'owner', setup=_known, url=f'{url}/session',
             check=lambda ctx, b: b == {'public_key': RPT, 'name': 'Hilltop', 'type': 2,
                                        'saved': False, **never}),
        Case('GET', f'{one}/session', 404, 'owner', setup=_known, url=f'{gone}/session'),
        Case('POST', many, 201, 'owner', setup=_known,
             json={'public_key': RPT.upper(), 'password': 'secret'},
             check=lambda ctx, b: b['repeater']['has_password'] and 'secret' not in str(b)),
        Case('POST', many, 400, 'owner', setup=_listed, json={'public_key': CHAT}),
        Case('POST', many, 400, 'owner', setup=_known, name='long password',
             json={'public_key': RPT, 'password': 'sixteen bytes 16'},
             check=lambda ctx, b: 'sixteen' not in str(b) and ctx.db.get_repeaters() == []),
        Case('POST', many, 404, 'owner', json={'public_key': RPT}),
        Case('POST', many, 409, 'owner', setup=_listed, json={'public_key': RPT},
             check=lambda ctx, b: b['error']['code'] == 'repeater_exists'),
        Case('PATCH', one, 200, 'owner', setup=_listed, url=url, json={'password': 'other'},
             check=lambda ctx, b: ctx.db.get_repeater(RPT)['password'] == 'other'),
        Case('PATCH', one, 200, 'owner', setup=_listed, url=url, json={'password': None},
             name='forget', check=lambda ctx, b: b['repeater']['has_password'] is False),
        Case('PATCH', one, 400, 'owner', setup=_listed, url=url, json={}),
        Case('PATCH', one, 404, 'owner', setup=_listed, url=gone, json={'password': 'x'}),
        Case('DELETE', one, 200, 'owner', setup=_listed, url=url,
             check=lambda ctx, b: b == {'deleted': RPT} and ctx.db.get_repeaters() == []),
        Case('DELETE', one, 404, 'owner', setup=_listed, url=gone),
        refused('no session', 'status', 'login_required', _node()),
        refused('a guest', 'cli', 'admin_required', _node(False), command='ver'),
        refused('no password', 'login', 'password_required', _node()),
        refused('not on the radio', 'status', 'not_on_device', _listed),
        Case('POST', f'{V1}/operations', 202, 'owner', radio=True, setup=_node(True),
             json={'kind': 'repeater.status', 'params': {'public_key': RPT}}, name='repeater',
             check=lambda ctx, b: b['operation']['target'] == RPT),
    ]
