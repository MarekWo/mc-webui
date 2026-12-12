"""Analyzer writes and the MQTT observer (revision 10) in the /api/v1 document.
Imported at the end of openapi.py."""

from app.api.v1.openapi import B, I, NI, NS, S, SCHEMAS, V1, array, nullable, obj, op, ref

_NAME_TAKEN = '409 conflict: the name is taken'

SCHEMAS.update({
    # -- analyzers ----------------------------------------------------------------
    'AnalyzerEnvelope': obj({'analyzer': ref('Analyzer')}),
    'AnalyzerCreate': obj({
        'name': {**S, 'description': 'Unique (case ignored); trimmed, not empty'},
        'url_template': {**S, 'description': 'http:// or https://, with the {packetHash} '
                         'placeholder'},
        'is_disabled': {**B, 'description': 'Default false'},
    }, required=['name', 'url_template']),
    'AnalyzerUpdate': obj({
        'name': S, 'url_template': S, 'is_disabled': B,
    }, required=[], description='Absent fields are unchanged'),
    'AnalyzerDefault': obj({'id': {**I, 'description': 'The analyzer to make the default '
                                   '(the previous one stops being it)'}}),
    # -- observer -----------------------------------------------------------------
    'ObserverSettings': obj({
        'enabled': {**B, 'description': 'Capture packets and publish them to the brokers'},
        'iata': {**S, 'description': 'Three lowercase letters (airport code of the area) '
                 'or empty. Brokers whose preset requires_iata need it'},
        'advert_interval_hours': {**I, 'description': 'Send a flood advert every so many hours '
                                  'while enabled; 0: never (0..8760)'},
    }),
    'ObserverSettingsUpdate': obj({
        'enabled': B,
        'iata': {**S, 'description': 'Trimmed and lowercased; empty or 3 letters'},
        'advert_interval_hours': {**I, 'description': '0..8760'},
    }, required=[], description='Absent fields are unchanged'),
    'ObserverSettingsEnvelope': obj({'settings': ref('ObserverSettings')}),
    'ObserverLive': obj({
        'enabled': {**B, 'description': 'As the manager applied it (may trail settings '
                    'for a moment after a change)'},
        'running': {**B, 'description': 'Broker clients are started'},
        'reason': {**NS, 'description': 'Why nothing is published, in English, for display: '
                   'disabled, waiting for device connection, no active brokers configured; '
                   'null: publishing'},
        'origin': {**NS, 'description': 'The radio name packets are published under'},
        'origin_id': {**NS, 'description': 'The radio public key (64 hex, uppercase)'},
        'packets_seen': {**I, 'description': 'Since the server started'},
        'packets_published': I,
    }),
    'ObserverBroker': obj({
        'id': I,
        'name': S,
        'preset': {**NS, 'description': 'The preset id (see presets); null: a broker typed in '
                   'by hand'},
        'token_auth': {**B, 'description': 'Logs in with a token the radio signs (the preset\'s '
                       'auth is token); username and password are not used'},
        'host': {**S, 'description': 'The preset\'s for a preset broker'},
        'port': NI,
        'username': S,
        'has_password': {**B, 'description': 'A password is stored. It is never returned'},
        'use_tls': B,
        'tls_verify': B,
        'is_disabled': B,
        'connected': {**B, 'description': 'Live, when read'},
        'last_error': {**NS, 'description': 'The last connection or login failure, in '
                       'English, for display; null: none'},
    }),
    'ObserverBrokerCreate': obj({
        'preset': {**NS, 'description': 'A preset id from GET /observer presets: host, port and '
                   'TLS are the preset\'s and username/password are cleared (the other fields '
                   'but name and is_disabled are ignored). Unknown: 400'},
        'name': {**S, 'description': 'Unique. Required without a preset; with one it '
                 'defaults to the preset\'s label'},
        'host': {**S, 'description': 'Required without a preset'},
        'port': {**I, 'description': '1..65535, default 1883'},
        'username': NS,
        'password': {**NS, 'description': 'Write-only'},
        'use_tls': {**B, 'description': 'Default false'},
        'tls_verify': {**B, 'description': 'Default true'},
        'is_disabled': B,
    }, required=[]),
    'ObserverBrokerUpdate': obj({
        'preset': {**NS, 'description': 'A preset id makes it that preset\'s broker (as on '
                   'create); empty or null makes it a typed-in broker again (then send host '
                   'and the rest too)'},
        'name': S, 'host': S, 'port': I, 'username': NS,
        'password': {**NS, 'description': 'Absent: unchanged; empty or null: cleared'},
        'use_tls': B, 'tls_verify': B, 'is_disabled': B,
    }, required=[], description='Absent fields are unchanged'),
    'ObserverBrokerEnvelope': obj({'broker': ref('ObserverBroker')}),
    'ObserverBrokerList': obj({'brokers': array(ref('ObserverBroker'))}),
    'ObserverPreset': obj({
        'id': S,
        'label': S,
        'url': {**NS, 'description': 'Web page of the service behind the broker'},
        'host': S,
        'port': NI,
        'auth': {**S, 'description': 'token: logs in with a token the radio signs. Other '
                 'values may come'},
        'requires_iata': {**B, 'description': 'Publishing to it needs settings.iata'},
        'approval_contact': {**NS, 'description': 'Who to ask when the service keeps the radio\'s '
                             'key waiting for approval. Optional data: null or absent when the '
                             'service needs no contact; a refused login shows in last_error'},
    }, optional=('approval_contact',)),
    'Observer': obj({
        'settings': ref('ObserverSettings'),
        'status': ref('ObserverStatus'),
        'brokers': array(ref('ObserverBroker')),
        'presets': {**array(ref('ObserverPreset')), 'description': 'Brokers the server knows '
                    'how to log in to; the list grows with server releases'},
    }),
})
SCHEMAS['ObserverStatus'] = obj({
    **SCHEMAS['ObserverLive']['properties'],
    'last_advert_at': {**NI, 'description': 'Unix seconds of the last observer advert; null: '
                       'none yet'},
})

