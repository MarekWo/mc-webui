"""Who may call what: the policy tables (ADR-003 roles, R13).

Keyed on ``"<METHOD> <url rule>"`` (Flask's rule string, e.g.
``GET /api/channels/<int:index>/qr``), not on path regexes, so a route is
classified once whatever its arguments. HEAD and OPTIONS count as GET.

- PUBLIC: anyone, logged in or not.
- A viewer may GET only what is in VIEWER_READ (default deny: a new GET route
  is owner-only until someone lists it here). tests/test_auth_web.py fails
  when a GET rule is in no table, so nobody forgets to decide.
- OWNER_READ lists the GETs a viewer may NOT have, explicitly, for that test:
  secrets (channel QR, backups, logs, console history, diagnostics captures,
  MQTT broker credentials) and GETs that transmit (repeater requests go over
  the air on the owner's login session).
- READ_POST are reads whose arguments come in a body; a viewer may make them.
- Writes are owner-only, except VIEWER_SEND when ``viewer_can_send`` is on.
"""

from typing import Optional

PUBLIC = frozenset({
    'GET /static/<path:filename>',
    'GET /i18n/<path:filename>',
    'GET /health',
    'GET /health/strict',
    # The host-side update scripts poll it without credentials.
    'GET /api/version',
    'GET /login', 'POST /login',
    'GET /setup', 'POST /setup',
    'POST /logout',
    # App sign-on (revision 8): the one-time code is the credential
    'GET /auth/app-signin', 'POST /auth/app-signin',
    # Native clients exchange a pairing code or the password for a token.
    'POST /api/v1/auth/pair',
    'POST /api/v1/auth/token',
    # MC_DEMO only (a 404 otherwise): a viewer token without a code (revision 6)
    'POST /api/v1/auth/demo-device',
    'GET /api/v1/server',
    'GET /api/v1/openapi.json',
    # The live stream authenticates in its first message (app/api/v1/ws.py)
    'GET /api/v1/ws',
})

VIEWER_PAGES = frozenset({
    'GET /',
    'GET /dm',
    'GET /contacts/manage',
    'GET /contacts/add',
    'GET /contacts/pending',
    'GET /contacts/existing',
    'GET /path-analyzer',
    'GET /repeaters',
})

OWNER_PAGES = frozenset({
    'GET /console',
    'GET /logs',
    'GET /repeaters/manage',
    'GET /devices',
})

VIEWER_READ = frozenset({
    'GET /api/status',
    'GET /api/messages',
    'GET /api/messages/meta',
    'GET /api/messages/<int:msg_id>/meta',
    'GET /api/messages/updates',
    'GET /api/messages/search',
    'GET /api/path-analyzer/messages',
    'GET /api/archives',
    'GET /api/contacts',
    'GET /api/contacts/cached',
    'GET /api/contacts/detailed',
    'GET /api/contacts/<pubkey>/paths',
    'GET /api/contacts/<pubkey>/no_auto_flood',
    'GET /api/contacts/repeaters',
    'GET /api/contacts/protected',
    'GET /api/contacts/blocked-names',
    'GET /api/contacts/blocked-names-list',
    'GET /api/contacts/pending',
    'GET /api/contacts/settings',
    'GET /api/contacts/cleanup-settings',
    'GET /api/advertisements',
    'GET /api/channels',                  # keys blanked for non-owners
    'GET /api/channels/scopes',
    'GET /api/channels/muted',
    'GET /api/channels/favorites',
    'GET /api/dm/conversations',
    'GET /api/dm/messages',
    'GET /api/dm/updates',
    'GET /api/dm/auto_retry',
    'GET /api/read_status',
    'GET /api/notification-profiles',
    'GET /api/chat/settings',
    'GET /api/ui/settings',
    'GET /api/device/info',
    'GET /api/device/stats',
    'GET /api/device/commands',
    'GET /api/device/settings',
    'GET /api/regions',
    'GET /api/analyzers',
    'GET /api/retention-settings',
    'GET /api/observer/settings',
    'GET /api/repeaters',
    'GET /api/repeaters/<public_key>',
    'GET /api/repeaters/<public_key>/session',
    'GET /api/v1/auth/me',
    'GET /api/v1/sync',                # owner-only event types filtered out
    # R16 read model: allow-listed DTOs (app/api/v1/dto.py), never a channel key
    'GET /api/v1/conversations',
    'GET /api/v1/conversations/<conversation_id>',
    'GET /api/v1/conversations/<conversation_id>/messages',
    'GET /api/v1/search',              # what the pages above show, no more
    'GET /api/v1/messages',
    'GET /api/v1/messages/<message_id>',
    'GET /api/v1/messages/<message_id>/echoes',
    'GET /api/v1/analyzers',
    'GET /api/v1/contacts',
    'GET /api/v1/contacts/<public_key>',
    'GET /api/v1/contacts/<public_key>/uri',       # key, type and name, as above
    'GET /api/v1/contacts/<public_key>/paths',     # as 2.x
    'GET /api/v1/contacts/pending',                # as 2.x
    'GET /api/v1/blocklist',                       # as 2.x
    'GET /api/v1/channels',
    'GET /api/v1/channels/<channel_id>',
    'GET /api/v1/regions',             # names only, never the scope keys
    'GET /api/v1/device',
    'GET /api/v1/device/stats',        # as 2.x: the last known, nothing is sent
    'GET /api/v1/settings/chat',       # as 2.x GET /api/chat/settings (revision 7)
    # R17: the caller's own notification switches; the shared profiles
    'GET /api/v1/notifications/settings',
    'GET /api/v1/notifications',
    'GET /api/v1/notification-profiles',
    # R18: rooms the owner shares (hidden ones are a 404 for viewers)
    'GET /api/v1/rooms',
    'GET /api/v1/rooms/<public_key>',
}) | VIEWER_PAGES

