"""GET /api/v1/server and GET /api/v1/openapi.json (R16), both public.

A native client calls /server first: what this server is, which features it
has (clients test features, not versions) and how to authenticate.
"""

from flask import current_app, jsonify

from app import version as app_version
from app.api.v1 import api_v1_bp
from app.api.v1 import openapi
from app.auth.guard import TOKEN_HEADER

API_VERSION = 1
# Grows with every additive change of v1 (J4). Clients still test features;
# the revision is for messages ("update the server") and support.
API_REVISION = 16
# Oldest app release this server still serves, or None: the server's half of
# "which side must be updated". Set only when v1 drops something an app needs.
MIN_APP = None

# Appended to by the commits that add a capability (sync, ws, ...).
FEATURES = ['auth', 'pairing', 'openapi', 'sync', 'conversations', 'contacts', 'channels',
            'device', 'send', 'read_markers', 'operations', 'ws', 'notify', 'rooms',
            # revision 2
            'radio_identity', 'contacts.paged', 'send.client_id', 'notify.backlog',
            'message.details', 'message.echoes', 'message.resend', 'analyzers',
            'channels.write', 'regions', 'contacts.write', 'contacts.pending', 'contacts.paths',
            'blocklist', 'device.details', 'device.stats', 'device.configure', 'device.actions',
            'search', 'search.truncated', 'messages.at', 'notification_profiles.write', 'settings',
            'repeaters',
            # revision 3
            'ws.notify_mode', 'ws.ping_interval', 'notify.radio', 'notify.cursor',
            # revision 4
            'dm.sender_prefix',
            # revision 5
            'ws.notify_settings', 'ws.notify_read_markers', 'contacts.changed_since',
            'contacts.policy',
            # revision 7
            'settings.chat', 'message.repeaters', 'repeaters.sessions',
            # revision 8: app sign-on into the web UI, deep links, embed=app
            'auth.web_session', 'web.embed']
            # revision 9: no new feature. /auth/app-signin takes the code from a form
            # POST only and refuses requests sent by another site (security review);
            # device/stats gains battery_read_at (battery read every 5 min while
            # connected); a direct conversation's favorite is the contact's flag.
FEATURES += [
    # revision 10: Settings > Analyzer and > Observer natively (owners)
    'analyzers.write', 'observer', 'ws.observer_status',
    # revision 11: repeater roles for every login role (T18)
    'repeater.owner_info', 'repeater.clock.anonymous',
    # revision 12: the regions a repeater forwards, for every role (T19)
    'repeater.regions.anonymous',
    # revision 13: an own channel message no repeater echoed is resent once by
    # the server and marked failed (T25); the heard packet of an incoming DM (T23)
    'message.echo_state', 'settings.channel_resend', 'message.dm_echoes',
    # revision 14: a DM to a contact not on the radio is 409 not_on_device (T27)
    'dm.not_on_device',
    # and contacts deleted in bulk after a preview, with the last progress of an
    # operation in GET /operations/{id} (T30)
    'contacts.cleanup', 'contacts.cleanup.nightly', 'operations.progress',
    # revision 15: a channel may go by any of the notification profiles, '*' (B16)
    'notify_any_profile',
    # revision 16: settings the node would store wrong are refused, a region move whose
    # answer was lost denies flood again or fails with flood_unsure (T36)
    'repeater.checked_changes']
# Revision 6, only while MC_DEMO is on: POST /api/v1/auth/demo-device
DEMO_FEATURES = ['auth.demo_device']


@api_v1_bp.route('/server', methods=['GET'])
def get_server():
    guard = current_app.auth_guard
    enabled = guard.enabled
    return jsonify({
        'name': 'mc-webui',
        'version': app_version.RELEASE_VERSION,
        'build': app_version.VERSION_STRING,
        'api_version': API_VERSION,
        'api_revision': API_REVISION,
        'min_app': MIN_APP,
        'instance': current_app.instance_keys.instance_id,
        'features': list(FEATURES) + (list(DEMO_FEATURES) if guard.demo else []),
        'auth': {
            'enabled': enabled,
            'setup_required': enabled and not current_app.auth.has_password(),
            'demo': bool(guard.demo),
            'methods': ['pairing_code', 'password'] if enabled else [],
            'token_header': TOKEN_HEADER,
        },
    })


@api_v1_bp.route('/openapi.json', methods=['GET'])
def get_openapi():
    return jsonify(openapi.build())
