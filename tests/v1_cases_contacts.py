"""Contract cases of contact writes, pending contacts, paths and the block list
(G4), and the contact table of the fake radio."""

from meshcore.events import Event, EventType

from tests.fakes import LOST, OK, contact

V1 = '/api/v1'
PK, CACHED, PENDING, GUARDED = 'c1' * 32, 'ca' * 32, 'de' * 32, 'f0' * 32
BUSY = Event(EventType.ERROR, {'error_code': 4, 'code_string': 'ERR_CODE_BAD_STATE'})
NOT_FOUND = Event(EventType.ERROR, {'error_code': 2, 'code_string': 'ERR_CODE_NOT_FOUND'})
FULL = Event(EventType.ERROR, {'error_code': 3, 'code_string': 'ERR_CODE_TABLE_FULL'})


class Radio:
    """The contacts of the fake radio behind its commands. ``readable`` False:
    a radio that cannot be asked for one contact."""

    def __init__(self, device, *contacts, room=100):
        self.device, self.room, self.readable = device, room, True
        self.table = {}
        for c in contacts:
            self.table[c['public_key']] = dict(c)
            device.mc.add(dict(c))
        for name in ('add_contact', 'remove_contact', 'change_contact_path', 'reset_path',
                     'get_contact_by_key'):
            device.commands.default(name, getattr(self, f'_{name}'))

    def _add_contact(self, call):
        c = dict(call.args[0])
        if c['public_key'] not in self.table and len(self.table) >= self.room:
            return FULL
        self.table[c['public_key']] = c
        return OK

    def _remove_contact(self, call):
        return OK if self.table.pop(call.args[0], None) else NOT_FOUND

    def _change_contact_path(self, call):
        c, path = call.args
        mode = call.kwargs['path_hash_mode']
        if c['public_key'] not in self.table:
            return NOT_FOUND
        new = dict(out_path=path, out_path_len=len(path) // (2 * (mode + 1)),
                   out_path_hash_mode=mode)
        c.update(new)                                   # as the library does
        self.table[c['public_key']] = {**c, **new}
        return OK

    def _reset_path(self, call):
        known = self.device.mc.contacts.get(call.args[0])
        if known:
            known.update(out_path='', out_path_len=-1)      # before the radio is asked
        if call.args[0] not in self.table:
            return NOT_FOUND
        self.table[call.args[0]].update(out_path='', out_path_len=-1, out_path_hash_mode=-1)
        return OK

    def _get_contact_by_key(self, call):
        if not self.readable:
            return LOST
        c = self.table.get(call.args[0].hex())
        return Event(EventType.NEXT_CONTACT, dict(c)) if c else NOT_FOUND


def fill(db, device=None, room=100):
    """Kosu on the radio with a path and two saved ones, Cached known only here,
    Guarded protected on the radio, New pending."""
    db.upsert_contact(PK, 'Kosu', type=1, source='device', out_path='a1b2', out_path_len=2)
    db.upsert_contact(CACHED, 'Cached', type=2)
    db.upsert_contact(GUARDED, 'Guarded', type=1, source='device', is_protected=1)
    first = db.add_contact_path(PK, 'a1b2', 1, 'hill', True)
    second = db.add_contact_path(PK, 'c3d4e5f6', 2)
    other = db.add_contact_path(CACHED, 'aa')
    ids = {'p1': first, 'p2': second, 'foreign': other}
    if device is None:
        return ids, None
    radio = Radio(device, contact(PK, 'Kosu', out_path='a1b2', out_path_len=2),
                  contact(GUARDED, 'Guarded'), room=room)
    db.upsert_contact(PENDING, 'New', type=1)
    device.mc.pending_contacts[PENDING] = contact(PENDING, 'New', last_advert=1764000100)
    return ids, radio


def _contacts(ctx):
    ids, ctx.radio = fill(ctx.db, ctx.device)
    ctx.vars.update({k: str(v) for k, v in ids.items()})
    ctx.vars.update(pk=PK, cached=CACHED, guarded=GUARDED, pending=PENDING)


def _cleanable(ctx):
    """Cached without its saved path: one of its own keeps it (T30)."""
    _contacts(ctx)
    ctx.db.delete_all_contact_paths(CACHED)


