"""Contact writes, pending contacts, paths and the block list (G4, J5, J8, J9) in
the /api/v1 document. Imported at the end of openapi.py."""

from app.api.v1.openapi import (B, I, NI, NN, NS, S, SCHEMAS, V1, array, nullable, obj, op, ref)

_KEYS = {'type': 'array', 'minItems': 1, 'maxItems': 100, 'items': S}
HASH_SIZE = {'type': 'integer', 'enum': [1, 2, 3], 'description': 'Bytes per hop. Default 1'}
NULL_HASH_SIZE = {**nullable(HASH_SIZE), 'description': 'Bytes per hop; null: 1'}
PATH_TEXT = ('Hex, a multiple of hash_size bytes; at most 63, 32 or 21 hops of 1, 2 or 3 bytes')

SCHEMAS.update({
    'ContactCreate': obj({
        'uri': {**NS, 'maxLength': 1000, 'description': 'meshcore://contact/add?... or a signed '
                'advert as meshcore://<hex> (its signature is checked). Instead of the fields'},
        'public_key': {**NS, 'description': '64 hex'},
        'name': {**NS, 'maxLength': 31, 'description': 'At most 31 bytes of UTF-8'},
        'type': {'type': 'integer', 'enum': [1, 2, 3, 4], 'description': '1 chat (default), '
                 '2 repeater, 3 room, 4 sensor'},
        'flags': {**NI, 'description': '0 to 255, target device only. Bits: the operation '
                  'contact.flags'},
        'path': {**NS, 'description': f'Target device only. {PATH_TEXT}; empty: direct; '
                 'absent or null: flood'},
        'hash_size': NULL_HASH_SIZE,
        'target': {'type': 'string', 'enum': ['device', 'cache'], 'description': 'Default '
                   'device: the radio. cache: known to this server only, no radio needed'},
    }, required=[], description='uri, or public_key and name'),
    'ContactUpdate': obj({
        'protected': {**B, 'description': 'Not removed, ignored or blocked'},
        'ignored': {**B, 'description': 'Never pending; clears blocked'},
        'blocked': {**B, 'description': 'Its messages are hidden; clears ignored'},
        'no_auto_flood': {**B, 'description': 'DM retries keep the path'},
    }, required=[]),
    'ContactDeleted': obj({
        'deleted': {**S, 'description': 'The public key'},
        'scope': S,
        'contact': {**nullable(ref('Contact')), 'description': 'What is left of it here'},
    }),
    'ContactUri': obj({
        'uri': {**S, 'description': 'meshcore://contact/add?name=...&public_key=...&type=..., '
                'for a QR code'},
        'card': {**NS, 'description': '<public key:type:name>, the share card in the text of a '
                 'message; null for a contact without a name'},
    }),
    'PendingContact': obj({
        'public_key': S, 'name': S, 'type': I, 'lat': NN, 'lon': NN,
        'last_advert': {**NI, 'description': 'Unix seconds on the clock of the node (may be '
                        'far off, even years ahead)'},
    }),
    'PendingList': obj({'contacts': {**array(ref('PendingContact')), 'description': 'At most 500, '
                                     'the newest adverts first'}}),
    'ContactKeys': obj({'public_keys': _KEYS}),
    'ContactOutcome': obj({
        'public_key': S,
        'outcome': {'type': 'string', 'description': 'rejected or not_pending'},
    }),
    'ContactOutcomes': obj({'outcomes': array(ref('ContactOutcome'))}),
    'SavedPath': obj({
        'id': I,
        'path': {**S, 'description': 'Hex'},
        'hash_size': I, 'label': S,
        'primary': {**B, 'description': 'The path the contact goes back to after retries'},
        'order': {**I, 'description': 'The order DM retries try them in'},
    }, description='A path DM retries may use'),
    'SavedPathEnvelope': obj({'path': ref('SavedPath')}),
    'SavedPathList': obj({'paths': {**array(ref('SavedPath')), 'description': 'In order, at most '
                                    '50 added here'}}),
    'SavedPathCreate': obj({
        'path': {**S, 'description': PATH_TEXT}, 'hash_size': NULL_HASH_SIZE,
        'label': {**NS, 'maxLength': 50},
        'primary': {**B, 'description': 'Takes it from the path that has it'},
    }, required=['path']),
    'SavedPathUpdate': obj({
        'path': {**NS, 'description': 'Null: unchanged'},
        'hash_size': {**nullable(HASH_SIZE), 'description': 'Null: unchanged'},
        'label': {**NS, 'maxLength': 50, 'description': 'Null or empty: none'},
        'primary': B,
    }, required=[]),
    'SavedPathOrder': obj({'ids': {**array(I), 'description': 'Every saved path of the contact, '
                                   'once'}}),
    'DeletedCount': obj({'deleted': {**I, 'description': 'How many'}}),
    'DevicePath': obj({
        'path': {**S, 'description': f'{PATH_TEXT}; empty: direct, no repeater in between'},
        'hash_size': NULL_HASH_SIZE,
    }, required=['path']),
    'BlockName': obj({'name': {'type': 'string', 'maxLength': 64, 'description': 'Surrounding '
                               'blanks do not count'}}),
    'UnblockName': obj({'name': {'type': 'string', 'maxLength': 1000, 'description': 'As listed'}}),
    'BlockedName': obj({'name': S, 'since': {**NI, 'description': 'Unix seconds'}}),
    'BlockedContact': obj({'public_key': S, 'name': S}),
    'Blocklist': obj({
        'names': {**array(ref('BlockedName')), 'description': 'Sender names, blocked as such'},
        'contacts': {**array(ref('BlockedContact')), 'description': 'Blocked contacts (PATCH '
                     '/contacts/{public_key}); channel messages under their names are '
                     'hidden too'},
    }),
})

