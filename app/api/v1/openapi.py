"""The /api/v1 contract as an OpenAPI 3.0.3 document (R16).

A Python dict (the image has no YAML parser) served at
``GET /api/v1/openapi.json`` and committed as docs/v3/openapi-v1.json.
tests/test_api_v1_contract.py keeps it honest: every v1 route is documented
and every documented route exists, every ``$ref`` resolves, the ``x-mc-role``
of each operation matches app/auth/roles.py, and each documented
(operation, status) has a case whose real response validates against it.

Adding an endpoint: add its schemas to ``SCHEMAS`` and one ``op(...)`` call
below. Non-public operations get 401 automatically, owner-only and write
operations 403, and every operation a ``default`` error (an unexpected 500).
Path templates are OpenAPI's (``{device_id}``), with the full /api/v1 prefix.
"""

import copy

API_VERSION = '1.0.0'
TOKEN_HEADER = 'X-MC-Token'
RADIO_HEADER = 'X-MC-Radio'

ROLES = ('public', 'viewer', 'viewer_send', 'owner')
SAFE = ('get', 'head', 'options')


def ref(name: str) -> dict:
    return {'$ref': f'#/components/schemas/{name}'}


def nullable(schema: dict) -> dict:
    """OpenAPI 3.0 ignores siblings of $ref, so a nullable ref is an allOf."""
    if '$ref' in schema:
        # With a type: generators that ignore a bare allOf still see an object
        return {'type': 'object', 'nullable': True, 'allOf': [schema]}
    if 'enum' in schema:
        # 3.0.3: a nullable enum lists null itself
        return {**schema, 'nullable': True,
                'enum': [v for v in schema['enum'] if v is not None] + [None]}
    return {**schema, 'nullable': True}


def obj(props: dict, required=None, description: str = None, optional=()) -> dict:
    """An object; every property is required unless ``required`` says otherwise,
    but those in ``optional`` (keys added later, absent from older servers)."""
    schema = {'type': 'object', 'properties': props,
              'required': sorted(set(props if required is None else required) - set(optional))}
    if not schema['required']:
        del schema['required']
    if description:
        schema['description'] = description
    return schema


S = {'type': 'string'}
I = {'type': 'integer'}
B = {'type': 'boolean'}
NS = nullable(S)
NI = nullable(I)
NN = nullable({'type': 'number'})
CLIENT_ID = {**NS, 'maxLength': 64, 'pattern': '^[A-Za-z0-9._:-]{1,64}$'}
# A free-form object: its values may be null (a generated Map<String, Object?>)
FREE = {'type': 'object', 'additionalProperties': {'nullable': True}}
ROLE = {'type': 'string', 'enum': ['owner', 'viewer']}
ROOM_ROLES = ('admin', 'read_write', 'read_only', 'guest')
VIEWER_MODES_DOC = ('hidden', 'read', 'post')


def array(items: dict) -> dict:
    return {'type': 'array', 'items': items}


RADIO_KEY = {**NS, 'description': 'Public key of the radio this data belongs to; null before '
             'its first connect. Keep one cache per radio: the same channel has the same id '
             'on every radio'}

OPERATION_FIELDS = {
    'id': S, 'kind': S,
    'target': {**NS, 'description': 'What it acts on (a contact, a path...)'},
    'state': {'type': 'string', 'enum': ['running', 'succeeded', 'failed', 'cancelled']},
    'created_at': {'type': 'number', 'description': 'Unix seconds'},
    'finished_at': {**NN, 'description': 'Unix seconds; null while running'},
    'error': NS,
    'error_type': {**NS, 'description': 'Exception class name, e.g. RadioTimeout'},
    'cancellable': B,
}

