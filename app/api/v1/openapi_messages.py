"""Message details in the /api/v1 document (G1): echoes, resend, analyzers.
Imported at the end of openapi.py."""

from app.api.v1.openapi import B, CLIENT_ID, I, NI, NN, NS, S, SCHEMAS, V1, array, obj, op, ref

SCHEMAS.update({
    'Echo': obj({
        'path': {**NS, 'description': 'Repeaters it came through, hex, hash_size bytes each; '
                 'empty: straight from the sender; null: the stored one is damaged'},
        'hops': NI,
        'hash_size': {**NI, 'description': 'Bytes per hop'},
        'snr': NN,
        'ts': {**NI, 'description': 'When it was heard (unix seconds)'},
        'direction': {'type': 'string', 'enum': ['incoming', 'sent'],
                      'description': 'sent: a repeat of a message from this radio, matched '
                      'when it was heard'},
        'rssi': {**NI, 'description': 'Revision 13: dBm; null for copies stored before'},
    }, optional=['rssi'], description='One copy of the packet this radio heard'),
    'EchoList': obj({
        'echoes': {**array(ref('Echo')), 'description': 'In the order heard, at most 200'},
        'has_more': B,
    }),
    'ResendRequest': obj({
        'client_id': {**CLIENT_ID, 'description': 'As in SendRequest (use a random UUID): '
                      'repeating the resend of this message with the same id never transmits '
                      'twice. A later resend needs a new id'},
    }, required=[]),
    'Analyzer': obj({
        'id': I, 'name': S,
        'url_template': {**S, 'description': 'Replace {packetHash} with packet_hash'},
        'is_default': B,
        'is_disabled': {**B, 'description': 'Revision 10. Always false but with '
                        'include_disabled (owners)'},
    }, optional=('is_disabled',)),
    'AnalyzerList': obj({'analyzers': {**array(ref('Analyzer')),
                                       'description': 'The enabled ones, sorted by name '
                                       '(case ignored)'}}),
})

MESSAGE_ID = {'message_id': {'type': 'string', 'description': 'cm:<n> | dm:<n>'}}

op('GET', f'{V1}/messages/{{message_id}}/echoes', 'listMessageEchoes',
   'The copies of a message this radio heard', tag='conversations', role='viewer',
   ok=(200, 'EchoList'), errors=(404,), params=MESSAGE_ID,
   description='Channel messages; incoming DMs since revision 13 (feature message.dm_echoes): '
               'the copies of its packet, matched on the server, in the order heard (the '
               'first is normally the one delivered; a flood path runs sender to this radio, '
               'a direct-routed DM has one copy with an empty path). Empty for a sent DM and '
               'for an incoming one whose packet was not heard. Re-read after '
               'message.echoes_changed.')
op('POST', f'{V1}/messages/{{message_id}}/resend', 'resendMessage',
   'Put an own channel message on air again', tag='conversations', role='viewer_send',
   ok=(200, 'MessageEnvelope'), errors=(400, 404, 409, 410, 502, 503, 504), params=MESSAGE_ID,
   body='ResendRequest',
   description='The same packet, so only repeaters that missed it pass it on; no new message. '
               '409 not_resendable: not an own channel message with a stored packet '
               '(can_resend). 409 firmware_too_old: the radio has no raw send. 502: the radio '
               'refused, 504: no answer from it; either way the packet may have gone out. 410 '
               'message_deleted: it was sent, and the message is gone. Repeats with a client_id '
               'as for sendMessage.')['requestBody']['required'] = False
op('GET', f'{V1}/analyzers', 'listAnalyzers', 'Packet analyzer links', tag='conversations',
   role='viewer', ok=(200, 'AnalyzerList'),
   query={'include_disabled': ({'type': 'boolean'},
                               'Revision 10, owners: the switched-off ones too (with '
                               'is_disabled), for Settings > Analyzer. Ignored for viewers')},
   description='Enabled ones only: an analyzer switched off in the web UI is not listed. '
               'Owners learn of changes from analyzer.* events; viewers read it again when '
               'needed. Writes (revision 10, feature analyzers.write): POST /analyzers, '
               'PATCH and DELETE /analyzers/{analyzer_id}, PUT and DELETE /analyzers/default.')
