"""Search (G3), notification profile writes (G7) and settings (G8) in the /api/v1
document. Imported at the end of openapi.py."""

from app.api.v1.openapi import B, I, NS, S, SCHEMAS, V1, array, nullable, obj, op, ref
from app.services.settings import CHANNEL_RESEND_MAX_DELAY, CHAT_MAX, DM_RETRY_MAX

_RETRY_TEXT = {
    'direct_max_retries': 'Retries on the direct path before switching to flood',
    'direct_flood_retries': 'Flood retries after the direct ones',
    'flood_max_retries': 'Flood retries when no path is known',
    'direct_interval': 'Seconds between direct retries',
    'flood_interval': 'Seconds between flood retries',
    'grace_period': 'Seconds to wait for a late ACK after the last retry',
}
_RESEND = ('Revision 13 (feature settings.channel_resend): an own channel message no repeater '
           'echoed within 15 s is put on air again once (the same packet), then checked '
           'another 15 s; Message.echo_state follows it')
_RESEND_ON = 'The automatic resend is on (default true). Off: failed after the first 15 s'
_RESEND_DELAY = 'Seconds between the first 15 s without an echo and the resend (default 10)'
_MANUAL = ('New contacts wait for approval (GET /contacts/pending). Kept by the radio as well, '
           'so changing it needs the radio. After a 504 (the radio may have '
           'taken it) the old value is shown until the radio is read again, then what it has')
_IGNORE = 'With manual approval: adverts of unknown nodes are marked ignored, none waits'

SCHEMAS.update({
    'SearchPage': obj({
        'results': {**array(ref('SearchResult')), 'description': 'Newest first'},
        'next': {**NS, 'description': 'before of the next page; null: that is all. A page may '
                 'be short, or empty, and still have a next (a search takes about a second '
                 'at most): only null is the end. Opaque; good for the same q and conversation'},
        'truncated': {**B, 'description': 'Part of the messages was not searched: finding one '
                      'match took too long, on this page or one before. Asking again is of little use, more or longer words '
                      'are. May come with an empty page and no next'},
    }),
    'SearchResult': obj({'message': ref('Message'), 'snippet': ref('SearchSnippet')}),
    'SearchSnippet': obj({
        'text': {**S, 'description': 'Plain text: the message, or at most 160 characters of it '
                 'around the first match'},
        'ranges': {**array(array(I)), 'description': 'What matched in it: [start, end), in '
                   'Unicode code points'},
    }),
    'NotificationProfileWrite': obj({
        'name': {'type': 'string', 'maxLength': 60, 'description': 'Not the one of another '
                 'profile, whatever the case'},
        'match': {**nullable({'type': 'string', 'enum': ['any', 'all']}),
                  'description': 'Absent or null: any'},
        'rules': {**array(obj({
            'type': {'type': 'string', 'enum': ['mention', 'text', 'sender'],
                     'description': 'The message contains the name of this radio, or value; '
                     'the name of the sender contains value'},
            'value': {**NS, 'maxLength': 100, 'description': 'Not for mention'},
        }, required=['type'])), 'minItems': 1, 'maxItems': 20},
    }, required=['name', 'rules']),
    'NotificationProfileEnvelope': obj({'profile': ref('NotificationProfile')}),
    'NotificationProfileDeleted': obj({
        'deleted': {**S, 'description': 'The profile id'},
        'channels': {**array(S), 'description': 'Ids of the channels that used it: on every '
                     'message now'},
    }),
    'SettingsEnvelope': obj({'settings': ref('Settings')}),
    'Settings': obj({
        'dm_retry': obj({k: {**I, 'description': v} for k, v in _RETRY_TEXT.items()}),
        'contacts': obj({'manual_approval': {**B, 'description': _MANUAL},
                         'auto_ignore_new_adverts': {**B, 'description': _IGNORE}}),
        'channel_resend': {**obj({'enabled': {**B, 'description': _RESEND_ON},
                                  'delay': {**I, 'description': _RESEND_DELAY}}),
                           'description': _RESEND},
    }, optional=['channel_resend'], description='As stored on this server. Read again after setting.changed with the name of '
                   'a group as its id. More groups may follow'),
    'SettingsUpdate': obj({
        'dm_retry': obj({k: {**I, 'minimum': 0, 'maximum': DM_RETRY_MAX[k], 'description': v}
                         for k, v in _RETRY_TEXT.items()}, required=[]),
        'contacts': obj({'manual_approval': {**B, 'description': _MANUAL},
                         'auto_ignore_new_adverts': {**B, 'description': _IGNORE}}, required=[]),
        'channel_resend': {**obj({'enabled': {**B, 'description': _RESEND_ON},
                                  'delay': {**I, 'minimum': 1,
                                            'maximum': CHANNEL_RESEND_MAX_DELAY,
                                            'description': _RESEND_DELAY}}, required=[]),
                           'description': _RESEND},
    }, required=[]),
    # revision 7: what the web UI's Settings -> Chat stores
    'ChatSettings': obj({
        'quote_max_bytes': {**I, 'minimum': 1, 'description': 'A shortened quote keeps at '
                            'most this many UTF-8 bytes (default 20)'},
        'path_popup_timeout_sec': {**I, 'minimum': 1, 'maximum': 60, 'description': 'The web '
                                   'UI closes its route popup after this (default 8)'},
        'path_popup_no_autoclose': {**B, 'description': 'The web UI keeps its route popup open '
                                    'until a click outside (default false)'},
    }, description='Defaults filled in. More fields may follow'),
    'ChatSettingsEnvelope': obj({'chat': ref('ChatSettings')}),
    'ChatSettingsUpdate': obj({
        'quote_max_bytes': {**I, 'minimum': 1, 'maximum': CHAT_MAX['quote_max_bytes']},
        'path_popup_timeout_sec': {**I, 'minimum': 1, 'maximum': CHAT_MAX['path_popup_timeout_sec']},
        'path_popup_no_autoclose': B,
    }, required=[]),
})