SCHEMAS = {
    'Error': obj({'error': obj({
        'code': {'type': 'string', 'description': 'Stable machine-readable code, snake_case'},
        'message': {'type': 'string', 'description': 'Human-readable, may change'},
        'required_role': {'type': 'string', 'enum': ['owner'],
                          'description': 'On a 403 from the role check'},
        'channel': {'type': 'string', 'description': 'On a 409 channel_exists: the id of the '
                    'channel that is there'},
        'stored': {'type': 'boolean', 'description': 'On an error of PATCH /contacts/{public_key}: '
                   'true when the switches are stored and only the radio failed'},
        'field': {'type': 'string', 'description': 'Revision 10, on a 400 invalid_request or '
                  '409 conflict of the analyzer and observer writes: the body field at fault'},
        'reason': {'type': 'string', 'description': 'Revision 10, with field: why, stable '
                   'snake_case (required, invalid_type, invalid, out_of_range, unknown, '
                   'invalid_scheme, missing_placeholder, taken; more may come). Show your '
                   'own text for the pair, message otherwise'},
    }, required=['code', 'message'])}),
    'ServerInfo': obj({
        'name': S,
        'version': {'type': 'string', 'description': 'Release (SemVer) of the server'},
        'build': {'type': 'string', 'description': 'Build string the update checker compares'},
        'api_version': {'type': 'integer', 'description': '1: the /api/v1 of this document'},
        'api_revision': {'type': 'integer', 'description': 'Grows with every additive change '
                         'of v1. For messages and support; test features, not this'},
        'min_app': {**NS, 'description': 'Oldest app release (SemVer) this server still '
                    'serves; null: any. An older app tells its user to update the app'},
        'instance': {'type': 'string', 'description': 'Public, stable id of this server'},
        'features': {**array(S), 'description': 'What this server supports; '
                     'clients test features, not versions, and ignore unknown ones'},
        'auth': obj({
            'enabled': B,
            'setup_required': {'type': 'boolean', 'description': 'No owner password yet'},
            'demo': {**B, 'description': 'The public demo (MC_DEMO): visitors are viewers. '
                     'With feature auth.demo_device (revision 6) a client may join with '
                     'POST /auth/demo-device'},
            'methods': {**array({'type': 'string', 'enum': ['pairing_code', 'password']}),
                        'description': 'How a native client obtains a token'},
            'token_header': {'type': 'string', 'description': f'{TOKEN_HEADER}'},
        }),
    }),
    'OpenApiDocument': {'type': 'object', 'additionalProperties': True,
                        'required': ['openapi', 'info', 'paths']},
    # -- auth (R13) --------------------------------------------------------------
    'PairRequest': obj({'code': S, 'device_name': S}, required=['code']),
    'TokenRequest': obj({'password': S, 'device_name': S, 'role': ROLE}, required=['password']),
    'TokenIssued': obj({'token': {'type': 'string', 'description': f'Send as {TOKEN_HEADER}'},
                        'device_id': I, 'role': ROLE, 'name': S}),
    'DemoDeviceRequest': obj({'device_name': S}, required=[]),
    'DemoDeviceIssued': obj({
        'token': {'type': 'string', 'description': f'Send as {TOKEN_HEADER}'},
        'device_id': I,
        'role': {**ROLE, 'description': 'Always viewer'},
        'name': S,
        'idle_expiry_seconds': {'type': 'integer', 'description': 'The token is dropped '
                                'after this long unused (then 401 invalid_token: join again)'},
    }),
    'WebSessionCode': obj({
        'code': {'type': 'string', 'description': 'One-time, 256 random bits. Redeem within '
                 'expires_in seconds at signin_path; never log or store it'},
        'expires_in': {'type': 'integer', 'description': 'Seconds (60)'},
        'signin_path': {'type': 'string', 'description': 'Always /auth/app-signin (a web page, '
                        'not under /api/v1)'},
    }),
    'Me': obj({
        'role': ROLE,
        'kind': {'type': 'string', 'enum': ['session', 'token', 'anonymous', 'auth_off']},
        'device_id': NI, 'name': NS,
        'auth': {'type': 'string', 'enum': ['on', 'off']},
        'viewer_can_send': B,
    }),
    'Device': obj({
        'id': I, 'name': S, 'role': ROLE,
        'paired_via': {'type': 'string', 'enum': ['code', 'password', 'demo'],
                       'description': 'demo: joined the public demo (revision 6)'},
        'created_at': {'type': 'integer', 'description': 'Unix seconds'},
        'last_seen_at': {**NI, 'description': 'Unix seconds (updated at most every few minutes)'},
        'last_seen_ip': NS, 'user_agent': NS,
        'notify_enabled': {**B, 'description': 'Notifications for this device (R17)'},
        'notify_sound': {**B, 'description': 'Play a sound with them'},
    }),
    'DeviceList': obj({'devices': array(ref('Device'))}),
    'DeviceUpdate': obj({'name': S, 'role': ROLE, 'notify_enabled': B, 'notify_sound': B},
                        required=[]),
    'NotifySettings': obj({'settings': obj({
        'enabled': B, 'sound': B,
        'stored': {**B, 'description': 'False for a browser session or anonymous caller: '
                   'nothing is stored, the defaults are shown and the switch is the '
                   "client's own"},
    })}),
    'NotifySettingsUpdate': obj({'enabled': B, 'sound': B}, required=[]),
    'NotificationProfile': obj({
        'id': S, 'name': S, 'match': {'type': 'string', 'enum': ['any', 'all']},
        'rules': array(obj({'type': {'type': 'string', 'enum': ['mention', 'text', 'sender']},
                            'value': S}, required=['type'])),
    }),
    'NotificationProfileList': obj({'profiles': array(ref('NotificationProfile'))}),
    'ChannelUpdate': obj({
        'muted': B, 'favorite': B,
        'notify_profile': {**NS, 'description': 'A profile id, or null (or empty) for every message. '
                           '"*" (revision 15, feature notify_any_profile): any of the '
                           'profiles, one that passes is enough, also one made later. '
                           'Choosing a profile unmutes the channel'},
        'region': {**NS, 'description': 'Name of a region (GET /regions) the sends of this '
                   'channel are scoped to; null or empty: none. Read it back in Channel'},
    }, required=[]),
    'NotifyFrame': obj({
        'reason': {'type': 'string', 'enum': ['channel', 'profile', 'dm', 'room'],
                   'description': 'room: a post in a room server (R18)'},
        'profile': nullable(obj({'id': S, 'name': NS})),
        'conversation': NS, 'message': {**S, 'description': 'cm:<id> | dm:<id>. Unique per '
                                        'radio: de-duplicate alerts by (radio, message)'},
        'title': S, 'sender': S, 'preview': {**S, 'description': 'At most 120 characters'},
        'txt_type': I,
        'ts': {**NI, 'description': 'Unix seconds: when the server received the message (as '
               'Message.ts; SyncEvent.ts is in milliseconds)'},
        'sound': B,
        'radio': {**RADIO_KEY, 'description': 'Revision 3 (feature notify.radio): public key of '
                  'the radio the message came in on, as radio in /sync and X-MC-Radio; null '
                  'before its first connect. Absent from older servers'},
        'cursor': {'type': 'string', 'maxLength': 256,
                   'description': 'Revision 3 (feature notify.cursor): the position right after '
                   'this alert in the event log. In GET /notifications items and in the frames of '
                   'a notify-mode /api/v1/ws only (not in live frames of the full stream). '
                   'Resume or page from it to get each alert once. A notification cursor: it '
                   'skips events, so never use it as a /sync cursor of a cache'},
    }, required=['reason', 'profile', 'conversation', 'message', 'title', 'sender', 'preview',
                 'txt_type', 'ts', 'sound'],
       description='Body of a {"type": "notify", "notify": ...} frame on /api/v1/ws and an item '
                   'of GET /notifications'),
    'NotificationPage': obj({
        'notifications': {**array(ref('NotifyFrame')), 'description': 'Oldest first'},
        'cursor': {'type': 'string', 'maxLength': 256, 'description': 'since of the next page'},
        'more': B,
        'resync_required': B, 'resync_reason': {**NS, 'description': 'As in /sync'},
        'radio': RADIO_KEY,
    }),
    'DeviceEnvelope': obj({'device': ref('Device')}),
    'Revoked': obj({'revoked': I}),
    'PairingCodeRequest': obj({'role': ROLE, 'device_name': S}, required=[]),
    'PairingCodeIssued': obj({
        'code': {'type': 'string', 'description': 'One-time, shown once'},
        'role': ROLE, 'device_name': NS,
        'expires_at': {'type': 'integer', 'description': 'Unix seconds'},
        'server_url': S,
        'qr_payload': {'type': 'string', 'description': 'mcwebui://pair?v=1&url=...&code=...'},
        'qr_png': {'type': 'string', 'description': 'data: URL of the QR image'},
    }),
    'PairingState': obj({
        'state': {'type': 'string', 'enum': ['pending', 'used', 'expired']},
        'role': ROLE, 'device_name': NS,
        'expires_at': {'type': 'integer', 'description': 'Unix seconds'}, 'device_id': NI,
    }),
    'PairingStatus': obj({'pairing': nullable(ref('PairingState'))}),
    'Cancelled': obj({'cancelled': I}),
    'PasswordChange': obj({'current': S, 'new': S}),
    'PasswordChanged': obj({'changed': B, 'sessions_ended': I}),
    'AuthSettings': obj({'viewer_can_send': B, 'password_managed_by_env': B, 'demo': B}),
    'AuthSettingsUpdate': obj({'viewer_can_send': B}, required=[]),
    'Ended': obj({'ended': I}),
    # -- sync (R16) --------------------------------------------------------------
    'SyncEvent': obj({
        'cursor': {'type': 'string', 'description': 'Resume point right after this event'},
        'ts': {'type': 'integer', 'description': 'Unix milliseconds'},
        'type': {'type': 'string', 'description': 'e.g. message.added; ignore unknown types'},
        'kind': {'type': 'string', 'description': 'What the id names'},
        'id': S,
        'conversation': {**NS, 'description': 'c:<channel id> | d:<public key> | d:<12-hex sender prefix> (revision 4)'},
        'data': nullable(FREE),
    }, description='What changed, not the new state: re-read the resource'),
    'SyncPage': obj({
        'events': array(ref('SyncEvent')),
        'cursor': {'type': 'string', 'maxLength': 256,
                   'description': 'Opaque; send it back as since'},
        'more': {'type': 'boolean', 'description': 'Another page follows at once '
                 '(a viewer page may be empty and still have more)'},
        'resync_required': {'type': 'boolean', 'description': 'Keep the cursor, drop '
                            'local state, re-read the resources, then follow /sync'},
        'resync_reason': {**NS, 'description': 'no_cursor; log_changed (another radio, or a '
                          'restored database: compare radio); expired (older than the '
                          'kept events); ahead (the database went back in time)'},
        'radio': RADIO_KEY,
    }),
    # -- read model (R16) ----------------------------------------------------------
    'Delivery': obj({
        'status': {'type': 'string', 'description': 'pending, delivered or failed'},
        'attempt': NI, 'max_attempts': NI,
        'path': {**NS, 'description': 'Route the delivered attempt took (hex)'},
        'hash_size': {**I, 'description': 'Bytes per hop in path'},
        'snr': {**NN, 'description': 'SNR of the ACK; usually null, the radio tells it only '
                'for some routes'},
        'route': {**NS, 'description': 'How the ACK came; usually null, the radio tells it '
                  'only for some routes'},
    }, description='Delivery of an own direct message'),
    'Message': obj({
        'id': {'type': 'string', 'description': 'cm:<n> (channel) or dm:<n> (direct)'},
        'conversation': {**NS, 'description': 'c:<channel id> | d:<public key>; '
                         'd:<12-hex sender prefix> for an incoming DM stored without a contact '
                         '(revision 4); null for a sent DM whose contact was deleted and an '
                         'incoming one stored without a contact whose sender prefix is not '
                         'readable (old rows)'},
        'kind': {'type': 'string', 'enum': ['channel', 'direct']},
        'ts': {'type': 'integer', 'description': 'Unix seconds, as received or sent'},
        'sender_ts': {**NI, 'description': 'Unix seconds on the clock of the sender (may be '
                      'far off)'},
        'text': S,
        'own': {'type': 'boolean', 'description': 'Sent from this radio'},
        'sender': {**NS, 'description': 'Sender name (channel messages)'},
        'sender_prefix': {**NS, 'description': 'Incoming DM stored without a contact '
                          '(revision 4): the first 6 bytes of the sender key (12 hex), as '
                          'the DM named it; its conversation is d:<this>. Null otherwise, '
                          'also once the DM has moved to its contact'},
        'txt_type': I,
        'snr': NN,
        'path_len': NI,
        'echoes': {**NI, 'description': 'Copies heard (channel messages; incoming DMs since '
                   'revision 13, feature message.dm_echoes: null when its packet was not heard, '
                   'e.g. queued while nothing was connected); the list: '
                   'GET /messages/{id}/echoes'},
        'repeaters': {**nullable(array(S)), 'description': 'Own channel messages '
                      '(revision 7): the repeaters that repeated it, as the distinct first '
                      'hops of the copies heard, upper-case hex cut to the hash size of the '
                      'first copy, in the order heard (the web UI echo badge counts them). '
                      'Null for anything else; absent from servers before revision 7'},
        'delivery': nullable(ref('Delivery')),
        'author': {**nullable(ref('MessageAuthor')),
                   'description': 'Who wrote a room post (R18); null for anything else'},
        'hops': {**NI, 'description': 'From path_len; 0 also for a direct route'},
        'hash_size': {**NI, 'description': 'Bytes per hop of the path, 1 to 3'},
        'region': {**NS, 'description': 'Region the packet was sent to, when it is one of '
                   'the regions of this server (channel messages)'},
        'packet_hash': {**NS, 'description': 'For analyzer links (channel messages; incoming '
                        'DMs whose packet was heard, revision 13); null '
                        'when the packet is not known'},
        'can_resend': {**B, 'description': 'An own channel message whose packet is stored '
                       '(the firmware is checked by the resend)'},
        'echo_state': {**nullable({'type': 'string',
                                   'enum': ['waiting', 'resent', 'heard', 'failed']}),
                       'description': 'Own channel messages (revision 13, feature '
                       'message.echo_state): waiting: no repeater echo yet, the server is '
                       'checking (and resends once by itself after channel_resend.delay, see '
                       'Settings); resent: put on air again (automatically or by a resend), '
                       'checked again; heard: a repeater echoed it (also after failed); '
                       'failed: this radio heard no echo after the checks. It does not mean '
                       'the mesh never got it: the radio may just have heard no repeat. A later '
                       'resend of the same packet makes no new echo, since repeaters drop a '
                       'packet they already forwarded. Null for anything else and for '
                       'messages sent before revision 13. Changes come as message.updated'},
        'auto_resent': {**B, 'description': 'Revision 13: the server resent this own channel '
                        'message by itself (at most once)'},
        'rssi': {**NI, 'description': 'Revision 13: RSSI (dBm) of the copy of an incoming DM '
                 'the radio delivered; null for anything else'},
    }, optional=['repeaters', 'echo_state', 'auto_resent', 'rssi']),
    'MessageAuthor': obj({
        'prefix': {'type': 'string', 'description': 'First 4 bytes of the author key (8 hex)'},
        'public_key': {**NS, 'description': 'The one contact with that prefix (the room itself '
                       'for its system posts); null when none or several match'},
        'name': {**NS, 'description': "That contact's name; 'system' for the room's own posts"},
    }, description='Resolved when read: a contact learned later fills it in'),
    'ConversationRoom': obj({
        'can_post': {'type': 'boolean', 'description': 'The caller may post now: the radio '
                     'is logged in with a role that posts (and, for viewers, the room is '
                     "shared with viewers 'post' and viewers may send)"},
        'logged_in': {**B, 'description': 'Owners only'},
        'role': {**nullable({'type': 'string', 'enum': ['admin', 'read_write', 'read_only',
                                                       'guest']}),
                 'description': 'Owners only: the role of the session'},
        'viewers': {'type': 'string', 'enum': ['hidden', 'read', 'post'],
                    'description': 'Owners only'},
    }, required=['can_post']),
    'MessageEnvelope': obj({'message': ref('Message')}),
    'MessageList': obj({'messages': array(ref('Message'))}),
    'MessagePage': obj({
        'messages': {**array(ref('Message')), 'description': 'Oldest first'},
        'has_more': {'type': 'boolean', 'description': 'More messages beyond this page '
                     '(older ones without after, newer ones with after or at)'},
        'has_older': {**B, 'description': 'Messages older than this page exist'},
    }),
    'Conversation': obj({
        'id': {'type': 'string', 'description': 'c:<channel id> | d:<public key> | d:<12-hex sender prefix> (revision 4)'},
        'kind': {'type': 'string', 'enum': ['channel', 'direct', 'room'],
                 'description': 'room: a room server (R18); its id is still d:<public key>'},
        'name': S,
        'channel': {**NS, 'description': 'Channel id (channel conversations)'},
        'contact': {**NS, 'description': 'Public key (direct conversations); null in a '
                    'prefix conversation'},
        'contact_prefix': {**NS, 'description': 'Prefix conversation (d:<12 hex>, revision 4, '
                           'owners only): the sender key prefix. Its DMs came from a sender '
                           'this server holds no contact for (never resolved, or deleted). '
                           'name is the prefix too. When the key becomes known the DMs move '
                           'to d:<public key> (conversation.relinked, data.moved) and this '
                           'conversation is gone (404). Null for every other conversation'},
        'read_ts': {'type': 'integer', 'description': 'Read up to (unix seconds), 0 = never'},
        'unread_count': I,
        'attention_count': {**I, 'description': 'Unread messages that call for attention: '
                            'none on a muted channel, on a profile channel only those passing '
                            'the profile (R17). unread_count stays the plain count'},
        'muted': B,
        'favorite': {**B, 'description': 'Channel: its favourite switch. Direct and room '
                     '(revision 9): the contact\'s favourite flag on the radio '
                     '(contact.flags bit 0); false in a prefix conversation'},
        'notify_profile': {**NS, 'description': "The channel's notification profile id; "
                           '"*" since revision 15 (feature notify_any_profile): any of the '
                           'profiles; without any, every message alerts. Deleting a profile '
                           'does not change it'},
        'last_message': nullable(ref('Message')),
        'room': {**nullable(ref('ConversationRoom')), 'description': 'Room conversations only'},
    }),
    'ConversationEnvelope': obj({'conversation': ref('Conversation')}),
    'ConversationList': obj({'conversations': {**array(ref('Conversation')),
                                               'description': 'Order not significant'}}),
    'Channel': obj({
        'id': {'type': 'string', 'description': 'Stable id: k + 16 hex (hash of the key) '
               'or n + 16 hex (hash of the name). The key itself is never served'},
        'slot': {**NI, 'description': 'Device slot today; slots are reused, never an id'},
        'name': S,
        'conversation': S,
        'region': {**NS, 'description': 'Region scope of sends'},
        'is_public': {**B, 'description': 'The Public channel (slot 0): it cannot be deleted'},
    }),
    'ChannelEnvelope': obj({'channel': ref('Channel')}),
    'ChannelList': obj({'channels': array(ref('Channel'))}),
    'Contact': obj({
        'public_key': S, 'name': S,
        'type': {'type': 'integer', 'description': '1 chat, 2 repeater, 3 room, 4 sensor'},
        'flags': I, 'lat': NN, 'lon': NN,
        'last_advert': {**NI, 'description': 'Unix seconds on the clock of the node, from its '
                        'last advert (may be far off, even years ahead: compare with last_seen, '
                        'never with the server time)'},
        'first_seen': {**NI, 'description': 'Unix seconds (server clock)'},
        'last_seen': {**NI, 'description': 'Unix seconds (server clock)'},
        'source': NS, 'out_path_len': NI,
        'protected': B, 'no_auto_flood': B, 'ignored': B, 'blocked': B,
        'conversation': S,
        'path': {**NS, 'description': 'Its path on the radio (hex); empty: direct; null: flood, '
                 'unknown or not on the radio'},
        'hash_size': {**NI, 'description': 'Bytes per hop of path, 1 to 3'},
        'on_device': {**B, 'description': 'On the radio (source is how it became known)'},
        'pending': {**B, 'description': 'Waiting for approval (GET /contacts/pending)'},
    }),
    'ContactEnvelope': obj({'contact': ref('Contact')}),
    'ContactList': obj({'contacts': array(ref('Contact')), 'has_more': {
        'type': 'boolean', 'description': 'More follow after the last key (with limit)'},
        'as_of': {'type': 'integer', 'description': 'Revision 5 (feature contacts.changed_since), '
                  'only with changed_since: unix seconds (server clock), the changed_since of the '
                  'next call. A little before this answer was read, so a contact may come twice; '
                  'none is missed. When paging (limit, after) keep the as_of of the first page'}},
        required=['contacts', 'has_more']),
    'Radio': obj({
        'public_key': NS, 'name': NS,
        'connected': B,
        'lat': {**NN, 'description': 'Own position; null for viewers'}, 'lon': NN,
        'tx_power': NN, 'max_tx_power': NN, 'radio_freq': NN, 'radio_bw': NN,
        'radio_sf': NN, 'radio_cr': NN,
    }, description='The radio this server drives'),
    'RadioEnvelope': obj({'device': ref('Radio')}),
    # -- sending (R16) -------------------------------------------------------------
    'SendRequest': obj({'text': {'type': 'string',
                                 'description': 'At most 200 bytes of UTF-8 once trimmed'},
                        'client_id': {**CLIENT_ID, 'description':
                                      'Your own id of this send: use a random UUID. Ids are '
                                      'per radio and per paired device, browser session or, '
                                      'without a login, client address. Repeating a send '
                                      'with the same id and text never transmits twice, and '
                                      'is answered even when the conversation is gone: 200 '
                                      'with the first message; 410 message_deleted when that '
                                      'is gone; 504 again when the radio never answered and '
                                      '502 again when it refused (either way it may be on '
                                      'air: a new id only when the user says so); 409 '
                                      'send_in_progress; 409 client_id_reused for another '
                                      'text. After an error before the radio was given the '
                                      'packet (400, 403, 404, 503, 409 radio_changed, '
                                      'login_required or read_only, 504 scope_timeout, '
                                      'and 502 when the region was refused) the id is free. Kept '
                                      'for a week or longer'}}, required=['text']),
    'ReadRequest': obj({
        'ts': {'type': 'integer', 'minimum': 0, 'description': 'Read up to (unix seconds); '
               'clamped to the newest message'},
        'message_id': {'type': 'string', 'description': 'Read up to this message of the '
                       'conversation'},
    }, required=[], description='One of ts or message_id. A marker never moves back'),
    # -- operations (R16) ----------------------------------------------------------
    'Operation': obj(OPERATION_FIELDS),
    'OperationProgressInfo': obj({
        'done': {'type': 'integer', 'description': 'Steps done; may be absent'},
        'total': {'type': 'integer', 'description': 'Steps in all; may be absent'},
        'field': {'type': 'string', 'description': 'repeater.settings.*: the setting'},
        'status': {'type': 'string', 'description': 'repeater.settings.*: how it went, as in '
                   'the result; not_tried for what was left out'},
        'public_key': {'type': 'string', 'description': 'contacts.approve: the contact'},
        'outcome': {'type': 'string', 'description': 'contacts.approve: as in the result'},
        'phase': {'type': 'string', 'description': 'contacts.cleanup: backup, then delete'},
        'deleted': {'type': 'integer', 'description': 'contacts.cleanup: contacts deleted so far'},
        'failed': {'type': 'integer', 'description': 'contacts.cleanup: contacts not deleted so far'},
    }, required=[], description='One step of an operation; the members depend on the kind'),
    'OperationProgress': obj({**OPERATION_FIELDS, 'info': ref('OperationProgressInfo')},
                             description='The operation of an operation.progress frame '
                             '(GET /ws): only there it has info'),
    'OperationWithResult': obj({**OPERATION_FIELDS, 'progress': {
        **nullable(ref('OperationProgressInfo')), 'description': 'Revision 14 (feature '
        'operations.progress): the info of its last operation.progress; also of a cancelled '
        'one. Null when it made none; absent on a 202'}, 'result': {
        'nullable': True, 'description': 'Kind-specific; null unless succeeded, absent on '
        'a 202'}}, required=list(OPERATION_FIELDS)),
    'OperationEnvelope': obj({'operation': ref('Operation')}),
    'OperationResultEnvelope': obj({'operation': ref('OperationWithResult')}),
    'OperationList': obj({'operations': {**array(ref('Operation')), 'description': 'Newest first'}}),
    'OperationRequest': obj({
        'kind': {'type': 'string', 'description': 'One of GET /capabilities'},
        'params': FREE,
    }, required=['kind']),
    'Capability': obj({
        'kind': S, 'cancellable': B,
        'sensitive': {'type': 'boolean', 'description': 'Result is never pushed; read it with GET'},
        'owner_only': B,
        'quick': {'type': 'boolean', 'description': 'POST waits up to 5 s for it'},
    }),
    'CapabilityList': obj({'capabilities': array(ref('Capability'))}),
    # -- room servers (R18) --------------------------------------------------------
    'RoomSession': obj({
        'logged_in': B,
        'role': {**nullable({'type': 'string', 'enum': list(ROOM_ROLES)}),
                 'description': 'guest cannot post (the room drops it without an ACK)'},
        'logged_in_at': {**NN, 'description': 'Unix seconds'},
        'last_heard': {**NN, 'description': 'Last text from the room (unix seconds)'},
        'stale': {'type': 'boolean', 'description': 'The radio reconnected since the '
                  'login: the room may have stopped pushing posts; log in again'},
    }, description="The radio's session with the room (in memory; a restart forgets it)"),
    'Room': obj({
        'public_key': S, 'name': S,
        'conversation': {**S, 'description': 'd:<public key>: its posts'},
        'viewers': {'type': 'string', 'enum': list(VIEWER_MODES_DOC),
                    'description': 'What viewers may do: hidden (nothing), read, post'},
        'can_post': {'type': 'boolean', 'description': 'The caller may post now'},
        'has_password': {**B, 'description': 'Owners only: a password is saved'},
        'auto_login': {**B, 'description': 'Owners only: logged in again after a connect '
                       'and periodically (needs a saved password)'},
        'muted': {**B, 'description': 'Owners only: posts do not notify'},
        'last_login_at': {**NI, 'description': 'Unix seconds. Owners only'},
        'last_login_role': {**nullable({'type': 'string', 'enum': list(ROOM_ROLES)}),
                            'description': 'Owners only'},
        'session': {'allOf': [ref('RoomSession')], 'description': 'Owners only'},
    }, required=['public_key', 'name', 'conversation', 'viewers', 'can_post'],
       description='A room server contact (type 3)'),
    'RoomEnvelope': obj({'room': ref('Room')}),
    'RoomList': obj({'rooms': array(ref('Room'))}),
    'RoomUpdate': obj({
        'password': {**NS, 'description': 'Write-only; null or empty forgets the saved one'},
        'auto_login': B,
        'viewers': {'type': 'string', 'enum': list(VIEWER_MODES_DOC)},
        'muted': B,
    }, required=[]),
    'RoomLogin': obj({
        'password': {**NS, 'description': 'Absent or null: the saved one (none saved: '
                     'blank, which resumes an existing ACL entry); empty: blank'},
        'save': {**B, 'description': 'Keep the given password (sealed) for re-logins'},
    }, required=[]),
}