PK = {'public_key': {'type': 'string', 'description': '64 hex'}}
PATH_ID = {**PK, 'path_id': {'type': 'integer'}}
ONE = f'{V1}/contacts/{{public_key}}'
RADIO = (502, 503, 504)
READ_BACK = ('The reply of the radio is checked against the contact read back from it. '
             '409 radio_changed, also without the header: the radio changed meanwhile. ')
VISIBILITY = ('Messages of blocked senders are in no list: after blocklist.changed, and after '
              'contact.changed of a contact whose blocked changed, read the conversations again.')

op('POST', f'{V1}/contacts', 'addContact', 'Add a contact to the radio or to the cache',
   tag='contacts', role='owner', ok=(201, 'ContactEnvelope'), errors=(400, 409, *RADIO),
   body='ContactCreate',
   description=READ_BACK + '409 contact_exists: it is on the radio (or, for the cache, known) '
               'already; 409 contacts_full: the radio has no room; 409 own_key: it is the '
               'radio itself. A contact that is ignored or blocked stays so. After an error nothing is stored; after a 504 it may be on '
               'the radio: repeating the request adds no second one.')
op('PATCH', ONE, 'updateContact', 'Protect, ignore or block a contact, keep its path',
   tag='contacts', role='owner', ok=(200, 'ContactEnvelope'), errors=(400, 404, 409, *RADIO),
   params=PK, body='ContactUpdate',
   description='ignored and blocked exclude each other, and 409 protected refuses both for a '
               'protected contact (unless protected: false comes along). The switches are '
               'stored first, all or none; a contact on the radio that is now ignored or '
               'blocked is then removed from it, and stays known here. When the radio fails '
               'that, the error has stored: true, the switches are in effect, and the same '
               'request again finishes it. ' + VISIBILITY)
op('DELETE', ONE, 'deleteContact', 'Remove a contact', tag='contacts', role='owner',
   ok=(200, 'ContactDeleted'), errors=(400, 404, 409, *RADIO), params=PK,
   query={'scope': ({'type': 'string', 'enum': ['device', 'cache', 'all']}, 'Required. device: '
                    'off the radio, still known here; cache: forget a contact that is not on '
                    'the radio (409 on_device otherwise); all: both, which needs the radio')},
   description=READ_BACK + 'Nothing to do on the radio is no error. 409 protected. The radio '
               'first: after an error nothing is forgotten here. A forgotten contact is not '
               'ignored or blocked any more; its messages stay and come back with it.')
op('POST', f'{ONE}/push', 'pushContact', 'Put a known contact on the radio', tag='contacts',
   role='owner', ok=(200, 'ContactEnvelope'), errors=(400, 404, 409, *RADIO), params=PK,
   description=READ_BACK + 'Without its earlier flags. On the radio already: 200. 409 '
               'contacts_full. 409 contact_hidden: it is ignored or blocked. 400: it has '
               'no name.')
op('POST', f'{ONE}/move-to-cache', 'moveContactToCache', 'Take a contact off the radio',
   tag='contacts', role='owner', ok=(200, 'ContactEnvelope'), errors=(404, 409, *RADIO),
   params=PK, description=READ_BACK + 'Not on the radio: 200. 409 protected.')
