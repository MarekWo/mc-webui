"""Administered repeaters and room servers (G9) in the /api/v1 document: the
list, and what the operations repeater.* take and answer. Imported at the end
of openapi.py."""

from app.api.v1.openapi import (B, I, NI, NN, NS, PATHS, ROOM_ROLES, S, SCHEMAS, V1, array,
                                nullable, obj, op, ref)
from app.domain.repeater_cli import (MAX_COMMAND, MAX_PASSWORD, REGION_ACTIONS,
                                     REPEATER_SETTINGS_WRITABLE, SETTING_FIELDS)
from app.services.repeaters import REPEATER_ACTIONS

_KEY = {**S, 'description': '64 hex'}
_PASSWORD = {**NS, 'maxLength': MAX_PASSWORD, 'description': f'Write-only; at most {MAX_PASSWORD} '
             'bytes, as the firmware keeps them. Null or empty: none is saved'}
_OUTCOMES = ['applied', 'refused', 'unsupported', 'failed']
_OUTCOME = {'type': 'string', 'enum': _OUTCOMES,
            'description': 'By the reply; nothing is read back. unsupported: the node does not '
            'know the command; failed: a reply that means nothing known, or home or default is now '
            'another region than the one asked for'}
_MESSAGE = {**NS, 'description': 'What the node said, for people'}
_FIELD_ERROR = {**NS, 'description': 'Of a failed field: refused, empty_reply, unexpected_reply, '
                'radio_timeout (the node did not answer: a write may have been done), '
                'radio_rejected, radio_busy, not_connected, radio_changed, not_on_device, '
                'login_required, admin_required, not_tried (an earlier field was not answered, or '
                'all that is left would fail), cancelled (not tried), failed'}

