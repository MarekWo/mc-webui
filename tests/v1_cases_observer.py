"""Contract cases of revision 10: analyzer writes and the MQTT observer."""

V1 = '/api/v1'
URL = 'https://a.example/{packetHash}'
SECRET = 'broker secret 1'


def _quiet(ctx):
    """No broker client threads: a write's reload() does nothing here."""
    ctx.app.observer_manager.reload = lambda: None


def _analyzers(ctx):
    _quiet(ctx)
    one = ctx.db.create_analyzer('One', URL)
    ctx.db.set_default_analyzer(one)
    off = ctx.db.create_analyzer('Off', 'https://b.example/{packetHash}')
    ctx.db.update_analyzer(off, is_disabled=True)
    ctx.vars.update(one=one, off=off)


def _brokers(ctx):
    _quiet(ctx)
    ctx.vars['custom'] = ctx.db.create_observer_broker('Home', 'mqtt.example', 1883,
                                                       username='me', password=SECRET)
    ctx.vars['preset'] = ctx.db.create_observer_broker(
        'EU', 'mqtt.meshcore-analyzer.eu', 443, preset='meshcore-analyzer-eu')


def _no_secret(body) -> bool:
    rows = body.get('brokers') or [body.get('broker') or {}]
    return SECRET not in str(body) and not any('password' in b or 'token' in b for b in rows)


def _names(body):
    """Without the seeded Letsmesh row."""
    return [(a['name'], a['is_default'], a['is_disabled']) for a in body['analyzers']
            if a['name'] != 'Letsmesh Analyzer']