PROFILE_ID = {'profile_id': {'type': 'string'}}

op('GET', f'{V1}/search', 'searchMessages', 'Search in messages', tag='conversations',
   role='viewer', ok=(200, 'SearchPage'), errors=(400, 404, 429),
   query={'q': ({'type': 'string', 'minLength': 1, 'maxLength': 200},
                'Required. Every word of it must be in the text, the last one may be the start '
                'of a word (from two characters on). Case and accents do not matter (letters that are not accented ones, '
                'like l with stroke, do); anything but letters and digits only separates words'),
          'conversation': ({'type': 'string'}, 'Only in this conversation'),
          'before': ({'type': 'string', 'maxLength': 64}, 'The next of the page before'),
          'limit': ({'type': 'integer', 'minimum': 1, 'maximum': 100, 'default': 50},
                    'Results per page')},
   description='In the messages the caller may read, as the pages of messages show them. Newest '
               'first, by when they reached this server. 429 busy: too many searches at a time.')
op('POST', f'{V1}/notification-profiles', 'createNotificationProfile',
   'Add a notification profile', tag='notifications', role='owner',
   ok=(201, 'NotificationProfileEnvelope'), errors=(400, 409), body='NotificationProfileWrite',
   description='The last in the list. 409 profile_exists: one has that name. 409 '
               'too_many_profiles: 50 are there. Every change is a setting.changed with the id '
               'notification_profiles.')
op('PUT', f'{V1}/notification-profiles/{{profile_id}}', 'updateNotificationProfile',
   'Replace a notification profile', tag='notifications', role='owner',
   ok=(200, 'NotificationProfileEnvelope'), errors=(400, 404, 409), params=PROFILE_ID,
   body='NotificationProfileWrite', description='It keeps its id and its place. 409 '
   'profile_exists: another one has that name.')
op('DELETE', f'{V1}/notification-profiles/{{profile_id}}', 'deleteNotificationProfile',
   'Delete a notification profile', tag='notifications', role='owner',
   ok=(200, 'NotificationProfileDeleted'), errors=(404,), params=PROFILE_ID,
   description='Channels that used it go back to every message: a channel.prefs_changed each.')
op('GET', f'{V1}/settings', 'getSettings', 'Settings of this server', tag='settings',
   role='owner', ok=(200, 'SettingsEnvelope'))
op('PATCH', f'{V1}/settings', 'updateSettings', 'Change settings of this server',
   tag='settings', role='owner', ok=(200, 'SettingsEnvelope'),
   errors=(400, 409, 502, 503, 504), body='SettingsUpdate',
   description='What is absent stays. All or nothing: an unknown field, a bad value (400) or a '
               'failure of the radio changes no setting here. Only contacts.manual_approval needs '
               'the radio: 503 not connected; 502 refused; 504 no answer, then the radio may have '
               'taken it: send it again, or read contacts.manual_approval after the next connection '
               'or read of the radio, which it follows then. One setting.changed per group.')
op('GET', f'{V1}/settings/chat', 'getChatSettings', 'Chat settings (revision 7)',
   tag='settings', role='viewer', ok=(200, 'ChatSettingsEnvelope'),
   description='Feature settings.chat. What the web UI uses when quoting and showing routes, '
               'for clients that want to do the same. A change is a setting.changed with the id '
               'chat.')
op('PATCH', f'{V1}/settings/chat', 'updateChatSettings', 'Change the chat settings (revision 7)',
   tag='settings', role='owner', ok=(200, 'ChatSettingsEnvelope'), errors=(400, 409),
   body='ChatSettingsUpdate',
   description='What is absent stays; an unknown field or a bad value changes nothing (400). '
               'The web UI sees the change at its next start.')