SCHEMAS.update({
    'RepeaterSession': obj({
        'logged_in': B,
        'is_admin': {**B, 'description': 'CLI, settings and regions need it'},
        'permissions': {**NI, 'description': 'ACL byte the node granted; null: old firmware'},
        'role': {**nullable({'type': 'string', 'enum': list(ROOM_ROLES)}),
                 'description': 'Revision 11: from the ACL byte (permissions & 3); null: old '
                 'firmware or no session'},
        'fw_ver_level': {**NI, 'description': 'Revision 11: FIRMWARE_VER_LEVEL the node sent at '
                         'the login (2: has owner_info); null: old firmware or no session'},
        'logged_in_at': {**NN, 'description': 'Unix seconds'},
        'stale': {**B, 'description': 'The radio reconnected since. The node usually still '
                  'knows us; log in again when it does not answer'},
        'last_answer_at': {**NN, 'description': 'Revision 11: unix seconds of the last answer to '
                           "a request of this session (the login counts); anonymous ones (clock, "
                           'owner, regions) do not count'},
        'unanswered': {**I, 'description': 'Revision 11: requests of this session unanswered since '
                       'that answer. A node that dropped us (a guest evicted from a full ACL, a '
                       'reboot) answers none: log in again'},
    }, description="The radio's session with the node. In memory: a restart or another radio "
                   'ends it'),
    'Repeater': obj({
        'public_key': S, 'name': S,
        'type': {**nullable({'type': 'integer', 'enum': [2, 3]}),
                 'description': '2 repeater, 3 room server; null: the contact is gone or of another type'},
        'conversation': {**NS, 'description': 'd:<public key>'},
        'has_password': {**B, 'description': 'A password is saved (never readable)'},
        'added_at': {**NI, 'description': 'Unix seconds'},
        'last_login_at': {**NI, 'description': 'Unix seconds'},
        'last_login_role': {**nullable({'type': 'string', 'enum': ['admin', 'guest']}),
                            'description': 'admin or guest only (read-only and read-write are '
                            'guest here, an enum v1 cannot widen); session.role has the role'},
        'session': ref('RepeaterSession'),
    }),
    'RepeaterSessionInfo': obj({
        'public_key': S, 'name': S,
        'type': {'type': 'integer', 'enum': [2, 3], 'description': '2 repeater, 3 room server'},
        'saved': {**B, 'description': 'In the list of GET /repeaters'},
        'session': ref('RepeaterSession'),
    }, description='Revision 7: the session with a repeater or room server, in the list or not'),
    'RepeaterSessionList': obj({'sessions': {**array(ref('RepeaterSessionInfo')),
                                             'description': 'Open sessions only, by key'}}),
    'RepeaterEnvelope': obj({'repeater': ref('Repeater')}),
    'RepeaterList': obj({'repeaters': {**array(ref('Repeater')), 'description': 'Oldest first'}}),
    'RepeaterCreate': obj({'public_key': _KEY, 'password': _PASSWORD}, required=['public_key']),
    'RepeaterUpdate': obj({'password': _PASSWORD}),
    'RepeaterDeleted': obj({'deleted': {**S, 'description': 'The public key'}}),

    # -- params and results of the operations: no path refers to them, the kinds are
    # described in POST /operations
    'RepeaterTarget': obj({'public_key': _KEY}, description='Params of every repeater.* kind '
                          'but mma, acl and owner, which take contact'),
    'RepeaterLoginParams': obj({
        'public_key': _KEY,
        'password': {**NS, 'maxLength': MAX_PASSWORD, 'description': 'Absent or null: the saved '
                     'one (for a room not in the list: the one of /rooms); none saved: 409 '
                     'password_required. Empty: blank, which works when the node knows us'},
        'save': {**B, 'description': 'Keep it (sealed) once the login worked; adds the node to '
                 'the list. Not kept when a room granted only the guest role'},
    }, required=['public_key']),
    'RepeaterLoginResult': obj({
        'role': {'type': 'string', 'enum': list(ROOM_ROLES),
                 'description': 'Revision 11: of a repeater too from the ACL byte (admin, '
                 'read_write, read_only, guest); before it, and with old firmware, admin or '
                 'guest'},
        'is_admin': B, 'permissions': NI,
        'node_time': {**NN, 'description': "The node's clock at the login, unix seconds"},
        'fw_ver_level': {**NI, 'description': 'Revision 11: FIRMWARE_VER_LEVEL of the node; null: '
                         'old firmware'},
        'logged_in_at': {**NN, 'description': 'Unix seconds (server clock)'}, 'password_saved': B,
        'warning': {**NS, 'description': 'not_saved: save was asked for and not done: only the guest '
                    'role of a room, or a login with another password went unanswered in the '
                    'last two minutes, so this answer may be its. Log in again later to save'},
    }),
    'RepeaterLogoutResult': obj({'logged_out': B}),
    'RepeaterStatusResult': obj({
        'battery_mv': NN, 'tx_queue_len': NN, 'noise_floor': {**NN, 'description': 'dBm'},
        'last_rssi': {**NN, 'description': 'dBm'}, 'last_snr': {**NN, 'description': 'dB'},
        'packets_recv': NN, 'packets_sent': NN, 'tx_air_secs': NN,
        'rx_air_secs': {**NN, 'description': 'Null for a room server'}, 'uptime_secs': NN,
        'sent_flood': NN, 'sent_direct': NN, 'recv_flood': NN, 'recv_direct': NN,
        'flood_dups': NN, 'direct_dups': NN, 'error_flags': NN,
        'recv_errors': {**NN, 'description': 'Firmware 1.12 and newer'},
        'posts': {**NN, 'description': 'Room servers only'},
        'post_pushes': {**NN, 'description': 'Room servers only'},
    }),
    'RepeaterTelemetryResult': obj({'lpp': array({
        'type': 'object', 'additionalProperties': {'nullable': True}})}),
    'RepeaterNeighbour': obj({
        'prefix': {**S, 'description': 'First bytes of its public key, hex'},
        'name': {**NS, 'description': 'Of the contact with that prefix, if any is known'},
        'lat': NN, 'lon': NN, 'snr': NN, 'secs_ago': NN,
    }),
    'RepeaterNeighboursResult': obj({
        'total': {**I, 'description': 'What the repeater has'},
        'fetched': {**I, 'description': 'What was read: fewer when answers were lost'},
        'neighbours': array(ref('RepeaterNeighbour')),
    }),
    'RepeaterNeighbourRemoveParams': obj({
        'public_key': _KEY,
        'prefix': {**NS, 'maxLength': 64, 'description': 'Hex, an even number of digits: every '
                   'neighbour it matches'},
        'all': {**B, 'description': 'True and no prefix: all of them'},
    }, required=['public_key']),
    'RepeaterNeighbourRemoveResult': obj({'all': B, 'outcome': _OUTCOME, 'message': _MESSAGE}),
    'RepeaterClockResult': obj({
        'repeater_time': {**I, 'description': 'Unix seconds'},
        'server_time': {**I, 'description': 'Unix seconds, when the answer came'},
        'offset': {**I, 'description': 'Seconds the repeater is ahead, the way back included'},
    }, description='Revision 11, feature repeater.clock.anonymous: no login needed (anonymous '
                   'request 0x03; the node answers it on a direct route only and rate-limits '
                   'it). Before it: 409 login_required without a session'),
    'RepeaterRegionsAnonymousResult': obj({
        'regions': {**array(S), 'description': 'Names of the regions the node forwards flood '
                    'for, in its order, without #; * when the wildcard allows flood. Flat: no '
                    'hierarchy, no deny flags, no home or default marker; names that do not fit '
                    'in one reply are left out by the node without saying so'},
        'repeater_time': {**I, 'description': 'The node\'s clock, unix seconds'},
    }, description='Revision 12, feature repeater.regions.anonymous: the anonymous request 0x01, '
                   'no login needed (any role, or none). The node answers it on a direct route '
                   'only, and answers 4 anonymous requests (this one, the clock, any '
                   'other) per 3 minutes for all senders together: RadioTimeout past that. Admins read the full tree with '
                   'regions.read'),
    'RepeaterOwnerInfoResult': obj({
        'name': {**S, 'description': 'The name the node keeps'},
        'owner': {**S, 'description': 'Owner info as set on the node (owner.info), may hold '
                  'newlines; empty when none is set'},
        'firmware_version': {**S, 'description': 'As the firmware writes it, e.g. "v1.19.0 (Build: '
                             '...)"'},
    }, description='Revision 11, feature repeater.owner_info: request 0x07, any logged-in role '
                   '(guest too). Firmware before FIRMWARE_VER_LEVEL 2 does not answer it: '
                   'RadioRejected without sending when the session says so (fw_ver_level), '
                   'else RadioTimeout'),
    'RepeaterSettingsReadParams': obj({
        'public_key': _KEY,
        'fields': array({'type': 'string', 'enum': list(SETTING_FIELDS)}),
    }, description='One round trip over the mesh per field. guest.password is in the result'),
    'RepeaterSettingsReadResult': obj({'fields': {
        'type': 'object', 'additionalProperties': ref('RepeaterSettingRead')}}),
    'RepeaterSettingRead': obj({
        # The wire value 'value' stays (v1 is additive only). It clashes with
        # the value getter of generated enum classes (dart-dio): the
        # x-enum-varnames below name the constants (revision 3)
        'status': {'type': 'string', 'enum': ['value', 'unsupported', 'failed'],
                   'x-enum-varnames': ['hasValue', 'unsupported', 'failed'],
                   'description': 'value: read, see value; unsupported: this firmware or board '
                   'does not have it; failed: see error. Code generators: the wire string '
                   'value stays; x-enum-varnames names its constant hasValue'},
        'value': {**NS, 'description': 'As the CLI writes it'},
        'error': _FIELD_ERROR,
    }),
    'RepeaterSettingsWriteParams': obj({
        'public_key': _KEY,
        'values': {'type': 'object', 'additionalProperties': {'nullable': True},
                   'description': 'Any of ' + ', '.join(sorted(REPEATER_SETTINGS_WRITABLE))
                   + '; strings (or numbers) as the CLI takes them, in one line. password is '
                   'the admin password. Revision 16: invalid_request for a number the '
                   'node would wrap into one byte (flood.max 300) and for an owner.info '
                   'over 119 bytes'},
    }),
    'RepeaterSettingsWriteResult': obj({
        'fields': {'type': 'object', 'additionalProperties': ref('RepeaterSettingWritten')},
        'saved_password': {**nullable({'type': 'string', 'enum': ['updated', 'not_stored']}),
                           'description': 'A saved password follows a changed admin password'},
        'room_password': {**nullable({'type': 'string', 'enum': ['updated', 'not_stored']}),
                          'description': "A room's own saved password, when it is the one in use"},
        'warning': {**nullable({'type': 'string', 'enum': ['auto_login_off', 'auto_login_left_on']}),
                    'description': 'room_password not_stored: auto-login was (or could not be) '
                    'switched off'},
    }),
    'RepeaterSettingWritten': obj({
        'status': {'type': 'string', 'enum': ['applied', 'reboot_required', 'unsupported',
                                              'failed'],
                   'description': 'By the reply of the node; nothing is read back. An '
                   'unsupported one may be stored all the same'},
        'error': _FIELD_ERROR, 'message': _MESSAGE,
    }),
    'RepeaterRegion': obj({
        'name': {**S, 'description': '* is the root'}, 'depth': I, 'parent': NS,
        'flood_allowed': B, 'is_home': B, 'is_root': B,
    }),
    'RepeaterRegionsResult': obj({
        'entries': array(ref('RepeaterRegion')),
        'truncated': {**B, 'description': 'The tree is longer than the reply: the end is missing '
                      'or may be, the last name may be cut'},
        'default_known': {**B, 'description': 'False: the second reply was lost'},
        'default_scope': {**NS, 'description': 'Null: none'},
    }),
    'RepeaterRegionEditParams': obj({
        'public_key': _KEY,
        'action': {'type': 'string', 'enum': list(REGION_ACTIONS)},
        'name': {**NS, 'maxLength': 30, 'description': 'For all but clear_default and save. Use '
                 'names of regions.read: the firmware takes a part of a name for the region it '
                 'begins'},
        'parent': {**NS, 'maxLength': 30, 'description': 'For add and move; absent, empty or *: '
                   'the root'},
    }, required=['public_key', 'action']),
    'RepeaterRegionEditResult': obj({
        'action': S, 'name': NS, 'parent': NS, 'outcome': _OUTCOME, 'message': _MESSAGE,
        'unsaved': {**B, 'description': 'In memory only: save keeps it over a reboot (the '
                    'default scope is saved at once)'},
        'flood_restored': {**nullable(B), 'description': 'move of a region that denies flood: '
                           'the firmware allows it again; whether that was undone. When the answer to the '
                           'move itself was lost, the operation fails: radio_timeout (it may be '
                           'done, flood is denied again) or flood_unsure (and flood may be '
                           'allowed now: read the regions)'},
    }),
    'RepeaterActionParams': obj({
        'public_key': _KEY,
        'action': {'type': 'string', 'enum': list(REPEATER_ACTIONS)},
        'confirm_name': {**NS, 'description': 'poweroff: the name of the node. It cannot be '
                         'switched on again over the mesh'},
    }, required=['public_key', 'action']),
    'RepeaterActionResult': obj({
        'action': S,
        'outcome': {'type': 'string', 'enum': _OUTCOMES + ['sent'],
                    'description': 'sent: reboot and poweroff are not answered'},
        'message': _MESSAGE,
    }),
    'RepeaterCliParams': obj({
        'confirm_name': {**NS, 'description': 'The name of the node, for commands it may not come '
                         'back from: poweroff, shutdown, erase, start ota, clkreboot, tempradio, '
                         'set radio, set freq, set prv.key (400 without). region load is never '
                         'sent: the node would swallow every later command'},
        'public_key': _KEY,
        'command': {**S, 'maxLength': MAX_COMMAND, 'description': f'At most {MAX_COMMAND} bytes '
                    'in one line, one less with a radio before companion firmware 1.16'},
    }, required=['public_key', 'command']),
    'RepeaterCliResult': obj({
        'reply': {**S, 'description': 'At most 160 bytes; a changed admin password is masked'},
        'elapsed_ms': I,
    }),
})

