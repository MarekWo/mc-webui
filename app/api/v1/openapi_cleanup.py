"""Contact cleanup (T30, revision 14) in the /api/v1 document. Imported at the
end of openapi.py."""

from app.api.v1.openapi import B, I, NI, NN, S, SCHEMAS, V1, array, nullable, obj, op, ref

_SCOPE = {'type': 'string', 'enum': ['device', 'cache', 'all'], 'description': 'Which contacts, '
          'and what a delete does. device: those on the radio, taken off it, still known here; '
          'cache: those known here only, forgotten; all: both kinds, off the radio and forgotten'}
_KEPT = {
    'protected': 'Protected contacts',
    'favourite': 'Favourites (contact.flags bit 0), also when only known here',
    'direct_messages': 'There are direct messages (or room posts) with it',
    'own_paths': 'It has saved paths of its own (GET /contacts/{public_key}/paths)',
    'my_repeater': 'Listed in GET /repeaters',
    'saved_path': 'A repeater or room server that may be a hop of a saved contact path',
    'room': 'A room with settings, a saved password or a login',
    'blocked': 'Blocked: forgetting it would unblock it',
}

SCHEMAS.update({
    'CleanupFilters': obj({
        'name_contains': {**nullable(S), 'maxLength': 64, 'description': 'Case ignored'},
        'name_excludes': {**nullable(S), 'maxLength': 64, 'description': 'The name does not '
                          'contain it, case ignored'},
        'types': {'type': 'array', 'nullable': True, 'items': {'type': 'integer',
                  'enum': [1, 2, 3, 4]}, 'description': '1 chat, 2 repeater, 3 room, 4 sensor. '
                  'All four leave out contacts of an unknown type only, and do not count as '
                  'a filter'},
        'not_heard_days': {**NI, 'minimum': 1, 'maximum': 36500, 'description': 'last_seen '
                           '(server clock) is longer ago. Never matches a contact without a '
                           'usable date'},
        'farther_than_km': {**NN, 'maximum': 20040, 'description': 'From the own position of '
                            'the radio, above 0. Never matches a contact without a position'},
        'no_position': {**nullable(B), 'description': 'Not together with farther_than_km'},
        'heard_one_day': {**nullable(B), 'description': 'First and last heard on the same day '
                          '(time zone of the server), and that day is over'},
        'same_name': {**nullable(B), 'description': 'Another contact of exactly this name was '
                      'heard later'},
    }, required=[], description='Contacts must match all that are given. Absent, null, false and '
       'an empty string are off; at least one must be on. Unknown members are a 400'),
    'CleanupPreviewRequest': obj({'scope': _SCOPE, 'filters': ref('CleanupFilters')}),
    'CleanupContact': obj({
        'public_key': S, 'name': S, 'type': I,
        'on_device': {**B, 'description': 'On the radio'},
        'ignored': {**B, 'description': 'Forgetting it ends that too'},
        'first_seen': {**NI, 'description': 'Unix seconds, server clock'},
        'last_seen': {**NI, 'description': 'Unix seconds, server clock'},
        'distance_km': {**NN, 'description': 'From the radio; null when either position is '
                        'not known. Also without the distance filter'},
        'reasons': {**array(S), 'description': 'The filters it matched: all that are on'},
        'newer': {**nullable(obj({'public_key': S, 'last_seen': I})), 'description': 'With '
                  'same_name: the contact of that name heard last'},
    }),
    'CleanupKeptBack': obj({
        'total': {**I, 'description': 'Contacts that matched and are never deleted'},
        'reasons': obj({k: {**I, 'description': v} for k, v in _KEPT.items()},
                       description='How many per reason; a contact may count under several. '
                       'More reasons may come'),
    }),
    'CleanupPreview': obj({
        'scope': S,
        'contacts': {**array(ref('CleanupContact')), 'description': 'All of them, the longest '
                     'silent first'},
        'total': I,
        'kept_back': ref('CleanupKeptBack'),
    }),
    'CleanupRequest': obj({
        'scope': _SCOPE,
        'public_keys': {'type': 'array', 'minItems': 1, 'maxItems': 10000, 'items': S,
                        'description': 'Exactly these are deleted; the filters are not run again'},
    }),
})