ERROR_RESPONSE = {'$ref': '#/components/responses/Error'}

PATHS: dict = {}


def op(method: str, path: str, operation_id: str, summary: str, *, tag: str, role: str,
       ok, errors=(), params=None, body: str = None, query=None, description: str = None):
    """Document one operation. ``ok`` is (status, schema name) or a list of them."""
    assert role in ROLES, role
    method = method.lower()
    responses = {}
    for status, schema in ([ok] if isinstance(ok, tuple) else ok):
        responses[str(status)] = {'description': 'OK' if status < 300 else 'Accepted',
                                  'content': {'application/json': {'schema': ref(schema)}}}
    statuses = set(errors)
    if role != 'public':
        statuses.add(401)
    if role in ('owner', 'viewer_send') or (role != 'public' and method not in SAFE):
        statuses.add(403)
    for status in sorted(statuses):
        responses[str(status)] = ERROR_RESPONSE
    responses['default'] = ERROR_RESPONSE
    operation = {'operationId': operation_id, 'summary': summary, 'tags': [tag],
                 'x-mc-role': role, 'responses': responses}
    if description:
        operation['description'] = description
    if role == 'public':
        operation['security'] = []
    parameters = []
    for name, schema in (params or {}).items():
        parameters.append({'name': name, 'in': 'path', 'required': True, 'schema': schema})
    if method not in SAFE and not path.startswith(f'{V1}/auth/'):
        # app/api/v1/radio_guard.py: every write but device management
        responses.setdefault('409', ERROR_RESPONSE)
        parameters.append({'name': RADIO_HEADER, 'in': 'header', 'required': False,
                           'schema': {'type': 'string'},
                           'description': 'Public key of the radio this write is meant for; '
                           'another radio: 409 radio_changed, nothing is done'})
    for name, (schema, text) in (query or {}).items():
        parameters.append({'name': name, 'in': 'query', 'required': False, 'schema': schema,
                           'description': text})
    if parameters:
        operation['parameters'] = parameters
    if body:
        operation['requestBody'] = {'required': True,
                                    'content': {'application/json': {'schema': ref(body)}}}
    PATHS.setdefault(path, {})[method] = operation
    return operation


