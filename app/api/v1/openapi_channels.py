"""Channel writes, sharing (G2) and regions (G6) in the /api/v1 document.
Imported at the end of openapi.py."""

from app.api.v1.openapi import B, I, NS, S, SCHEMAS, V1, array, obj, op, ref

SCHEMAS.update({
    'ChannelCreate': obj({
        'name': {'type': 'string', 'maxLength': 31, 'description': 'At most 31 bytes of UTF-8 '
                 'once trimmed, no control characters. A name that starts with # is a hashtag '
                 'channel: its key comes from the name (case matters). Without # and without a '
                 'key only letters, digits, _ and -'},
        'key': {**NS, 'description': '32 hex characters, not all zero. Absent, null or empty: '
                'the key of the #name, else a random one. Write-only (owners read it with '
                '/share); for a #name any other key is refused (400)'},
        'region': {**NS, 'description': 'Name of a region (GET /regions) to scope its sends to'},
    }, required=['name']),
    'ChannelDeleted': obj({'deleted': {**S, 'description': 'The channel id'}}),
    'ChannelShare': obj({
        'name': S,
        'key': {**S, 'description': '32 hex characters. Anyone who has it can read and write '
                'in the channel: do not store or log it'},
        'uri': {**S, 'description': 'meshcore://channel/add?name=...&secret=...'
                '[&region_scope=...], for a QR code or a share card'},
        'region': NS,
    }, description='Everything to join the channel'),
    'Region': obj({
        'id': I, 'name': S,
        'is_default': {**B, 'description': 'The default scope of the radio: for what is sent '
                       'without a scope of its own'},
    }),
    'RegionEnvelope': obj({'region': ref('Region')}),
    'RegionList': obj({'regions': {**array(ref('Region')), 'description': 'By name'}}),
    'RegionResult': obj({
        'regions': {**array(ref('Region')), 'description': 'As they are now, by name'},
        'warning': {**NS, 'description': 'Human-readable: the change is stored here, but the '
                    'radio did not take it (not connected, refused, no answer)'},
    }),
    'RegionCreate': obj({'name': {**S, 'description': 'At most 30 bytes: letters, digits, -, $, '
                                  '#, _ and any non-ASCII character'}}),
    'DefaultRegion': obj({'id': I}),
})

CHANNEL_ID = {'channel_id': {'type': 'string'}}
REGION_ID = {'region_id': {'type': 'integer'}}

op('POST', f'{V1}/channels', 'createChannel', 'Create or join a channel', tag='channels',
   role='owner', ok=(201, 'ChannelEnvelope'), errors=(400, 409, 502, 503, 504),
   body='ChannelCreate',
   description='The server picks the slot. 409 channel_exists: the key (or, for a random key, '
               'the name) is on the radio already; error.channel names it. 409 no_free_slot. '
               '409 radio_changed, also without the header: the radio changed meanwhile. 504: '
               'no answer from the radio; the channel may be there: repeating the request '
               'answers 201 or channel_exists and never adds it twice. 503 starting: right '
               'after a connect the channels of the radio are being read; nothing was sent, '
               'try again (Retry-After).')
op('DELETE', f'{V1}/channels/{{channel_id}}', 'deleteChannel',
   'Remove a channel and its messages', tag='channels', role='owner',
   ok=(200, 'ChannelDeleted'), errors=(404, 409, 502, 503, 504), params=CHANNEL_ID,
   description='The radio first: after an error nothing is deleted here. 409 protected: the '
               'Public channel in slot 0. 409 channel_changed: the radio has another channel in '
               'that slot (read the channels again; the history stays). Of a channel that is in '
               'two slots this empties the highest one: the channel and its messages stay '
               '(channel.changed, not channel.removed). 503 starting: as with POST. '
               'Channels keep their slots.')
op('GET', f'{V1}/channels/{{channel_id}}/share', 'shareChannel',
   'What it takes to join a channel, its key included', tag='channels', role='owner',
   ok=(200, 'ChannelShare'), errors=(404, 409), params=CHANNEL_ID,
   description='Never cached (no-store). 409 key_unknown: the server does not know the key.')
op('GET', f'{V1}/regions', 'listRegions', 'Regions (flood scopes) of this server',
   tag='regions', role='viewer', ok=(200, 'RegionList'),
   description='Read again after region.* events (the id of a default change is "default").')
op('POST', f'{V1}/regions', 'createRegion', 'Add a region', tag='regions', role='owner',
   ok=(201, 'RegionEnvelope'), errors=(400, 409), body='RegionCreate',
   description='Its key comes from the name. 409 conflict: it is there.')
op('DELETE', f'{V1}/regions/{{region_id}}', 'deleteRegion', 'Delete a region', tag='regions',
   role='owner', ok=(200, 'RegionResult'), errors=(404,), params=REGION_ID,
   description='Channels scoped to it have no region then (a channel.prefs_changed each). A '
               'deleted default is cleared on the radio too; after a warning DELETE '
               '/regions/default does that again.')
op('PUT', f'{V1}/regions/default', 'setDefaultRegion', 'Choose the default region',
   tag='regions', role='owner', ok=(200, 'RegionResult'), errors=(400, 404),
   body='DefaultRegion')
op('DELETE', f'{V1}/regions/default', 'clearDefaultRegion', 'No default region', tag='regions',
   role='owner', ok=(200, 'RegionResult'),
   description='Always told to the radio, also when no region is the default here.')