op('POST', f'{ONE}/share', 'shareContact', 'Send the last advert of a contact to direct '
   'neighbours', tag='contacts', role='owner', ok=(200, 'ContactEnvelope'),
   errors=(404, 409, *RADIO), params=PK,
   description='One zero-hop packet. 409 not_on_device. 502: the radio has kept no advert of '
               'it (or no room to send). 504: it may have gone out.')
op('GET', f'{ONE}/uri', 'getContactUri', 'A contact as a link', tag='contacts', role='viewer',
   ok=(200, 'ContactUri'), errors=(404,), params=PK,
   description='From what is stored here; the radio is not asked.')

_TYPES = obj({t: B for t in ('chat', 'repeater', 'room', 'sensor')}, required=[],
             description='Types the radio adds by itself while manual approval is on')
_HOP_LIMIT = {**NI, 'minimum': 0, 'maximum': 63,
              'description': 'Adverts from further away are not added; null: no limit, 0: '
                             'direct neighbours only'}
SCHEMAS.update({
    'ContactPolicy': obj({
        'manual_approval': {**B, 'description': 'New contacts wait for approval (GET '
                            '/contacts/pending). The value of the radio when it answered, else the '
                            'stored one. Same as PATCH /settings contacts.manual_approval'},
        'auto_ignore_new_adverts': {**B, 'description': 'With manual approval: adverts of '
                                    'unknown nodes are marked ignored, none waits. Stored here. '
                                    'Same as PATCH /settings contacts.auto_ignore_new_adverts'},
        'auto_add': {**nullable(ref('ContactAutoAdd')),
                     'description': 'The auto-add config of the firmware (the operation '
                     'device.autoadd); null: the radio is not connected or did not answer'},
    }),
    'ContactAutoAdd': obj({
        'supported': {**B, 'description': 'False: the firmware has no auto-add config '
                      '(before 1.18); the other fields are null then'},
        'types': nullable(_TYPES),
        'overwrite_oldest': {**nullable(B), 'description': 'When the radio is full, a new '
                             'contact replaces the oldest one'},
        'hop_limit': _HOP_LIMIT,
    }),
    'ContactPolicyEnvelope': obj({'policy': ref('ContactPolicy')}),
    'ContactPolicyUpdate': obj({
        'manual_approval': B,
        'auto_ignore_new_adverts': B,
        'auto_add': obj({'types': _TYPES, 'overwrite_oldest': B,
                         'hop_limit': {**_HOP_LIMIT, 'description': 'null: no limit'}},
                        required=[], description='Any of its fields; absent: unchanged'),
    }, required=[], description='Any of the fields; absent: unchanged'),
})

op('GET', f'{V1}/contacts/policy', 'getContactPolicy', 'How new contacts are handled',
   tag='contacts', role='owner', ok=(200, 'ContactPolicyEnvelope'),
   description='Revision 5 (feature contacts.policy): one resource for manual approval, '
               'auto-ignore of new adverts and the auto-add config of the firmware, which are also '
               'in PATCH /settings (contacts.*) and the operations device.autoadd(.set); those '
               'stay. Asks the radio when it is connected.')
op('PATCH', f'{V1}/contacts/policy', 'updateContactPolicy', 'Change how new contacts are handled',
   tag='contacts', role='owner', ok=(200, 'ContactPolicyEnvelope'),
   errors=(400, 409, *RADIO), body='ContactPolicyUpdate',
   description='Revision 5. Everything is checked first (400 changes nothing). Then in this '
               'order: auto_add on the radio (503 when it is not connected), manual_approval on '
               'the radio and stored, auto_ignore_new_adverts stored. A failure stops there and '
               'leaves what came before it changed: read GET again. Answers the policy after '
               'the change. manual_approval and auto_ignore_new_adverts give the setting.changed '
               'of PATCH /settings; the auto-add config of the radio has no event.')

op('GET', f'{V1}/contacts/pending', 'listPendingContacts', 'Contacts waiting for approval',
   tag='contacts', role='viewer', ok=(200, 'PendingList'),
   description='Heard while the radio does not add contacts by itself; without the ignored '
               'and blocked ones. The list lives in memory: a reconnect empties it. Read it '
               'again after contact.pending_changed (its id is the contact, or "*" for many: '
               'read the contact or the contacts again too) and after contact.changed.')