V1 = '/api/v1'
AUTH_OFF = 409     # every /auth route but /auth/me while MC_AUTH=off ('auth_disabled')

# -- server -----------------------------------------------------------------------
op('GET', f'{V1}/server', 'getServer', 'What this server is and supports', tag='server',
   role='public', ok=(200, 'ServerInfo'),
   description='The first call of a client: features and auth setup, no credentials needed.')
op('GET', f'{V1}/openapi.json', 'getOpenApi', 'This document', tag='server', role='public',
   ok=(200, 'OpenApiDocument'))

# -- auth (R13) ---------------------------------------------------------------------
op('POST', f'{V1}/auth/pair', 'pairWithCode', 'Exchange a one-time pairing code for a token',
   tag='auth', role='public', ok=(201, 'TokenIssued'), errors=(401, AUTH_OFF, 429),
   body='PairRequest')
op('POST', f'{V1}/auth/token', 'issueToken', 'Exchange the owner password for a token',
   tag='auth', role='public', ok=(201, 'TokenIssued'), errors=(400, 401, AUTH_OFF, 429),
   body='TokenRequest')
op('POST', f'{V1}/auth/demo-device', 'joinDemo',
   'Join the public demo: a viewer token without a pairing code',
   tag='auth', role='public', ok=(201, 'DemoDeviceIssued'), errors=(404, 429),
   body='DemoDeviceRequest',
   description='Revision 6 (feature auth.demo_device, advertised only while the server runs '
               'as the public demo, MC_DEMO). Elsewhere 404 not_found. The token is a viewer: '
               'what an anonymous visitor of the demo web UI may do, with notification '
               'switches and client ids of its own (read markers are shared by everyone). '
               'A token unused for idle_expiry_seconds (14 days), the least recently used '
               'beyond 200 demo devices, and every demo token once the server leaves demo '
               'mode, are dropped: the next request is 401 invalid_token. Joins are limited '
               'per client address and in total: 429 too_many_attempts with Retry-After.')