_HOUR = {'type': 'integer', 'minimum': 0, 'maximum': 23, 'description': 'When it runs, in '
         'the time zone of the server'}
SCHEMAS.update({
    'CleanupSettings': obj({
        'enabled': B, 'hour': _HOUR, 'scope': _SCOPE,
        'filters': {**ref('CleanupFilters')},
        'paused': {**B, 'description': 'It was on, and the upgrade to 3.0 switched it off: its '
                   'old settings cannot be carried over safely. Sending enabled clears it'},
        'timezone': {**S, 'description': 'Of the server, e.g. Europe/Warsaw'},
    }),
    'CleanupSettingsEnvelope': obj({'settings': ref('CleanupSettings')}),
    'CleanupSettingsUpdate': obj({
        'enabled': B, 'hour': _HOUR, 'scope': _SCOPE, 'filters': ref('CleanupFilters'),
    }, required=[], description='Any of the fields; absent: unchanged. filters replaces the '
       'whole set'),
})

op('GET', f'{V1}/contacts/cleanup/settings', 'getContactCleanupSettings',
   'The nightly contact cleanup', tag='contacts', role='owner',
   ok=(200, 'CleanupSettingsEnvelope'),
   description='Revision 14 (feature contacts.cleanup.nightly). Off by default. It deletes '
               'every night, without a preview, by its own copy of the filters; the same '
               'contacts are kept back. Read again after setting.changed with the id '
               'contact_cleanup.')
op('PATCH', f'{V1}/contacts/cleanup/settings', 'updateContactCleanupSettings',
   'Change the nightly contact cleanup', tag='contacts', role='owner',
   ok=(200, 'CleanupSettingsEnvelope'), errors=(400, 409), body='CleanupSettingsUpdate',
   description='Revision 14. 400 with field and reason, as in the preview; '
               'filters.not_heard_days required: it cannot be on without that filter. Everything '
               'is checked first, a 400 changes nothing.')
op('POST', f'{V1}/contacts/cleanup/preview', 'previewContactCleanup',
   'Which contacts a cleanup would delete', tag='contacts', role='owner',
   ok=(200, 'CleanupPreview'), errors=(400, 409), body='CleanupPreviewRequest',
   description='Revision 14 (feature contacts.cleanup). Changes nothing and does not ask the '
               'radio. 400 invalid_request carries field and reason: filters no_filter (nothing '
               'is on), filters.no_position exclusive, filters.<name> unknown, else invalid. '
               '409 own_position_unknown: farther_than_km, and the radio has no position.')
op('POST', f'{V1}/contacts/cleanup', 'startContactCleanup', 'Delete contacts in bulk',
   tag='contacts', role='owner', ok=(202, 'OperationEnvelope'), errors=(400, 409, 429, 503),
   body='CleanupRequest',
   description='Revision 14 (feature contacts.cleanup). Starts the operation contacts.cleanup, '
               'one at a time (429). 503 without the radio for the scopes device and all. A '
               'backup of the database comes first; when that fails nothing is deleted. '
               'Contacts kept back by the preview are kept back here too. Result: {"deleted", '
               '"failed", "outcomes": {<outcome>: <count>}, "failures": [{"public_key", "name", '
               '"outcome"}] (the first 200), "backup": <file name, null when there was nothing '
               'to delete>}. Outcomes: deleted; the reasons of kept_back; not_found; on_device '
               '(scope cache); not_on_device (scope device); radio_timeout, radio_rejected, '
               'failed; not_connected and radio_changed, which the rest gets untried (so does '
               'radio_timeout after five in a row). Cancellable: what is deleted stays deleted, '
               'the counts are in progress. Each contact has its usual event (contact.changed '
               'or contact.deleted); thousands may come within a minute.')