_PK = {'public_key': {'type': 'string', 'description': '64 hex'}}

op('GET', f'{V1}/repeaters', 'listRepeaters', 'Repeaters and rooms the owner administers',
   tag='repeaters', role='owner', ok=(200, 'RepeaterList'),
   description='The stored list and the sessions in memory; nothing is sent. Changes: '
               'repeater.changed (also at a login and a logout) and repeater.removed. A session '
               'that ends with the connection or a restart has no event.')
op('GET', f'{V1}/repeaters/sessions', 'listRepeaterSessions',
   'Every open session (revision 7)', tag='repeaters', role='owner',
   ok=(200, 'RepeaterSessionList'),
   description='Feature repeaters.sessions. The repeaters and room servers this radio is logged '
               'in to, saved in the list or not (a login without save is not in GET /repeaters). '
               'In memory, nothing is sent.')
op('GET', f'{V1}/repeaters/{{public_key}}/session', 'getRepeaterSession',
   'The session with any repeater (revision 7)', tag='repeaters', role='owner',
   ok=(200, 'RepeaterSessionInfo'), errors=(404,), params=_PK,
   description='Feature repeaters.sessions. Any repeater or room server known as a contact, '
               'saved in the list or not; logged_in false when there is no session. 404: no such '
               'contact, or one of another type.')