op('POST', f'{V1}/auth/web-session-code', 'createWebSessionCode',
   'A one-time code that signs the app\'s web view in as this device',
   tag='auth', role='viewer', ok=(201, 'WebSessionCode'), errors=(403, 429),
   description='Revision 8 (feature auth.web_session). Device tokens only: a browser session '
               'or the anonymous demo visitor gets 403 token_required. Open the web view at '
               'signin_path with code, next (a same-site path such as /repeaters/manage?pubkey=..., '
               'default /) and optionally embed=app, theme=light|dark, lang=<code>, as a form POST '
               '(application/x-www-form-urlencoded) loaded by the app itself. Since revision 9 '
               'a GET or a code in the query string signs nobody in (it only redirects), and a '
               'request sent by another site (Sec-Fetch-Site cross-site or same-site, or a '
               'foreign Origin) is refused the same way. The server sets its normal session cookie and answers 302 to '
               'next. The session has the device\'s role at every request (owner, viewer; a demo '
               'device stays a viewer), lasts 12 hours sliding, and ends when the device is '
               'revoked or dropped; a device keeps at most 3 (the oldest ends). The code is single-use, '
               'bound to this device and valid for '
               'expires_in seconds (60); a bad, used or expired code just redirects without '
               'signing in (the page then shows the login, or the demo viewer). A browser '
               'already signed in as the owner keeps that session. At most 30 codes per device '
               'per 10 minutes, and at most 3 outstanding: a new code voids the device\'s oldest '
               'unused one (429 too_many_attempts with Retry-After past the rate). With MC_AUTH=off a code '
               'is still returned and the sign-in page just redirects. Deep links into the web '
               'UI and the embed parameters: docs/v3/web-ui-deep-links.md.')
op('GET', f'{V1}/auth/me', 'getMe', 'Who the caller is', tag='auth', role='viewer',
   ok=(200, 'Me'))
op('GET', f'{V1}/auth/devices', 'listDevices', 'Paired app tokens', tag='auth', role='owner',
   ok=(200, 'DeviceList'), errors=(AUTH_OFF,))
DEVICE_ID = {'device_id': {'type': 'integer'}}
op('PATCH', f'{V1}/auth/devices/{{device_id}}', 'updateDevice',
   'Rename a device, change its role or its notification switches',
   tag='auth', role='owner', ok=(200, 'DeviceEnvelope'), errors=(400, 404, AUTH_OFF),
   params=DEVICE_ID, body='DeviceUpdate')
op('DELETE', f'{V1}/auth/devices/{{device_id}}', 'revokeDevice', 'Revoke one device token',
   tag='auth', role='owner', ok=(200, 'Revoked'), errors=(404, AUTH_OFF), params=DEVICE_ID)
op('POST', f'{V1}/auth/devices/revoke-all', 'revokeAllDevices', 'Revoke every device token',
   tag='auth', role='owner', ok=(200, 'Revoked'), errors=(AUTH_OFF,))
op('POST', f'{V1}/auth/pairing-codes', 'createPairingCode', 'Issue a pairing code and its QR',
   tag='auth', role='owner', ok=(201, 'PairingCodeIssued'), errors=(400, AUTH_OFF),
   body='PairingCodeRequest')
op('GET', f'{V1}/auth/pairing-codes/current', 'getPairingStatus', 'State of the latest code',
   tag='auth', role='owner', ok=(200, 'PairingStatus'), errors=(AUTH_OFF,))
op('DELETE', f'{V1}/auth/pairing-codes/current', 'cancelPairing', 'Cancel open codes',
   tag='auth', role='owner', ok=(200, 'Cancelled'), errors=(AUTH_OFF,))
op('PUT', f'{V1}/auth/password', 'changePassword', 'Change the owner password',
   tag='auth', role='owner', ok=(200, 'PasswordChanged'), errors=(400, 401, AUTH_OFF, 429),
   body='PasswordChange')
op('GET', f'{V1}/auth/settings', 'getAuthSettings', 'Auth settings', tag='auth', role='owner',
   ok=(200, 'AuthSettings'), errors=(AUTH_OFF,))
op('PUT', f'{V1}/auth/settings', 'putAuthSettings', 'Change auth settings', tag='auth',
   role='owner', ok=(200, 'AuthSettings'), errors=(400, AUTH_OFF), body='AuthSettingsUpdate')
op('POST', f'{V1}/auth/sessions/logout-others', 'logoutOtherSessions',
   'End every other browser session', tag='auth', role='owner', ok=(200, 'Ended'),
   errors=(AUTH_OFF,))

