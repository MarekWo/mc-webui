"""Message details in the /api/v1 document (G1): echoes, resend, analyzers.
Imported at the end of openapi.py."""

from app.api.v1.openapi import B, I, NI, NN, NS, S, SCHEMAS, V1, array, obj, op, ref

SCHEMAS.update({
    'Echo': obj({
        'path': {**S, 'description': 'Repeaters it came through, hex, hash_size bytes each; '
                 'empty: straight from the sender'},
        'hops': I,
        'hash_size': {**I, 'description': 'Bytes per hop'},
        'snr': NN,
        'ts': {**NI, 'description': 'When it was heard (unix seconds)'},
        'direction': {'type': 'string', 'enum': ['incoming', 'sent'],
                      'description': 'sent: a repeat of a message from this radio, matched '
                      'when it was heard'},
    }, description='One copy of the packet this radio heard'),
    'EchoList': obj({
        'echoes': {**array(ref('Echo')), 'description': 'In the order heard, at most 200'},
        'has_more': B,
    }),
    'ResendRequest': obj({
        'client_id': {**NS, 'maxLength': 64, 'description': 'As in SendRequest: repeating the '
                      'resend of this message with the same id never transmits twice. A later '
                      'resend needs a new id'},
    }, required=[]),
    'Analyzer': obj({
        'id': I, 'name': S,
        'url_template': {**S, 'description': 'Replace {packetHash} with packet_hash'},
        'is_default': B,
    }),
    'AnalyzerList': obj({'analyzers': {**array(ref('Analyzer')),
                                       'description': 'The enabled ones'}}),
})

MESSAGE_ID = {'message_id': {'type': 'string', 'description': 'cm:<n> | dm:<n>'}}

op('GET', f'{V1}/messages/{{message_id}}/echoes', 'listMessageEchoes',
   'The copies of a channel message this radio heard', tag='conversations', role='viewer',
   ok=(200, 'EchoList'), errors=(404,), params=MESSAGE_ID,
   description='Empty for a direct message. Re-read after message.echoes_changed.')
op('POST', f'{V1}/messages/{{message_id}}/resend', 'resendMessage',
   'Put an own channel message on air again', tag='conversations', role='viewer_send',
   ok=(200, 'MessageEnvelope'), errors=(400, 404, 409, 502, 503, 504), params=MESSAGE_ID,
   body='ResendRequest',
   description='The same packet, so only repeaters that missed it pass it on; no new message. '
               '409 not_resendable: not an own channel message with a stored packet '
               '(can_resend). 409 firmware_too_old: the radio has no raw send. 504: no answer '
               'from the radio, it may have gone out.')['requestBody']['required'] = False
op('GET', f'{V1}/analyzers', 'listAnalyzers', 'Packet analyzer links', tag='conversations',
   role='viewer', ok=(200, 'AnalyzerList'),
   description='Owners learn of changes from analyzer.* events; viewers read it again when '
               'needed.')