def _reply(command, *replies):
    """The radio cannot be read back, so its reply decides."""
    def setup(ctx):
        _contacts(ctx)
        ctx.radio.readable = False
        ctx.device.commands.reply(command, *replies)
    return setup


def _full(ctx):
    ids, ctx.radio = fill(ctx.db, ctx.device, room=2)
    ctx.vars.update(cached=CACHED)


def _many_paths(ctx):
    _contacts(ctx)
    for i in range(50):
        ctx.db.add_contact_path(CACHED, f'{i:04x}', 2)


def _blocked(ctx):
    _contacts(ctx)
    ctx.db.set_contact_blocked(CACHED, True)
    ctx.db.set_name_blocked('Spam / bot', True)


def _autoadd(*send):
    """Firmware with the auto-add config (repeaters, no hop limit); ``send``:
    replies to the write of it."""
    def setup(ctx):
        _contacts(ctx)
        ctx.device.commands.default('get_autoadd_config',
                                    Event(EventType.AUTOADD_CONFIG, {'config': 0x04, 'max_hops': 0}))
        if send:
            ctx.device.commands.reply('send', *send)
    return setup


def _policy_sent(ctx, b):
    frame = ctx.device.commands.called('send')[-1].args[0]
    return frame == bytes([0x3A, 0x04, 3]) and b['policy']['auto_ignore_new_adverts'] is True


def code(value, **extra):
    return lambda ctx, b: b['error']['code'] == value and all(
        b['error'].get(k) == v for k, v in extra.items())