def cases(Case):
    analyzers, one = f'{V1}/analyzers', f'{V1}/analyzers/{{analyzer_id}}'
    default = f'{V1}/analyzers/default'
    brokers, broker = f'{V1}/observer/brokers', f'{V1}/observer/brokers/{{broker_id}}'
    return [
        # -- analyzers
        Case('GET', analyzers, 200, 'owner', setup=_analyzers, name='include disabled',
             url=f'{analyzers}?include_disabled=true',
             check=lambda ctx, b: _names(b) == [('Off', False, True), ('One', True, False)]),
        Case('GET', analyzers, 200, 'viewer', setup=_analyzers, name='viewer include disabled',
             url=f'{analyzers}?include_disabled=true',
             check=lambda ctx, b: _names(b) == [('One', True, False)]),
        Case('POST', analyzers, 201, 'owner', setup=_quiet,
             json={'name': ' New ', 'url_template': URL, 'is_disabled': True},
             check=lambda ctx, b: (b['analyzer']['name'], b['analyzer']['is_disabled'])
             == ('New', True) and ctx.db.get_analyzer(b['analyzer']['id'])['is_disabled']),
        Case('POST', analyzers, 400, 'owner', json={'name': 'X', 'url_template': 'ftp://x'}),
        Case('POST', analyzers, 400, 'owner', name='no placeholder',
             json={'name': 'X', 'url_template': 'https://x.example/'},
             check=lambda ctx, b: (b['error']['code'], b['error']['field'],
                                   b['error']['reason'])
             == ('invalid_request', 'url_template', 'missing_placeholder')),
        Case('POST', analyzers, 400, 'owner', name='not a string',
             json={'name': 5, 'url_template': URL}),
        Case('POST', analyzers, 409, 'owner', setup=_analyzers, name='name taken',
             json={'name': 'One', 'url_template': URL},
             check=lambda ctx, b: (b['error']['code'], b['error']['field'],
                                   b['error']['reason']) == ('conflict', 'name', 'taken')),
        Case('PATCH', one, 200, 'owner', setup=_analyzers, url=f'{analyzers}/{{off}}',
             json={'is_disabled': False, 'name': 'On'},
             check=lambda ctx, b: (b['analyzer']['name'], b['analyzer']['is_disabled'])
             == ('On', False)),
        Case('PATCH', one, 400, 'owner', setup=_analyzers, url=f'{analyzers}/{{one}}',
             json={'is_disabled': 'yes'}),
        Case('PATCH', one, 404, 'owner', url=f'{analyzers}/999', json={'name': 'X'}),
        Case('DELETE', one, 200, 'owner', setup=_analyzers, url=f'{analyzers}/{{one}}',
             check=lambda ctx, b: _names(b) == [('Off', False, True)]),
        Case('DELETE', one, 404, 'owner', url=f'{analyzers}/999'),
        Case('PUT', default, 200, 'owner', setup=_analyzers,
             json=lambda ctx: {'id': ctx.vars['off']},
             check=lambda ctx, b: _names(b) == [('Off', True, True), ('One', False, False)]),
        Case('PUT', default, 400, 'owner', json={'id': 'one'}),
        Case('PUT', default, 404, 'owner', json={'id': 999}),
        Case('DELETE', default, 200, 'owner', setup=_analyzers,
             check=lambda ctx, b: not any(a['is_default'] for a in b['analyzers'])),
        # -- observer
        Case('GET', f'{V1}/observer', 200, 'owner', setup=_brokers,
             check=lambda ctx, b: _no_secret(b)
             and [(x['name'], x['preset'], x['token_auth'], x['has_password'], x['username'])
                  for x in b['brokers']] == [('EU', 'meshcore-analyzer-eu', True, False, ''),
                                             ('Home', None, False, True, 'me')]
             and b['settings'] == {'enabled': False, 'iata': '', 'advert_interval_hours': 0}
             and b['status']['reason'] == 'disabled'
             and {p['id'] for p in b['presets']} >= {'meshcore-analyzer-eu'}),
        Case('PATCH', f'{V1}/observer/settings', 200, 'owner', setup=_quiet,
             json={'iata': ' WAW ', 'advert_interval_hours': 12},
             check=lambda ctx, b: b['settings'] == {'enabled': False, 'iata': 'waw',
                                                    'advert_interval_hours': 12}),
        Case('PATCH', f'{V1}/observer/settings', 400, 'owner', json={'iata': 'WARSAW'},
             check=lambda ctx, b: (b['error']['field'], b['error']['reason'])
             == ('iata', 'invalid')),
        Case('PATCH', f'{V1}/observer/settings', 400, 'owner', name='not a bool',
             json={'enabled': 'yes'},
             check=lambda ctx, b: (b['error']['field'], b['error']['reason'])
             == ('enabled', 'invalid_type')),
        Case('POST', brokers, 201, 'owner', setup=_quiet, json={'preset': 'marwoj-analyzer'},
             check=lambda ctx, b: (b['broker']['preset'], b['broker']['token_auth'],
                                   b['broker']['host'], b['broker']['name'],
                                   b['broker']['is_disabled'])
             == ('marwoj-analyzer', True, 'mqtt.marwoj.net', 'MarWoj Analyzer (CoreScope)',
                 False)),
        Case('POST', brokers, 201, 'owner', setup=_quiet, name='preset disabled',
             json={'preset': 'marwoj-analyzer', 'is_disabled': True},
             check=lambda ctx, b: b['broker']['is_disabled']
             and ctx.db.get_observer_broker(b['broker']['id'])['is_disabled']),
        Case('POST', brokers, 201, 'owner', setup=_quiet, name='custom',
             json={'name': 'Mine', 'host': 'mqtt.example', 'port': 8883, 'use_tls': True,
                   'username': 'u', 'password': SECRET, 'is_disabled': True},
             check=lambda ctx, b: _no_secret(b) and b['broker']['has_password']
             and b['broker']['is_disabled']
             and b['broker']['preset'] is None and b['broker']['port'] == 8883
             and ctx.db.get_observer_broker(b['broker']['id'])['password'] == SECRET),
        Case('POST', brokers, 400, 'owner', json={'preset': 'nope'},
             check=lambda ctx, b: (b['error']['field'], b['error']['reason'])
             == ('preset', 'unknown')),
        Case('POST', brokers, 400, 'owner', name='no host', json={'name': 'Mine'}),
        Case('POST', brokers, 400, 'owner', name='port not a number',
             json={'name': 'Mine', 'host': 'h', 'port': '1883'}),
        Case('POST', brokers, 409, 'owner', setup=_brokers, name='name taken',
             json={'name': 'Home', 'host': 'h'},
             check=lambda ctx, b: b['error']['code'] == 'conflict'),
        Case('PATCH', broker, 200, 'owner', setup=_brokers, url=f'{brokers}/{{custom}}',
             json={'is_disabled': True, 'port': 1884},
             check=lambda ctx, b: b['broker']['is_disabled'] and b['broker']['port'] == 1884
             and b['broker']['has_password']),
        Case('PATCH', broker, 200, 'owner', setup=_brokers, url=f'{brokers}/{{custom}}',
             name='clear password', json={'password': None},
             check=lambda ctx, b: not b['broker']['has_password']),
        Case('PATCH', broker, 400, 'owner', setup=_brokers, url=f'{brokers}/{{custom}}',
             json={'port': 70000},
             check=lambda ctx, b: (b['error']['field'], b['error']['reason'])
             == ('port', 'out_of_range')),
        Case('PATCH', broker, 404, 'owner', url=f'{brokers}/999', json={'name': 'X'}),
        Case('DELETE', broker, 200, 'owner', setup=_brokers, url=f'{brokers}/{{custom}}',
             check=lambda ctx, b: [x['name'] for x in b['brokers']] == ['EU']),
        Case('DELETE', broker, 404, 'owner', url=f'{brokers}/999'),
    ]