# -- sync (R16) -----------------------------------------------------------------------
op('GET', f'{V1}/sync', 'getSync', 'Events after a cursor', tag='sync', role='viewer',
   ok=(200, 'SyncPage'), errors=(400,),
   query={'since': ({'type': 'string'},
                    'Cursor from the previous page (at most 256 characters); without it, '
                    'or with one this server cannot continue: resync_required'),
          'limit': ({'type': 'integer', 'minimum': 1, 'maximum': 1000, 'default': 500},
                    'Events per page')},
   description='Event types this list does not name are ignored. message.added / '
               'message.updated carry the message conversation; an incoming DM from a '
               'sender without a contact names its prefix conversation d:<12 hex> '
               '(revision 4). conversation.relinked: stored DMs changed conversation '
               "(id the contact key, or '*' for several); data.count is how many. "
               'data.moved (revision 4) lists {from, to} conversation pairs: the DMs of '
               'from moved to to (a prefix conversation into its contact once the key is '
               'known; a deleted contact into its prefix conversation, after contact.deleted). '
               'Re-read both conversations and their messages (the message ids stay); '
               'drop from when it answers 404. The read marker carries over both ways: '
               'd:<prefix> writes dm_pk_<prefix>, which d:<public key> reads too, and '
               'd:<prefix> reads the marker of a full key with that prefix. Viewers see '
               'these events too (ids only); the conversations stay owner-only.')

# -- read model (R16) -------------------------------------------------------------------
CONV_ID = {'conversation_id': {'type': 'string', 'description': 'c:<channel id> | d:<public key> | d:<12-hex sender prefix> (revision 4)'}}
op('GET', f'{V1}/conversations', 'listConversations', 'Channels and direct conversations',
   tag='conversations', role='viewer', ok=(200, 'ConversationList'))
op('GET', f'{V1}/conversations/{{conversation_id}}', 'getConversation', 'One conversation',
   tag='conversations', role='viewer', ok=(200, 'ConversationEnvelope'), errors=(404,),
   params=CONV_ID)
op('GET', f'{V1}/conversations/{{conversation_id}}/messages', 'listConversationMessages',
   'A page of messages, oldest first', tag='conversations', role='viewer',
   ok=(200, 'MessagePage'), errors=(400, 404), params=CONV_ID,
   query={'before': ({'type': 'string'}, 'A message id of this conversation: the messages '
                     'just older than it'),
          'after': ({'type': 'string'}, 'A message id of this conversation: the messages '
                    'just newer than it (not with before)'),
          'at': ({'type': 'integer', 'minimum': 0}, 'Unix seconds: the first messages from '
                 'then on, e.g. to open a day (not with before or after). Go on with after, '
                 'and back with before'),
          'limit': ({'type': 'integer', 'minimum': 1, 'maximum': 200, 'default': 50},
                    'Messages per page')},
   description='Without before/after/at: the newest messages. Keyset-paged, stable while '
               'new messages arrive.')
op('GET', f'{V1}/messages', 'getMessagesByIds', 'Messages by id (after a message.* event)',
   tag='conversations', role='viewer', ok=(200, 'MessageList'), errors=(400,),
   query={'ids': ({'type': 'string'}, 'Comma-separated cm:<n> / dm:<n>, at most 200; '
                  'unknown ones are left out')})
op('GET', f'{V1}/messages/{{message_id}}', 'getMessage', 'One message', tag='conversations',
   role='viewer', ok=(200, 'MessageEnvelope'), errors=(404,),
   params={'message_id': {'type': 'string', 'description': 'cm:<n> | dm:<n>'}})
op('GET', f'{V1}/contacts', 'listContacts', 'Known contacts', tag='contacts', role='viewer',
   ok=(200, 'ContactList'), errors=(400,),
   query={'limit': ({'type': 'integer', 'minimum': 1, 'maximum': 1000},
                    'Page size, in key order; without it every contact (it can be '
                    'thousands)'),
          'after': ({'type': 'string'}, 'The last public key of the page before'),
          'type': ({'type': 'integer'}, 'Only this node type'),
          'source': ({'type': 'string'}, 'Only this source, e.g. device'),
          'changed_since': ({'type': 'integer', 'minimum': 0},
                            'Revision 5 (feature contacts.changed_since): only the contacts whose '
                            'stored row changed at or after this time, unix seconds on the server '
                            'clock: pass the as_of of an earlier answer, never a client clock. '
                            'Covers what is no event (last_seen, last_advert: heard again) and the '
                            'row changes that are (contact.changed). Not covered, follow the events: '
                            'hard deletes (contact.deleted), ignored and blocked (contact.changed, '
                            'blocklist.changed), on_device and pending (contact.changed, '
                            'contact.pending_changed). After resync_required or a radio change, read '
                            'everything again. Combines with the other parameters')},
   description='Revision 5: a client that keeps the contacts reads them once and then only '
               'changed_since=<as_of>. On the test server (6243 contacts) the full list is about '
               '3 MB of JSON; the contacts heard in an hour were about 100 (50 kB).')
op('GET', f'{V1}/contacts/{{public_key}}', 'getContact', 'One contact', tag='contacts',
   role='viewer', ok=(200, 'ContactEnvelope'), errors=(404,),
   params={'public_key': {'type': 'string', 'description': '64 hex'}})
op('GET', f'{V1}/channels', 'listChannels', 'Channels on the radio', tag='channels',
   role='viewer', ok=(200, 'ChannelList'))
op('GET', f'{V1}/channels/{{channel_id}}', 'getChannel', 'One channel', tag='channels',
   role='viewer', ok=(200, 'ChannelEnvelope'), errors=(404,),
   params={'channel_id': {'type': 'string'}})
op('GET', f'{V1}/device', 'getDevice', 'The radio', tag='device', role='viewer',
   ok=(200, 'RadioEnvelope'))

# -- notifications (R17) -----------------------------------------------------------------
op('PATCH', f'{V1}/channels/{{channel_id}}', 'updateChannel',
   'Mute, favourite, notification profile or region of a channel', tag='channels',
   role='owner', ok=(200, 'ConversationEnvelope'), errors=(400, 404),
   params={'channel_id': {'type': 'string'}}, body='ChannelUpdate',
   description='Any bad field changes nothing. Answers the conversation; Channel.region is in '
               'GET /channels/{channel_id}.')
op('GET', f'{V1}/notifications/settings', 'getNotifySettings',
   "The caller's own notification switches", tag='notifications', role='viewer',
   ok=(200, 'NotifySettings'))
op('PATCH', f'{V1}/notifications/settings', 'updateNotifySettings',
   "Change the caller's own notification switches (paired devices only)",
   tag='notifications', role='viewer', ok=(200, 'NotifySettings'), errors=(400, 409),
   body='NotifySettingsUpdate',
   description='Any signed-in device, viewers too. A browser session gets 409 not_a_device: '
               'its switch is kept by the browser.')
op('GET', f'{V1}/notifications', 'listMissedNotifications', 'Alerts since a cursor',
   tag='notifications', role='viewer', ok=(200, 'NotificationPage'), errors=(400,),
   query={'since': ({'type': 'string'}, 'A cursor of /sync or /ws: the last one the client '
                    'was live at'),
          'limit': ({'type': 'integer', 'minimum': 1, 'maximum': 200, 'default': 50},
                    'Notifications per page')},
   description='What the notify frames of the messages after the cursor would have been, '
               'with the rules as they are now: no own, blocked or meanwhile read messages, '
               'and only what the caller may read. A paired device with notifications off '
               'gets none. A page may be empty and still have more. Follow /sync from your '
               'own cursor: this one only pages here. With resync_required the gap is too '
               'long: use attention_count.')
op('GET', f'{V1}/notification-profiles', 'listNotificationProfiles',
   'The shared notification profiles', tag='notifications', role='viewer',
   ok=(200, 'NotificationProfileList'))