def cases(Case):
    one = f'{V1}/contacts/{{public_key}}'
    paths, path = f'{one}/paths', f'{one}/paths/{{path_id}}'
    order, device_path, apply = f'{paths}/order', f'{one}/path', f'{path}/apply'
    kosu, cached, guarded = (f'{V1}/contacts/{{{k}}}' for k in ('pk', 'cached', 'guarded'))
    missing = f'{V1}/contacts/' + '99' * 32
    pending, cleanup = f'{V1}/contacts/pending', f'{V1}/contacts/cleanup'
    policy, room = f'{V1}/contacts/policy', {'auto_add': {'types': {'room': True}}}
    new = {'public_key': 'ab' * 32, 'name': 'Anna'}

    def radio_errors(method, path, url, command, json=None):
        """502, 503, 504 of a write that needs the radio."""
        return [
            Case(method, path, 502, 'owner', radio=True, setup=_reply(command, BUSY), url=url,
                 json=json, check=code('radio_rejected')),
            Case(method, path, 503, 'owner', setup=_contacts, url=url, json=json),
            Case(method, path, 504, 'owner', radio=True, setup=_reply(command, LOST), url=url,
                 json=json, check=code('radio_timeout')),
        ]

    return [
        # -- contacts ---------------------------------------------------------------
        Case('POST', f'{V1}/contacts', 201, 'owner', radio=True, setup=_contacts,
             json={**new, 'type': 2, 'path': 'AABB', 'hash_size': 2},
             check=lambda ctx, b: (b['contact']['on_device'], b['contact']['path'],
                                   b['contact']['hash_size'], b['contact']['type'])
             == (True, 'aabb', 2, 2)),
        Case('POST', f'{V1}/contacts', 201, 'owner', name='cache, no radio',
             json={'uri': 'meshcore://contact/add?name=Anna&public_key=' + 'ab' * 32,
                   'target': 'cache'},
             check=lambda ctx, b: b['contact']['source'] == 'manual'
             and not b['contact']['on_device']),
        Case('POST', f'{V1}/contacts', 400, 'owner', json={**new, 'type': 9}),
        Case('POST', f'{V1}/contacts', 409, 'owner', radio=True, setup=_contacts,
             json={'public_key': PK, 'name': 'Kosu'}, check=code('contact_exists')),
        Case('POST', f'{V1}/contacts', 409, 'owner', radio=True, setup=_full, name='full',
             json=new, check=code('contacts_full')),
        *radio_errors('POST', f'{V1}/contacts', None, 'add_contact', new),
        Case('PATCH', one, 200, 'owner', radio=True, setup=_contacts, url=kosu,
             json={'blocked': True, 'no_auto_flood': True},
             check=lambda ctx, b: b['contact']['blocked'] and b['contact']['no_auto_flood']
             and not b['contact']['on_device'] and PK not in ctx.radio.table),
        Case('PATCH', one, 400, 'owner', setup=_contacts, url=kosu, json={'blocked': 1}),
        Case('PATCH', one, 404, 'owner', url=missing, json={'blocked': True}),
        Case('PATCH', one, 409, 'owner', setup=_contacts, url=guarded, json={'ignored': True},
             check=code('protected')),
        Case('PATCH', one, 502, 'owner', radio=True, setup=_reply('remove_contact', BUSY),
             url=kosu, json={'ignored': True}, check=code('radio_rejected', stored=True)),
        Case('PATCH', one, 503, 'owner', setup=_contacts, url=kosu, json={'blocked': True},
             check=code('not_connected', stored=True)),
        Case('PATCH', one, 504, 'owner', radio=True, setup=_reply('remove_contact', LOST),
             url=kosu, json={'blocked': True}, check=code('radio_timeout', stored=True)),
        Case('DELETE', one, 200, 'owner', radio=True, setup=_contacts, url=f'{kosu}?scope=device',
             check=lambda ctx, b: b['contact']['on_device'] is False
             and PK not in ctx.radio.table),
        Case('DELETE', one, 200, 'owner', radio=True, setup=_contacts, url=f'{kosu}?scope=all',
             name='all', check=lambda ctx, b: b == {'deleted': PK, 'scope': 'all',
                                                    'contact': None}),
        Case('DELETE', one, 400, 'owner', setup=_contacts, url=f'{cached}?scope=nope'),
        Case('DELETE', one, 404, 'owner', url=f'{missing}?scope=all'),
        Case('DELETE', one, 409, 'owner', setup=_contacts, url=f'{guarded}?scope=all',
             check=code('protected')),
        Case('DELETE', one, 409, 'owner', setup=_contacts, url=f'{kosu}?scope=cache',
             name='on device', check=code('on_device')),
        *radio_errors('DELETE', one, f'{kosu}?scope=all', 'remove_contact'),
        Case('POST', f'{one}/push', 200, 'owner', radio=True, setup=_contacts,
             url=f'{cached}/push', check=lambda ctx, b: b['contact']['on_device']),
        Case('POST', f'{one}/push', 400, 'owner', radio=True, name='no name',
             setup=lambda ctx: (_contacts(ctx), ctx.db.upsert_contact('ab' * 32)),
             url=f'{V1}/contacts/' + 'ab' * 32 + '/push'),
        Case('POST', f'{one}/push', 404, 'owner', url=f'{missing}/push'),
        Case('POST', f'{one}/push', 409, 'owner', radio=True, setup=_full, url=f'{cached}/push',
             check=code('contacts_full')),
        *radio_errors('POST', f'{one}/push', f'{cached}/push', 'add_contact'),
        Case('POST', f'{one}/move-to-cache', 200, 'owner', radio=True, setup=_contacts,
             url=f'{kosu}/move-to-cache',
             check=lambda ctx, b: not b['contact']['on_device'] and b['contact']['path'] is None),
        Case('POST', f'{one}/move-to-cache', 404, 'owner', url=f'{missing}/move-to-cache'),
        Case('POST', f'{one}/move-to-cache', 409, 'owner', setup=_contacts,
             url=f'{guarded}/move-to-cache', check=code('protected')),
        *radio_errors('POST', f'{one}/move-to-cache', f'{kosu}/move-to-cache', 'remove_contact'),
        Case('POST', f'{one}/share', 200, 'owner', radio=True, setup=_contacts,
             url=f'{kosu}/share',
             check=lambda ctx, b: len(ctx.device.commands.called('share_contact')) == 1),
        Case('POST', f'{one}/share', 404, 'owner', url=f'{missing}/share'),
        Case('POST', f'{one}/share', 409, 'owner', radio=True, setup=_contacts,
             url=f'{cached}/share', check=code('not_on_device')),
        *radio_errors('POST', f'{one}/share', f'{kosu}/share', 'share_contact'),
        Case('GET', f'{one}/uri', 200, 'viewer', setup=_contacts, url=f'{kosu}/uri',
             check=lambda ctx, b: b == {
                 'uri': f'meshcore://contact/add?name=Kosu&public_key={PK}&type=1',
                 'card': f'<{PK}:1:Kosu>'}),
        Case('GET', f'{one}/uri', 404, 'viewer', url=f'{missing}/uri'),
        # -- pending ----------------------------------------------------------------
        Case('GET', pending, 200, 'viewer', radio=True, setup=_contacts,
             check=lambda ctx, b: [(c['public_key'], c['name'], c['last_advert'])
                                   for c in b['contacts']] == [(PENDING, 'New', 1764000100)]),
        Case('GET', pending, 200, 'viewer', name='no radio',
             check=lambda ctx, b: b == {'contacts': []}),
        Case('POST', f'{pending}/approve', 202, 'owner', radio=True, setup=_contacts,
             json={'public_keys': [PENDING]},
             check=lambda ctx, b: b['operation']['kind'] == 'contacts.approve'
             and ctx.app.device_manager.operations.wait(b['operation']['id'], 10).result
             == {'outcomes': [{'public_key': PENDING, 'outcome': 'approved'}]}),
        Case('POST', f'{pending}/approve', 400, 'owner', json={'public_keys': []}),
        Case('POST', f'{pending}/approve', 503, 'owner', json={'public_keys': [PENDING]}),
        Case('POST', f'{pending}/reject', 200, 'owner', radio=True, setup=_contacts,
             json={'public_keys': [PENDING, PK]},
             check=lambda ctx, b: [o['outcome'] for o in b['outcomes']]
             == ['rejected', 'not_pending']),
        Case('POST', f'{pending}/reject', 400, 'owner', json={'public_keys': 'x'}),
        Case('POST', f'{pending}/reject', 503, 'owner', json={'public_keys': [PENDING]}),
        # -- cleanup (T30) --------------------------------------------------------------
        Case('POST', f'{cleanup}/preview', 200, 'owner', setup=_cleanable,
             json={'scope': 'cache', 'filters': {'types': [2], 'name_contains': 'cach'}},
             check=lambda ctx, b: [(c['public_key'], c['reasons']) for c in b['contacts']]
             == [(CACHED, ['name_contains', 'types'])] and b['kept_back']['total'] == 0),
        Case('POST', f'{cleanup}/preview', 400, 'owner', json={'scope': 'cache', 'filters': {}},
             check=code('invalid_request', field='filters', reason='no_filter')),
        Case('POST', f'{cleanup}/preview', 409, 'owner',
             json={'scope': 'cache', 'filters': {'farther_than_km': 9.5}},
             check=code('own_position_unknown')),
        Case('GET', f'{cleanup}/settings', 200, 'owner',
             check=lambda ctx, b: b['settings']['enabled'] is False
             and b['settings']['scope'] == 'device'),
        Case('PATCH', f'{cleanup}/settings', 200, 'owner',
             json={'enabled': True, 'hour': 4, 'scope': 'all',
                   'filters': {'not_heard_days': 90, 'types': [2]}},
             check=lambda ctx, b: b['settings']['filters'] == {'types': [2], 'not_heard_days': 90}
             and b['settings']['enabled'] is True),
        Case('PATCH', f'{cleanup}/settings', 400, 'owner',
             json={'enabled': True, 'filters': {'same_name': True}},
             check=code('invalid_request', field='filters.not_heard_days', reason='required')),
        Case('PATCH', f'{cleanup}/settings', 409, 'owner', json={'hour': 4},
             headers={'X-MC-Radio': 'ab' * 32}, check=code('radio_changed')),
        Case('POST', cleanup, 202, 'owner', radio=True, setup=_cleanable,
             json={'scope': 'cache', 'public_keys': [CACHED]},
             check=lambda ctx, b: ctx.app.device_manager.operations.wait(
                 b['operation']['id'], 10).result['outcomes'] == {'deleted': 1}),
        Case('POST', cleanup, 400, 'owner', json={'scope': 'cache', 'public_keys': []}),
        Case('POST', cleanup, 409, 'owner', json={'scope': 'cache', 'public_keys': [CACHED]},
             headers={'X-MC-Radio': 'ab' * 32}, check=code('radio_changed')),
        Case('POST', cleanup, 503, 'owner', json={'scope': 'all', 'public_keys': [CACHED]}),
        # -- saved paths --------------------------------------------------------------
        Case('GET', paths, 200, 'viewer', setup=_contacts, url=f'{kosu}/paths',
             check=lambda ctx, b: [(p['path'], p['hash_size'], p['label'], p['primary'])
                                   for p in b['paths']]
             == [('a1b2', 1, 'hill', True), ('c3d4e5f6', 2, '', False)]),
        Case('GET', paths, 404, 'viewer', url=f'{missing}/paths'),
        Case('POST', paths, 201, 'owner', setup=_contacts, url=f'{kosu}/paths',
             json={'path': 'DDEEFF', 'hash_size': 3, 'label': ' x '},
             check=lambda ctx, b: (b['path']['path'], b['path']['label'], b['path']['order'])
             == ('ddeeff', 'x', 2)),
        Case('POST', paths, 400, 'owner', setup=_contacts, url=f'{kosu}/paths',
             json={'path': 'abc'}),
        Case('POST', paths, 404, 'owner', url=f'{missing}/paths', json={'path': 'aa'}),
        Case('POST', paths, 409, 'owner', setup=_contacts, url=f'{kosu}/paths',
             json={'path': 'A1B2'}, check=code('duplicate_path')),
        Case('POST', paths, 409, 'owner', setup=_many_paths, url=f'{cached}/paths', name='many',
             json={'path': 'ffff'}, check=code('too_many_paths')),
        Case('DELETE', paths, 200, 'owner', setup=_contacts, url=f'{kosu}/paths',
             check=lambda ctx, b: b == {'deleted': 2}),
        Case('DELETE', paths, 404, 'owner', url=f'{missing}/paths'),
        Case('PUT', order, 200, 'owner', setup=_contacts, url=f'{kosu}/paths/order',
             json=lambda ctx: {'ids': [int(ctx.vars['p2']), int(ctx.vars['p1'])]},
             check=lambda ctx, b: [(str(p['id']), p['order']) for p in b['paths']]
             == [(ctx.vars['p2'], 0), (ctx.vars['p1'], 1)]),
        Case('PUT', order, 400, 'owner', setup=_contacts, url=f'{kosu}/paths/order',
             json=lambda ctx: {'ids': [int(ctx.vars['p1'])]}),
        Case('PUT', order, 404, 'owner', url=f'{missing}/paths/order', json={'ids': []}),
        Case('PATCH', path, 200, 'owner', setup=_contacts, url=f'{kosu}/paths/{{p2}}',
             json={'primary': True, 'label': 'b'},
             check=lambda ctx, b: b['path']['primary'] and b['path']['label'] == 'b'
             and not ctx.db.get_contact_paths(PK)[0]['is_primary']),
        Case('PATCH', path, 400, 'owner', setup=_contacts, url=f'{kosu}/paths/{{p2}}',
             json={'hash_size': 3}),
        Case('PATCH', path, 404, 'owner', setup=_contacts, url=f'{kosu}/paths/{{foreign}}',
             json={'label': 'b'}),
        Case('PATCH', path, 409, 'owner', setup=_contacts, url=f'{kosu}/paths/{{p2}}',
             json={'path': 'a1b2', 'hash_size': 1}, check=code('duplicate_path')),
        Case('DELETE', path, 200, 'owner', setup=_contacts, url=f'{kosu}/paths/{{p1}}'),
        Case('DELETE', path, 404, 'owner', setup=_contacts, url=f'{kosu}/paths/{{foreign}}'),
        # -- the path on the radio ------------------------------------------------------
        Case('PUT', device_path, 200, 'owner', radio=True, setup=_contacts, url=f'{kosu}/path',
             json={'path': ''}, check=lambda ctx, b: b['contact']['path'] == ''
             and b['contact']['out_path_len'] == 0),
        Case('PUT', device_path, 400, 'owner', setup=_contacts, url=f'{kosu}/path', json={}),
        Case('PUT', device_path, 404, 'owner', url=f'{missing}/path', json={'path': ''}),
        Case('PUT', device_path, 409, 'owner', radio=True, setup=_contacts, url=f'{cached}/path',
             json={'path': 'aa'}, check=code('not_on_device')),
        *radio_errors('PUT', device_path, f'{kosu}/path', 'change_contact_path', {'path': 'aa'}),
        Case('DELETE', device_path, 200, 'owner', radio=True, setup=_contacts, url=f'{kosu}/path',
             check=lambda ctx, b: b['contact']['path'] is None
             and b['contact']['out_path_len'] == -1),
        Case('DELETE', device_path, 404, 'owner', url=f'{missing}/path'),
        Case('DELETE', device_path, 409, 'owner', radio=True, setup=_contacts,
             url=f'{cached}/path', check=code('not_on_device')),
        *radio_errors('DELETE', device_path, f'{kosu}/path', 'reset_path'),
        Case('POST', apply, 200, 'owner', radio=True, setup=_contacts,
             url=f'{kosu}/paths/{{p2}}/apply',
             check=lambda ctx, b: (b['contact']['path'], b['contact']['hash_size'])
             == ('c3d4e5f6', 2)),
        Case('POST', apply, 404, 'owner', setup=_contacts,
             url=f'{kosu}/paths/{{foreign}}/apply'),
        Case('POST', apply, 409, 'owner', radio=True, setup=_contacts,
             url=f'{cached}/paths/{{foreign}}/apply', check=code('not_on_device')),
        *radio_errors('POST', apply, f'{kosu}/paths/{{p2}}/apply', 'change_contact_path'),
        # -- the block list ---------------------------------------------------------------
        Case('GET', f'{V1}/blocklist', 200, 'viewer', setup=_blocked,
             check=lambda ctx, b: [n['name'] for n in b['names']] == ['Spam / bot']
             and b['contacts'] == [{'public_key': CACHED, 'name': 'Cached'}]),
        Case('POST', f'{V1}/blocklist/names', 200, 'owner', setup=_contacts,
             json={'name': 'Spam / bot'},
             check=lambda ctx, b: [n['name'] for n in b['names']] == ['Spam / bot']),
        Case('POST', f'{V1}/blocklist/names', 400, 'owner', json={'name': 'x' * 65}),
        Case('POST', f'{V1}/blocklist/names/remove', 200, 'owner', setup=_blocked,
             json={'name': 'Spam / bot'}, check=lambda ctx, b: b['names'] == []),
        Case('POST', f'{V1}/blocklist/names/remove', 400, 'owner', json={'name': ''}),
        # -- the policy for new contacts (revision 5) ------------------------------------
        Case('GET', policy, 200, 'owner', radio=True, setup=_autoadd(),
             check=lambda ctx, b: b['policy'] == {
                 'manual_approval': False, 'auto_ignore_new_adverts': False,
                 'auto_add': {'supported': True, 'overwrite_oldest': False, 'hop_limit': None,
                              'types': {'chat': False, 'repeater': True, 'room': False,
                                        'sensor': False}}}),
        Case('GET', policy, 200, 'owner', name='no radio',
             check=lambda ctx, b: b['policy']['auto_add'] is None),
        Case('PATCH', policy, 200, 'owner', radio=True, setup=_autoadd(OK),
             json={'auto_add': {'hop_limit': 2}, 'auto_ignore_new_adverts': True},
             check=_policy_sent),
        Case('PATCH', policy, 200, 'owner', name='no radio needed',
             json={'auto_ignore_new_adverts': True},
             check=lambda ctx, b: b['policy']['auto_ignore_new_adverts'] is True
             and b['policy']['auto_add'] is None),
        Case('PATCH', policy, 400, 'owner', json={'auto_add': {'hop_limit': 64}}),
        Case('PATCH', policy, 400, 'owner', name='unknown field', json={'manual': True}),
        Case('PATCH', policy, 400, 'owner', name='nothing', json={}),
        Case('PATCH', policy, 502, 'owner', radio=True, setup=_autoadd(BUSY), json=room,
             check=code('radio_rejected')),
        Case('PATCH', policy, 503, 'owner', json=room),
        Case('PATCH', policy, 504, 'owner', radio=True, setup=_autoadd(LOST), json=room,
             check=code('radio_timeout')),
    ]
