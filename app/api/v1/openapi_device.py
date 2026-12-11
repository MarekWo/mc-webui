"""The own device (G5) in the /api/v1 document. Imported at the end of openapi.py."""

from app.api.v1.openapi import B, NI, NN, NS, SCHEMAS, V1, nullable, obj, op, ref

_MODE = nullable({'type': 'string', 'enum': ['nobody', 'contacts', 'everyone']})
_OWNER = 'Owners only (null for viewers)'

SCHEMAS['Radio'] = obj({
    **SCHEMAS['Radio']['properties'],
    'model': {**NS, 'description': 'Hardware'},
    'firmware': obj({
        'version': NS,
        'code': {**NI, 'description': 'FIRMWARE_VER_CODE: what the firmware can do'},
    }),
    'hash_size': {**NI, 'description': 'Bytes per hop in the paths of its sends, 1 to 3'},
    'limits': ref('RadioLimits'),
    'advert_location': {**nullable({'type': 'string', 'enum': ['none', 'share', 'prefs']}),
                        'description': f'Whether its adverts carry its position. {_OWNER}'},
    'telemetry': {**nullable(ref('RadioTelemetry')), 'description': _OWNER},
    'multi_acks': {**nullable(B), 'description': f'Sends extra ACKs. {_OWNER}'},
    'manual_add': {**nullable(B), 'description': 'New contacts wait for approval '
                   f'(device.autoadd.set changes it). {_OWNER}'},
}, description='The radio this server drives, as last stored: never asked for this answer. '
               'Read again after device.changed. Null: not known (yet)')
SCHEMAS.update({
    'RadioLimits': obj({
        'contacts_max': NI,
        'contacts_used': {**NI, 'description': 'On the radio (others are cached here)'},
        'channels_max': {**NI, 'description': 'Slots, the Public one included'},
        'channels_used': NI,
        'text_max_bytes': {**NI, 'description': 'What a send accepts (400 above), UTF-8 bytes'},
        'channel_text_max': {**NI, 'description': 'What of it reaches the others in a channel: '
                             'the radio puts its name in front and cuts the rest off. A '
                             'region scope does not change it. Changes with the name'},
        'dm_text_max': {**NI, 'description': 'What the radio sends in a direct message, its '
                        'retries included; a longer one is refused'},
    }, description='Null: not known'),
    'RadioTelemetry': obj({
        'base': _MODE, 'location': _MODE, 'environment': _MODE,
    }, description='Who may ask for telemetry; contacts: those with the flag '
                   '(contact.flags)'),
    'RadioStatsEnvelope': obj({'stats': ref('RadioStats')}),
    'RadioStats': obj({
        'read_at': {**NN, 'description': 'Unix seconds of the last read of the counters; null: '
                    'none of this radio since the server started. The counters are null then '
                    '(the battery has its own time)'},
        'battery_mv': {**NN, 'description': 'Millivolts. Read again in the background about '
                       'every 5 minutes while the radio is connected'},
        'battery_read_at': {**NN, 'description': 'Revision 9. Unix seconds of battery_mv; null '
                            'when battery_mv is null. Older than about 5 minutes: the radio '
                            'is not connected (or did not answer)'},
        'storage': nullable(obj({'used_kb': NN, 'total_kb': NN})),
        'uptime_secs': NN,
        'errors': {**NN, 'description': 'Error flags'},
        'queue_len': {**NN, 'description': 'Packets waiting to be sent'},
        'radio': nullable(ref('RadioStatsRadio')),
        'packets': nullable(ref('RadioStatsPackets')),
        'database': ref('DatabaseCounts'),
    }),
    'RadioStatsRadio': obj({
        'noise_floor': {**NN, 'description': 'dBm'}, 'last_rssi': {**NN, 'description': 'dBm'},
        'last_snr': {**NN, 'description': 'dB'}, 'tx_air_secs': NN, 'rx_air_secs': NN,
    }),
    'RadioStatsPackets': obj({k: NN for k in (
        'recv', 'sent', 'flood_tx', 'direct_tx', 'flood_rx', 'direct_rx', 'recv_errors')}),
    'DatabaseCounts': obj({k: NI for k in (
        'contacts', 'channels', 'channel_messages', 'direct_messages', 'acks', 'echoes', 'paths',
        'contact_paths', 'advertisements', 'read_status', 'db_size_bytes')},
        description='Rows on this server, now'),
})

op('GET', f'{V1}/device/stats', 'getDeviceStats', 'Last known statistics of the radio',
   tag='device', role='viewer', ok=(200, 'RadioStatsEnvelope'),
   description='Nothing is sent on air. The battery is read in the background (a local '
               'command, about every 5 minutes while connected, battery_read_at); the operation '
               'device.stats (owners) reads everything anew.')