op('POST', f'{V1}/contacts/pending/approve', 'approvePendingContacts',
   'Add pending contacts to the radio', tag='contacts', role='owner',
   ok=(202, 'OperationEnvelope'), errors=(400, 409, 429, 503), body='ContactKeys',
   description='Starts the operation contacts.approve (cancellable between contacts; progress '
               'per contact). Its result: {"outcomes": [{"public_key", "outcome"}]}, outcome '
               'approved, on_device, not_pending, contacts_full, radio_rejected, '
               'radio_timeout, not_connected, radio_changed or failed. Once the radio is '
               'full, gone or another one, the rest gets that outcome untried.')
op('POST', f'{V1}/contacts/pending/reject', 'rejectPendingContacts',
   'Take contacts off the pending list', tag='contacts', role='owner',
   ok=(200, 'ContactOutcomes'), errors=(400, 409, 503), body='ContactKeys',
   description='Nothing is sent. The next advert of a contact brings it back: ignore it to '
               'keep it out.')

op('GET', f'{ONE}/paths', 'listContactPaths', 'Saved paths of a contact', tag='contacts',
   role='viewer', ok=(200, 'SavedPathList'), errors=(404,), params=PK,
   description='Read again after contact.paths_changed (its id is the contact).')
op('POST', f'{ONE}/paths', 'addContactPath', 'Save a path', tag='contacts', role='owner',
   ok=(201, 'SavedPathEnvelope'), errors=(400, 404, 409), params=PK, body='SavedPathCreate',
   description='409 duplicate_path: the contact has it (same path and hash_size); 409 '
               'too_many_paths: 50.')
op('DELETE', f'{ONE}/paths', 'clearContactPaths', 'Delete every saved path', tag='contacts',
   role='owner', ok=(200, 'DeletedCount'), errors=(404,), params=PK)
op('PUT', f'{ONE}/paths/order', 'orderContactPaths', 'Order the saved paths', tag='contacts',
   role='owner', ok=(200, 'SavedPathList'), errors=(400, 404), params=PK, body='SavedPathOrder')
op('PATCH', f'{ONE}/paths/{{path_id}}', 'updateContactPath', 'Change a saved path',
   tag='contacts', role='owner', ok=(200, 'SavedPathEnvelope'), errors=(400, 404, 409),
   params=PATH_ID, body='SavedPathUpdate',
   description='404 also for a path of another contact. 409 duplicate_path.')
op('DELETE', f'{ONE}/paths/{{path_id}}', 'deleteContactPath', 'Delete a saved path',
   tag='contacts', role='owner', ok=(200, 'DeletedCount'), errors=(404,), params=PATH_ID,
   description='404 also for a path of another contact.')
op('POST', f'{ONE}/paths/{{path_id}}/apply', 'applyContactPath',
   'Make a saved path the path of the contact on the radio', tag='contacts', role='owner',
   ok=(200, 'ContactEnvelope'), errors=(404, 409, *RADIO), params=PATH_ID,
   description=READ_BACK + '409 not_on_device.')
op('PUT', f'{ONE}/path', 'setContactPath', 'Set the path of a contact on the radio',
   tag='contacts', role='owner', ok=(200, 'ContactEnvelope'), errors=(400, 404, 409, *RADIO),
   params=PK, body='DevicePath', description=READ_BACK + '409 not_on_device.')
op('DELETE', f'{ONE}/path', 'resetContactPath', 'Back to flood', tag='contacts', role='owner',
   ok=(200, 'ContactEnvelope'), errors=(404, 409, *RADIO), params=PK,
   description=READ_BACK + '409 not_on_device. The saved paths stay.')

op('GET', f'{V1}/blocklist', 'getBlocklist', 'Blocked sender names and contacts',
   tag='contacts', role='viewer', ok=(200, 'Blocklist'), description=VISIBILITY)
op('POST', f'{V1}/blocklist/names', 'blockName', 'Block a sender name', tag='contacts',
   role='owner', ok=(200, 'Blocklist'), errors=(400,), body='BlockName',
   description='For senders whose key is not known; the name must match exactly. ' + VISIBILITY)
op('POST', f'{V1}/blocklist/names/remove', 'unblockName', 'Unblock a sender name',
   tag='contacts', role='owner', ok=(200, 'Blocklist'), errors=(400,), body='UnblockName',
   description='A name that is not blocked is no error. ' + VISIBILITY)