ANALYZER_ID = {'analyzer_id': {'type': 'integer'}}
BROKER_ID = {'broker_id': {'type': 'integer'}}

op('POST', f'{V1}/analyzers', 'createAnalyzer', 'Add a packet analyzer link',
   tag='settings', role='owner', ok=(201, 'AnalyzerEnvelope'), errors=(400,),
   body='AnalyzerCreate',
   description=f'Revision 10 (feature analyzers.write). 400: a missing or bad field. '
               f'{_NAME_TAKEN}. An analyzer.changed event follows.')
op('PATCH', f'{V1}/analyzers/{{analyzer_id}}', 'updateAnalyzer',
   'Rename, change the link or switch an analyzer on or off',
   tag='settings', role='owner', ok=(200, 'AnalyzerEnvelope'), errors=(400, 404),
   params=ANALYZER_ID, body='AnalyzerUpdate',
   description=f'Revision 10. {_NAME_TAKEN}. A switched-off analyzer keeps is_default but is '
               'not offered for message links.')
op('DELETE', f'{V1}/analyzers/{{analyzer_id}}', 'deleteAnalyzer', 'Remove an analyzer',
   tag='settings', role='owner', ok=(200, 'AnalyzerList'), errors=(404,), params=ANALYZER_ID,
   description='Revision 10. Answers all analyzers, switched-off ones included.')
op('PUT', f'{V1}/analyzers/default', 'setDefaultAnalyzer', 'Choose the default analyzer',
   tag='settings', role='owner', ok=(200, 'AnalyzerList'), errors=(400, 404),
   body='AnalyzerDefault',
   description='Revision 10. At most one is the default. Answers all analyzers, '
               'switched-off ones included.')
op('DELETE', f'{V1}/analyzers/default', 'clearDefaultAnalyzer', 'No default analyzer',
   tag='settings', role='owner', ok=(200, 'AnalyzerList'),
   description='Revision 10. Answers all analyzers, switched-off ones included.')

_LIVE = ('Live state: the observer_status frame of /ws (owners, revision 10) carries the '
         'ObserverLive fields and per broker id, connected and last_error, when they change '
         '(not the packet counters alone); no replay, so read this when a screen opens and '
         'after a reconnect. Configuration changes come as events: observer_broker.changed and '
         '.removed (id: the broker id), setting.changed with id observer_settings.')

op('GET', f'{V1}/observer', 'getObserver',
   'The MQTT observer: settings, live status, brokers and presets',
   tag='settings', role='owner', ok=(200, 'Observer'),
   description=f'Revision 10 (feature observer). The web UI\'s Settings > Observer. {_LIVE} '
               'Passwords and tokens are never returned (has_password).')
op('PATCH', f'{V1}/observer/settings', 'updateObserverSettings', 'Change the observer settings',
   tag='settings', role='owner', ok=(200, 'ObserverSettingsEnvelope'), errors=(400,),
   body='ObserverSettingsUpdate',
   description='Revision 10. Applied at once, without a restart (the brokers reconnect in the '
               'background).')
op('POST', f'{V1}/observer/brokers', 'createObserverBroker', 'Add an MQTT broker',
   tag='settings', role='owner', ok=(201, 'ObserverBrokerEnvelope'), errors=(400,),
   body='ObserverBrokerCreate',
   description=f'Revision 10. A preset ({{"preset": "<id>"}}) or a broker typed in by hand '
               f'(name, host...). {_NAME_TAKEN}. It connects in the background: watch '
               'connected and last_error.')
op('PATCH', f'{V1}/observer/brokers/{{broker_id}}', 'updateObserverBroker',
   'Change an MQTT broker', tag='settings', role='owner', ok=(200, 'ObserverBrokerEnvelope'),
   errors=(400, 404), params=BROKER_ID, body='ObserverBrokerUpdate',
   description=f'Revision 10. Partial; the password stays unless sent. {_NAME_TAKEN}.')
op('DELETE', f'{V1}/observer/brokers/{{broker_id}}', 'deleteObserverBroker',
   'Remove an MQTT broker', tag='settings', role='owner', ok=(200, 'ObserverBrokerList'),
   errors=(404,), params=BROKER_ID,
   description='Revision 10. Answers the brokers left.')