OWNER_READ = frozenset({
    'GET /api/channels/<int:index>/qr',
    'GET /api/backup/list',
    'GET /api/backup/download',
    'GET /api/logs',
    'GET /api/console/history',
    'GET /api/console/output',
    'GET /api/diagnostics/status',
    'GET /api/diagnostics/captures/<capture_id>/download',
    'GET /api/observer/brokers',
    'GET /api/observer/status',        # broker hosts, users, errors
    'GET /api/device/config',          # raw own position (device/info scrubs it)
    'GET /api/db/size',
    'GET /api/db/vacuum/status',
    'GET /api/check-update',
    'GET /api/updater/status',
    'GET /api/repeaters/<public_key>/status',
    'GET /api/repeaters/<public_key>/telemetry',
    'GET /api/repeaters/<public_key>/settings',
    'GET /api/repeaters/<public_key>/regions',
    'GET /api/repeaters/<public_key>/neighbours',
    'GET /api/repeaters/<public_key>/clock',
    'GET /api/v1/channels/<channel_id>/share',     # the channel key
    'GET /api/v1/auth/devices',
    'GET /api/v1/auth/pairing-codes/current',
    'GET /api/v1/auth/settings',
    # R16: operations transmit or change the radio; results may hold CLI replies
    'GET /api/v1/settings',            # server policy
    'GET /api/v1/contacts/policy',     # asks the radio; owner settings (revision 5)
    'GET /api/v1/contacts/cleanup/settings',    # the nightly job (revision 14)
    'GET /api/v1/operations',
    'GET /api/v1/operations/<op_id>',
    'GET /api/v1/capabilities',
    'GET /api/v1/repeaters',           # what the owner's admin sessions are
    'GET /api/v1/repeaters/<public_key>',
    'GET /api/v1/repeaters/sessions',              # revision 7
    'GET /api/v1/repeaters/<public_key>/session',  # revision 7
    'GET /api/v1/observer',            # broker hosts, users, errors (revision 10)
}) | OWNER_PAGES

# Reads too long for a query string (one read marker per conversation).
READ_POST = frozenset({
    'POST /api/messages/updates',
    'POST /api/dm/updates',
})

# Writes a viewer may make when the server allows viewers to send.
VIEWER_SEND = frozenset({
    'POST /api/messages',
    'POST /api/messages/<int:msg_id>/resend',
    'POST /api/dm/messages',
    'POST /api/read_status/mark_read',
    'POST /api/read_status/mark_all_read',
    'POST /api/v1/conversations/<conversation_id>/messages',
    'POST /api/v1/conversations/<conversation_id>/read',
    'POST /api/v1/messages/<message_id>/resend',
})

# Writes any signed-in caller may make to its own state, whatever
# viewer_can_send says (R17). The handler takes the target from the
# principal, never from the request.
SELF_WRITE = frozenset({
    'PATCH /api/v1/notifications/settings',
    # revision 8: a sign-on code for the caller's own device (tokens only)
    'POST /api/v1/auth/web-session-code',
})

# GETs that transmit on the radio. SameSite=Lax still sends the cookie on a
# cross-site top-level navigation, so these need the CSRF header like writes.
TRANSMITTING_GETS = frozenset({
    'GET /api/repeaters/<public_key>/status',
    'GET /api/repeaters/<public_key>/telemetry',
    'GET /api/repeaters/<public_key>/settings',
    'GET /api/repeaters/<public_key>/regions',
    'GET /api/repeaters/<public_key>/neighbours',
    'GET /api/repeaters/<public_key>/clock',
})

SAFE_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})


def rule_key(method: str, rule: Optional[str]) -> Optional[str]:
    if rule is None:
        return None
    if method in SAFE_METHODS:
        method = 'GET'
    return f'{method} {rule}'


def is_public(key: Optional[str]) -> bool:
    return key in PUBLIC


def decide(role: Optional[str], key: Optional[str], viewer_can_send: bool) -> Optional[str]:
    """None when allowed, else the refusal: 'auth_required' or 'forbidden'.

    ``key`` None means no route matched (a 404 to be): only an authenticated
    caller learns that, so unknown paths cannot be probed anonymously.
    """
    if key in PUBLIC:
        return None
    if role is None:
        return 'auth_required'
    if role == 'owner' or key is None:
        return None
    if role != 'viewer':
        return 'forbidden'
    if key.startswith('GET '):
        return None if key in VIEWER_READ else 'forbidden'
    if key in SELF_WRITE or key in READ_POST:
        return None
    if key in VIEWER_SEND and viewer_can_send:
        return None
    return 'forbidden'
