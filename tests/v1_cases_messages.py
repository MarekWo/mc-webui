"""Contract cases of message details (G1): echoes, resend, analyzers."""

from tests.fakes import LOST, REFUSED

V1 = '/api/v1'
RAW = '1500' + 'aa' * 20        # header, path_len 0, payload


def _own(ctx):
    """An own message with its packet, one echo of it; a message by Kosu; a DM."""
    db = ctx.db
    db.upsert_channel(1, '#test', 'aa' * 16)
    own = db.insert_channel_message(1, 'Me', 'hi', 1000, is_own=True, pkt_payload='aa' * 20)
    db.update_message_raw_packet(own, RAW)
    db.insert_echo('aa' * 20, path='0102', snr=5.5, hash_size=1, direction='sent')
    other = db.insert_channel_message(1, 'Kosu', 'hello', 1001)
    db.upsert_contact('c1' * 32, 'Kosu', type=1)
    dm = db.insert_direct_message('c1' * 32, 'out', 'psst', 1002)
    ctx.vars.update(own=f'cm:{own}', other=f'cm:{other}', dm=f'dm:{dm}')
    if ctx.device is not None:
        ctx.device.dm._fw_ver_code = 13


def _radio(reply):
    def setup(ctx):
        _own(ctx)
        ctx.device.commands.reply('send', reply)
    return setup


def _resent_and_deleted(ctx):
    _own(ctx)
    r = ctx.client.post(f"{V1}/messages/{ctx.vars['own']}/resend", json={'client_id': 'r-1'})
    assert r.status_code == 200
    ctx.db.delete_channel_messages(1)


def _viewers_send(ctx):
    _own(ctx)
    ctx.app.auth.set_viewer_can_send(True)


def _old_firmware(ctx):
    _own(ctx)
    ctx.device.dm._fw_ver_code = 12


def _analyzers(ctx):
    first = ctx.db.create_analyzer('One', 'https://a.example/{packetHash}')
    ctx.db.set_default_analyzer(first)
    ctx.db.update_analyzer(ctx.db.create_analyzer('Off', 'https://b.example/{packetHash}'),
                           is_disabled=True)
    ctx.vars['analyzer'] = first


def cases(Case):
    echoes, resend = f'{V1}/messages/{{message_id}}/echoes', f'{V1}/messages/{{message_id}}/resend'
    return [
        Case('GET', echoes, 200, 'viewer', setup=_own, url=f'{V1}/messages/{{own}}/echoes',
             check=lambda ctx, b: [(e['path'], e['hops'], e['snr'], e['direction'])
                                   for e in b['echoes']] == [('0102', 2, 5.5, 'sent')]
             and not b['has_more']),
        Case('GET', echoes, 200, 'viewer', setup=_own, url=f'{V1}/messages/{{dm}}/echoes',
             name='dm', check=lambda ctx, b: b == {'echoes': [], 'has_more': False}),
        Case('GET', echoes, 404, 'viewer', url=f'{V1}/messages/cm:999/echoes'),
        Case('POST', resend, 200, 'owner', radio=True, setup=_own, json={'client_id': 'r-1'},
             url=f'{V1}/messages/{{own}}/resend',
             check=lambda ctx, b: b['message']['id'] == ctx.vars['own']
             and b['message']['can_resend']
             and len(ctx.device.commands.called('send')) == 1),
        Case('POST', resend, 200, 'viewer', radio=True, setup=_viewers_send, name='viewer',
             url=f'{V1}/messages/{{own}}/resend'),
        Case('POST', resend, 400, 'owner', radio=True, setup=_own, json={'client_id': 'a b'},
             url=f'{V1}/messages/{{own}}/resend'),
        Case('POST', resend, 404, 'owner', radio=True, url=f'{V1}/messages/cm:999/resend'),
        Case('POST', resend, 410, 'owner', radio=True, setup=_resent_and_deleted,
             json={'client_id': 'r-1'}, url=f'{V1}/messages/{{own}}/resend'),
        Case('POST', resend, 409, 'owner', setup=_own, url=f'{V1}/messages/{{other}}/resend',
             check=lambda ctx, b: b['error']['code'] == 'not_resendable'),
        Case('POST', resend, 409, 'owner', setup=_own, url=f'{V1}/messages/{{dm}}/resend',
             name='dm', check=lambda ctx, b: b['error']['code'] == 'not_resendable'),
        Case('POST', resend, 409, 'owner', radio=True, setup=_old_firmware, name='firmware',
             url=f'{V1}/messages/{{own}}/resend',
             check=lambda ctx, b: b['error']['code'] == 'firmware_too_old'),
        Case('POST', resend, 502, 'owner', radio=True, setup=_radio(REFUSED),
             url=f'{V1}/messages/{{own}}/resend'),
        Case('POST', resend, 503, 'owner', setup=_own, url=f'{V1}/messages/{{own}}/resend'),
        Case('POST', resend, 504, 'owner', radio=True, setup=_radio(LOST),
             url=f'{V1}/messages/{{own}}/resend'),
        Case('GET', f'{V1}/analyzers', 200, 'viewer', setup=_analyzers,
             check=lambda ctx, b: {'id': ctx.vars['analyzer'], 'name': 'One',
                                   'url_template': 'https://a.example/{packetHash}',
                                   'is_default': True, 'is_disabled': False} in b['analyzers']
             and 'Off' not in [a['name'] for a in b['analyzers']]),
    ]