# -- sending (R16) -------------------------------------------------------------------------
op('POST', f'{V1}/conversations/{{conversation_id}}/messages', 'sendMessage',
   'Send a message', tag='conversations', role='viewer_send',
   ok=[(200, 'MessageEnvelope'), (201, 'MessageEnvelope')],
   errors=(400, 404, 409, 410, 502, 503, 504), params=CONV_ID, body='SendRequest',
   description='201 once the radio took it, 200 for a repeat of a client_id that was sent, '
               '410 message_deleted when that message is gone. 504 radio_timeout: no answer '
               'from the radio, or it was swapped right after; 502: a refusal; the message '
               'may still have gone out (replies of the radio name no command). 504 '
               'scope_timeout: no answer to the region command that comes first, nothing was '
               'sent. 409 radio_changed, also without the header: the radio or '
               'the channel changed while the send waited, nothing was sent. A DM is then retried in the background; follow '
               'message.updated events and delivery. Viewers only with viewer_can_send, '
               'and only to chat contacts and to rooms shared with viewers post (403 for '
               'repeaters, sensors and other rooms). Revision 14 (feature dm.not_on_device): a '
               'known contact that is not on the radio is 409 not_on_device, nothing was sent; '
               'POST /contacts/{public_key}/push puts it there, and the client_id may be used '
               'again (404 not_found before). A room post: 409 login_required '
               'without a session, 409 read_only for the guest role, before anything is sent. '
               'A reply in a prefix conversation d:<12 hex> (revision 4, owners only) goes to '
               'the one contact of the radio with that key prefix; the conversation then '
               'moves to d:<public key> (conversation.relinked) and the answer names that. '
               '404 recipient_unknown when the radio holds no such contact (it cannot '
               'address a DM by prefix), 400 when several share it; nothing is sent.')
op('POST', f'{V1}/conversations/{{conversation_id}}/read', 'markConversationRead',
   'Move the read marker', tag='conversations', role='viewer_send',
   ok=(200, 'ConversationEnvelope'), errors=(400, 404), params=CONV_ID, body='ReadRequest',
   description='There is one read marker per conversation on the server, shared by everyone '
               'who reads: the web UI, owner and viewer apps, and on a demo server every demo '
               'device and anonymous visitor too.')

# -- operations (R16) ----------------------------------------------------------------------
OP_ID = {'op_id': {'type': 'string'}}
op('GET', f'{V1}/capabilities', 'listCapabilities', 'Operation kinds this server runs',
   tag='operations', role='owner', ok=(200, 'CapabilityList'))
op('GET', f'{V1}/operations', 'listOperations', 'Operations of the last hour',
   tag='operations', role='owner', ok=(200, 'OperationList'), errors=(400,),
   query={'kind': ({'type': 'string'}, 'Only this kind'),
          'state': ({'type': 'string', 'enum': ['running', 'succeeded', 'failed', 'cancelled']},
                    'Only this state')})
op('GET', f'{V1}/operations/{{op_id}}', 'getOperation', 'An operation and its result',
   tag='operations', role='owner', ok=(200, 'OperationResultEnvelope'), errors=(404,),
   params=OP_ID, description='404 also after a restart: operations live in memory, an '
   'hour after they finish.')
op('POST', f'{V1}/operations', 'startOperation', 'Start an operation', tag='operations',
   role='owner', ok=[(200, 'OperationResultEnvelope'), (202, 'OperationResultEnvelope')],
   errors=(400, 409, 429, 503), body='OperationRequest',
   description='Validates first (400 starts nothing). 202 with the running operation; '
               'a quick kind finished within 5 s is answered 200 with its outcome, '
               'succeeded or failed. Follow operation.* events or poll GET. device.configure: '
               'radio {freq, bw, sf, cr, repeat?}; with client repeat on the firmware takes '
               'only its repeat frequencies. repeat absent: kept; false: turned off.')
op('POST', f'{V1}/operations/{{op_id}}/cancel', 'cancelOperation', 'Ask an operation to stop',
   tag='operations', role='owner', ok=(200, 'OperationEnvelope'), errors=(404, 409),
   params=OP_ID, description='A finished operation answers its state as is; 409 when the '
   'kind cannot be cancelled.')

# -- room servers (R18) ----------------------------------------------------------------------
ROOM_PK = {'public_key': {'type': 'string', 'description': '64 hex'}}
op('GET', f'{V1}/rooms', 'listRooms', 'Room servers', tag='rooms', role='viewer',
   ok=(200, 'RoomList'), description='Owners: every room server contact. Viewers: the '
   'rooms shared with them, without the owner-only fields.')
op('GET', f'{V1}/rooms/{{public_key}}', 'getRoom', 'One room server', tag='rooms',
   role='viewer', ok=(200, 'RoomEnvelope'), errors=(404,), params=ROOM_PK,
   description='404 also for a room not shared with viewers.')
op('PATCH', f'{V1}/rooms/{{public_key}}', 'updateRoom',
   'Saved password, auto-login, what viewers may do, mute', tag='rooms', role='owner',
   ok=(200, 'RoomEnvelope'), errors=(400, 404), params=ROOM_PK, body='RoomUpdate')
op('POST', f'{V1}/rooms/{{public_key}}/login', 'loginRoom', 'Log in to a room',
   tag='rooms', role='owner', ok=(202, 'OperationEnvelope'), errors=(400, 404, 429, 503),
   params=ROOM_PK, body='RoomLogin',
   description='Starts a room.login operation; follow it like any other. A wrong password '
               'and an unreachable room both fail with RadioTimeout; a room with read-only '
               'access may grant the guest role to any password.')
op('POST', f'{V1}/rooms/{{public_key}}/logout', 'logoutRoom', 'Log out of a room',
   tag='rooms', role='owner', ok=(200, 'RoomEnvelope'), errors=(404,), params=ROOM_PK,
   description='Local: the room keeps the login and may still push posts (they are '
               'stored). Turns auto_login off.')