op('GET', f'{V1}/repeaters/{{public_key}}', 'getRepeater', 'One of them', tag='repeaters',
   role='owner', ok=(200, 'RepeaterEnvelope'), errors=(404,), params=_PK)
op('POST', f'{V1}/repeaters', 'addRepeater', 'Add a repeater or room server contact',
   tag='repeaters', role='owner', ok=(201, 'RepeaterEnvelope'), errors=(400, 404, 409),
   body='RepeaterCreate', description='400: the contact is of another type; 404: no such '
   'contact; 409 repeater_exists.')
op('PATCH', f'{V1}/repeaters/{{public_key}}', 'updateRepeater', 'Save or forget the password',
   tag='repeaters', role='owner', ok=(200, 'RepeaterEnvelope'), errors=(400, 404), params=_PK,
   body='RepeaterUpdate')
op('DELETE', f'{V1}/repeaters/{{public_key}}', 'deleteRepeater',
   'Take it off the list, with its password', tag='repeaters', role='owner',
   ok=(200, 'RepeaterDeleted'), errors=(404,), params=_PK,
   description='The contact and the session stay.')

PATHS[f'{V1}/operations']['post']['description'] += '''

repeater.* (GET /repeaters; also for room servers, by their key): params and results are the
component schemas Repeater<Kind>Params (RepeaterTarget where there is none) and
Repeater<Kind>Result: login, logout, status, telemetry, neighbours, neighbour_remove, clock,
owner_info (revision 11, feature repeater.owner_info), settings.read, settings.write, regions.read, regions.edit,
regions.anonymous (revision 12, feature repeater.regions.anonymous; no login, direct route only,
4 anonymous requests per 3 minutes for all senders together), action, cli.
409 before anything starts: login_required (never for clock since revision 11, nor for
regions.anonymous), admin_required, password_required,
password_unreadable, not_on_device (the node is not a contact on the radio). 400 for what a room
server does not have (neighbours, neighbour_remove, clock, owner_info,
regions.anonymous). 429 too_many_operations also while one
of the same kind runs for the same node. All of them wait for the radio's one request slot: after
30 s the operation fails with RadioBusy. RadioTimeout: the node did not answer, which is also what
a wrong password looks like; a command may have been carried out. Failures of sensitive kinds
have only an error_type (RadioTimeout, RadioRejected, RadioBusy, LoginRequired, AdminRequired,
RadioChanged, NotOnDevice, RepeaterRefused, NotConnected, Revoked: whoever started it was
revoked, signed out or is no owner any more; asked before every command). settings.*: operation.progress info is
{field, status, done, total}; a cancel stops before the next field and the operation succeeds
with the untried ones failed (cancelled); a field that is not answered ends it too (not_tried). A repeater.login to a room counts for its chat too;
repeater.logout ends that session but leaves its auto-login on (POST /rooms/{public_key}/logout
switches it off).'''
