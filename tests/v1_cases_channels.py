"""Contract cases of channel writes and sharing (G2) and regions (G6), and the
slots of the fake radio."""

from app.domain.ids import channel_id
from tests.fakes import LOST, REFUSED

V1 = '/api/v1'
KEY = 'aa' * 16
PUBLIC_KEY = '8b3387e9c5cdea6ac9e5edbaa115cd72'


class Slots:
    """The channel table of the fake radio, behind get_channel / set_channel."""

    def __init__(self, device, slots=None, max_channels=8):
        self.table = dict(slots or {})          # idx -> (name, key hex)
        self.unreadable = set()
        device.dm._max_channels = max_channels
        device.commands.default('get_channel', self._get)
        device.commands.default('set_channel', self._set)

    def _get(self, call):
        from meshcore.events import Event, EventType
        idx = call.args[0]
        if idx in self.unreadable:
            return LOST
        name, key = self.table.get(idx, ('', '00' * 16))
        return Event(EventType.CHANNEL_INFO, {
            'channel_idx': idx, 'channel_name': name, 'channel_secret': bytes.fromhex(key)})

    def _set(self, call):
        from hashlib import sha256
        from meshcore.events import Event, EventType
        idx, name, key = (call.args + (None,))[:3]
        if name.startswith('#') or key is None:             # as the library does
            key = sha256(name.encode()).digest()[:16]
        self.table[idx] = (name, key.hex())
        return Event(EventType.OK, {})


def _channels(ctx):
    """Public and #test, the latter scoped to the region pl."""
    db = ctx.db
    db.upsert_channel(0, 'Public', PUBLIC_KEY)
    db.upsert_channel(1, '#test', KEY)
    region = db.create_region('pl', 'bb' * 16)
    db.set_channel_scope(1, region)
    db.insert_channel_message(1, 'Kosu', 'hello', 1000)
    ctx.vars.update(cid=channel_id(KEY, '#test'), pub=channel_id(PUBLIC_KEY, 'Public'),
                    region=str(region))
    if ctx.device is not None:
        ctx.slots = Slots(ctx.device, {0: ('Public', PUBLIC_KEY), 1: ('#test', KEY)})


def _radio(reply, times=1):
    def setup(ctx):
        _channels(ctx)
        ctx.device.commands.reply('set_channel', *[reply] * times)
    return setup


def _full(ctx):
    _channels(ctx)
    ctx.device.dm._max_channels = 2


def _keyless(ctx):
    _channels(ctx)
    ctx.db.upsert_channel(2, 'Odd', None)
    ctx.vars['odd'] = channel_id(None, 'Odd')


def _no_warning(ctx, body, default):
    return body['warning'] is None and \
        [r['name'] for r in body['regions'] if r['is_default']] == default