# -- live stream (R16) -----------------------------------------------------------------------
WS_PROTOCOL = '''A WebSocket (JSON text frames). Not callable as plain HTTP (400).

1. Connect to ws(s)://<server>/api/v1/ws. Past a connection limit it closes
   1013 (retry later): sockets before their auth frame 8 in all and 4 per
   address, 8 per address in all, and the long-lived limit of the server,
   of which viewers get half. For a handshake that carries a valid X-MC-Token
   (recommended for apps) or session cookie only the last one applies.
   A browser page of another origin is closed 1008.
2. With auth on, send {"type": "auth", "token": "<device token>"}
   (apps) or {"type": "auth", "csrf": "<CSRF value>"} (a browser page; the
   session cookie travels with the handshake) within 3 s. A handshake with a
   valid X-MC-Token is enough on its own: the server answers at once and
   ignores the auth frame, early or late. Send it all the same: some
   pre-release 3.0.0 servers wait for it and close 4001 when it is late.
   A refused credential in the auth frame: close 4001. Nothing in time, or
   another frame first: close 1008 (no credential was refused: reconnect with
   backoff). With auth off nothing is
   needed (an auth frame is ignored). The server answers
   {"type": "ready", "role": "owner|viewer", "auth": "on|off", "ping_interval": 25,
   "radio": "<public key>|null"}.
3. Within 10 s (else 1008) send {"type": "resume", "cursor": "<cursor>"} with the cursor of /sync or
   of the last event received. The server replays the events after it as
   {"type": "event", "event": <SyncEvent>} and then sends
   {"type": "caught_up", "cursor": "<cursor>"}. Without a usable cursor it
   sends {"type": "resync_required", "cursor": "<head>", "reason", "radio"} first
   (as in /sync): keep that cursor, re-read the resources. Nothing is lost or repeated between the
   replay and the live events. A replay longer than 20 pages of /sync is
   cut with 4008: catch up with /sync, then resume.
   Optional fields of resume (revision 3; features ws.notify_mode and
   ws.ping_interval): "mode": "all" (the default, everything below) or
   "notify", and, with "notify" only, "ping_interval": <integer seconds>.
   As on an older server, an unknown mode gives the full stream and a
   ping_interval that is not an integer, or outside notify mode, is
   ignored. An older server ignores both fields and streams everything:
   check the features, or that caught_up says "mode": "notify".
   Revision 5 (feature ws.notify_read_markers), with "notify" only:
   "read_markers": true (anything else counts as absent).
3a. Notify mode, for a background service that only shows alerts. Use a
   notification cursor here, not the cursor of the app's /sync cache: the
   one of the last alert or caught_up/pong of a notify socket, or the
   cursor of GET /notifications. The server sends the alerts after the
   cursor as {"type": "notify", "notify": <NotifyFrame>} (the items of GET
   /notifications?since=<cursor>, same rules and device switches; each
   with its cursor), then {"type": "caught_up", "cursor", "mode": "notify",
   "ping_interval": <s>}. Live: one notify frame per alert, sent once the
   message is stored (each with its cursor), and nothing else unasked: no
   event, operation, operation.result, device_status or observer_status
   frames. A ping is
   answered {"type": "pong", "cursor": <cursor>}: the position the alerts
   have been sent up to, so a quiet socket keeps a fresh resume point.
   Resuming from the newest cursor received gives every alert exactly once
   (an alert read meanwhile elsewhere is not sent; de-duplicating by
   (radio, message) costs nothing). Without a usable cursor:
   resync_required (as above, no alerts replayed) and caught_up; continue
   from that cursor. Far behind (more than about 20000 events to scan): the
   alerts of the first 20000 or so, then {"type": "progress", "cursor"} (how
   far they were sent) and close 4008: resume from that cursor (or page
   GET /notifications from it). Rules of the alerts are those of GET
   /notifications: a room's re-sent backlog counts as old when it was more
   than 15 minutes old on arrival (live frames of the full stream use the
   room login time). ping_interval is honoured for paired devices (device
   tokens) only, others get 25; it is clamped
   to 25..300 s and takes effect after the next server ping; the server
   then closes 1008 when a ping stays unanswered for that long, so a dead
   peer is noticed within twice it. Behind a proxy with an idle timeout
   (nginx's default is 60 s) keep your own ping frames shorter than that
   timeout. A new notify socket of the same paired device closes the older
   one with 4010.
   Revision 5 (feature ws.notify_settings): caught_up also carries
   "notify_settings": {"enabled": <bool>, "sound": <bool>}, the switches the
   alerts follow (a paired device's own, PATCH /notifications/settings;
   other clients always true). With enabled false no alert is sent, and
   the ones of that time are not sent later either: the cursor moves on.
   While connected, a change sends {"type": "notify_settings",
   "notify_settings": {"enabled", "sound"}} (the state when sent).
   Revision 5 (feature ws.notify_read_markers), when the resume asked for
   read_markers: caught_up says "read_markers": true, and each read marker
   that moves comes as {"type": "read", "conversation": "<id>", "ts":
   <unix seconds>, "cursor": "<cursor>"}: the missed ones on resume, then
   live, in log order with the alerts, each with its cursor (a notification
   cursor, as an alert's). Read markers are the server's, one per
   conversation for all clients: one moved by any client (the web page, the
   app) is sent. Clear the alerts of that conversation whose ts is at or
   before it. A viewer gets those of conversations it may read only:
   channels, and DMs with chat contacts and shared rooms (not prefix
   conversations). Keep the highest ts per conversation: the same or a
   lower one can come again (a marker set twice, or the one kept under
   the sender's key prefix of a DM).
4. Live frames: event (as above; viewers do not get owner-only types, see
   /sync), and for owners {"type": "operation", "event":
   "operation.started|operation.progress|operation.finished", "operation":
   <Operation>} (<OperationProgress> in operation.progress: with info); the client that started an operation also gets
   {"type": "operation.result", "operation": <OperationWithResult>} (never for
   sensitive kinds: read those with GET /operations/{id});
   {"type": "device_status", "status": {"connected": <bool>}};
   revision 10 (feature ws.observer_status), owners only: {"type":
   "observer_status", "status": <ObserverLive> plus "brokers": [{"id",
   "connected", "last_error"}]} when the MQTT observer's state changes
   (not for the packet counters alone; at most every 2 s). Live only, no
   replay: read GET /observer when its screen opens and after a reconnect;
   brokers not in the frame are not running (disabled or the observer off);
   {"type": "notify", "notify": <NotifyFrame>} for an incoming message that
   calls for attention (R17: decided on the server from the channel's mute
   and notification profile; every DM; room posts unless the room is muted
   or the post is part of the backlog a room re-sends after a login). Live only: not in /sync, no cursor,
   nothing replayed after a reconnect (GET /notifications?since=). Viewers get only
   what they may read; a paired device with notifications off gets none.
   {"type": "ping"} is answered {"type": "pong"}; unexpected frames get
   {"type": "error", "code", "message"}. The server pings at protocol level
   every 25 s and closes 1008 without a pong. Client frames are at most 4096
   bytes (1009); one that keeps sending without reading is closed 1008.

Close codes: 1001 server shutting down; 1008 origin, no auth or resume frame
in time, or missing pong; 1009
frame too big; 1011 internal error; 1013 busy; 4001 the credential was refused
or revoked (do not retry with it); 4008 lagging (the
client did not keep up or stopped reading for 10 s: catch up with /sync from
the last cursor and resume); 4009 the
event log changed (radio swapped or restored: resync); 4010 replaced by a newer
notify-mode socket of the same paired device (do not reconnect this one).'''

PATHS[f'{V1}/ws'] = {'get': {
    'operationId': 'openEventStream', 'summary': 'Live events over a WebSocket',
    'tags': ['sync'], 'x-mc-role': 'public', 'security': [], 'x-websocket': True,
    'description': WS_PROTOCOL,
    'responses': {'101': {'description': 'Switching Protocols: the WebSocket is open; '
                                         'authenticate in the first frame'},
                  'default': ERROR_RESPONSE},
}}


from app.api.v1 import openapi_messages  # noqa: E402,F401  (adds its schemas and operations)
from app.api.v1 import openapi_channels  # noqa: E402,F401
from app.api.v1 import openapi_contacts  # noqa: E402,F401
from app.api.v1 import openapi_cleanup  # noqa: E402,F401
from app.api.v1 import openapi_device  # noqa: E402,F401
from app.api.v1 import openapi_search  # noqa: E402,F401
from app.api.v1 import openapi_repeaters  # noqa: E402,F401
from app.api.v1 import openapi_observer  # noqa: E402,F401


def build() -> dict:
    """The document (a fresh copy: callers may not change the module's tables)."""
    return copy.deepcopy({
        'openapi': '3.0.3',
        'info': {
            'title': 'mc-webui API',
            'version': API_VERSION,
            'description': (
                'The versioned API of mc-webui for native clients (docs/v3/adr-003). '
                'Errors are {"error": {"code", "message"}}; clients branch on the code '
                'and the status.\n\n'
                'v1 only grows. Clients ignore unknown fields, features, event types, frame '
                'types and enum values of responses (an enum lists what is known today; '
                'generate with an unknown-value default), and test features of '
                'GET /server, not versions. A 404 that is not JSON from GET /server is a '
                '2.x server (GET /api/version names it).\n\n'
                'In PATCH bodies an absent field is unchanged; where null clears a field, '
                'an empty string does too.\n\n'
                'Any write but /auth may carry X-MC-Radio: <public key>: when the server drives '
                'another radio (or none yet) the answer is 409 radio_changed and nothing '
                'is done. Send it with what the user wrote for a conversation of that '
                'radio.'),
        },
        'tags': [{'name': t} for t in sorted({o['tags'][0] for ops in PATHS.values()
                                              for o in ops.values()})],
        'paths': {path: PATHS[path] for path in sorted(PATHS)},
        'security': [{'deviceToken': []}, {'browserSession': []}],
        'components': {
            'securitySchemes': {
                'deviceToken': {'type': 'apiKey', 'in': 'header', 'name': TOKEN_HEADER,
                                'description': 'A device token from /auth/pair or /auth/token'},
                'browserSession': {
                    'type': 'apiKey', 'in': 'cookie', 'name': 'mc_session_<instance>',
                    'description': 'The owner\'s browser session (the cookie name ends with '
                                   'the first 8 characters of the instance id); unsafe '
                                   'methods also need the X-CSRF-Token header'},
            },
            'responses': {
                'Error': {'description': 'An error',
                          'content': {'application/json': {'schema': ref('Error')}}},
            },
            'schemas': {name: SCHEMAS[name] for name in sorted(SCHEMAS)},
        },
    })