def cases(Case):
    one, share = f'{V1}/channels/{{channel_id}}', f'{V1}/channels/{{channel_id}}/share'
    create, regions = f'{V1}/channels', f'{V1}/regions'
    region, default = f'{V1}/regions/{{region_id}}', f'{V1}/regions/default'
    test = f'{V1}/channels/{{cid}}'
    return [
        Case('POST', create, 201, 'owner', radio=True, setup=_channels,
             json={'name': 'family', 'key': 'CC' * 16, 'region': 'pl'},
             check=lambda ctx, b: b['channel'] == {
                 'id': channel_id('cc' * 16, ''), 'slot': 2, 'name': 'family',
                 'conversation': 'c:' + channel_id('cc' * 16, ''), 'region': 'pl',
                 'is_public': False}),
        Case('POST', create, 400, 'owner', json={'name': 'x', 'key': '00' * 16}),
        Case('POST', create, 409, 'owner', radio=True, setup=_channels,
             json={'name': 'other', 'key': KEY},
             check=lambda ctx, b: b['error']['code'] == 'channel_exists'
             and b['error']['channel'] == ctx.vars['cid']),
        Case('POST', create, 409, 'owner', radio=True, setup=_full, name='full',
             json={'name': '#new'}, check=lambda ctx, b: b['error']['code'] == 'no_free_slot'),
        Case('POST', create, 502, 'owner', radio=True, setup=_radio(REFUSED),
             json={'name': '#new'}),
        Case('POST', create, 503, 'owner', setup=_channels, json={'name': '#new'}),
        Case('POST', create, 504, 'owner', radio=True, setup=_radio(LOST), json={'name': '#new'}),
        Case('DELETE', one, 200, 'owner', radio=True, setup=_channels, url=test,
             check=lambda ctx, b: b == {'deleted': ctx.vars['cid']}
             and ctx.slots.table[1][0] == ''),
        Case('DELETE', one, 404, 'owner', url=f'{V1}/channels/nope'),
        Case('DELETE', one, 409, 'owner', radio=True, setup=_channels, name='public',
             url=f'{V1}/channels/{{pub}}', check=lambda ctx, b: b['error']['code'] == 'protected'),
        Case('DELETE', one, 502, 'owner', radio=True, setup=_radio(REFUSED), url=test),
        Case('DELETE', one, 503, 'owner', setup=_channels, url=test),
        Case('DELETE', one, 504, 'owner', radio=True, setup=_radio(LOST), url=test),
        Case('GET', share, 200, 'owner', setup=_channels, url=f'{V1}/channels/{{cid}}/share',
             check=lambda ctx, b: b == {
                 'name': '#test', 'key': KEY, 'region': 'pl',
                 'uri': f'meshcore://channel/add?name=%23test&secret={KEY}&region_scope=pl'}),
        Case('GET', share, 404, 'owner', url=f'{V1}/channels/nope/share'),
        Case('GET', share, 409, 'owner', setup=_keyless, url=f'{V1}/channels/{{odd}}/share',
             check=lambda ctx, b: b['error']['code'] == 'key_unknown'),
        Case('PATCH', one, 200, 'owner', setup=_channels, url=test, name='no region',
             json={'region': None},
             check=lambda ctx, b: ctx.db.get_channel_scope(1) is None),
        Case('PATCH', one, 400, 'owner', setup=_channels, url=test, name='unknown region',
             json={'region': 'nope', 'muted': True},
             check=lambda ctx, b: ctx.db.get_channel_scope(1)['name'] == 'pl'
             and 1 not in ctx.db.get_muted_channels()),
        Case('GET', regions, 200, 'viewer', setup=_channels,
             check=lambda ctx, b: b == {'regions': [
                 {'id': int(ctx.vars['region']), 'name': 'pl', 'is_default': False}]}),
        Case('POST', regions, 201, 'owner', json={'name': ' waw '},
             check=lambda ctx, b: b['region']['name'] == 'waw'
             and b['region']['is_default'] is False),
        Case('POST', regions, 400, 'owner', json={'name': 'a b'}),
        Case('POST', regions, 409, 'owner', setup=_channels, json={'name': 'pl'},
             check=lambda ctx, b: b['error']['code'] == 'conflict'),
        Case('DELETE', region, 200, 'owner', setup=_channels, url=f'{V1}/regions/{{region}}',
             check=lambda ctx, b: b == {'regions': [], 'warning': None}),
        Case('DELETE', region, 404, 'owner', url=f'{V1}/regions/999'),
        Case('PUT', default, 200, 'owner', radio=True, setup=_channels,
             json=lambda ctx: {'id': int(ctx.vars['region'])},
             check=lambda ctx, b: _no_warning(ctx, b, ['pl'])),
        Case('PUT', default, 200, 'owner', setup=_channels, name='no radio',
             json=lambda ctx: {'id': int(ctx.vars['region'])},
             check=lambda ctx, b: 'saved locally' in b['warning']
             and b['regions'][0]['is_default']),
        Case('PUT', default, 400, 'owner', json={'id': '1'}),
        Case('PUT', default, 404, 'owner', json={'id': 999}),
        Case('DELETE', default, 200, 'owner', radio=True, setup=_channels,
             check=lambda ctx, b: _no_warning(ctx, b, [])),
    ]
