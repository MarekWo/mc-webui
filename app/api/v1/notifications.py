"""Notifications in /api/v1 (R17).

- ``GET|PATCH /notifications/settings``: the caller's own per-device switches
  (master switch and sound), stored with its device token row. Only a paired
  device has a row; a browser session keeps its switch locally (Marek,
  2026-11-29), so GET answers ``stored: false`` and PATCH 409 ``not_a_device``.
  The device id comes from the authenticated principal only.
- ``GET /notification-profiles``: the shared profile definitions; owners add,
  change and delete them (G7).
- ``PATCH /channels/<channel_id>``: owner: mute, favourite, profile, region.

- ``GET /notifications``: the alerts missed since a cursor (J2,
  app/services/notify_backlog.py).

``notify`` frames themselves go over /api/v1/ws (app/web/ws_hub.py).
"""
from flask import current_app, g, jsonify, request

from app.api.v1 import api_v1_bp
from app.api.v1.errors import error
from app.api.v1.radio_guard import expected
from app.services.conversations import is_channel_id
from app.services.notify_profiles import MAX_PROFILES, ProfilesService

DEFAULTS = {'enabled': True, 'sound': True}


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def _bool_field(body, name):
    """(present, value); raises ValueError for a non-boolean."""
    if name not in body:
        return False, None
    v = body[name]
    if not isinstance(v, bool):
        raise ValueError(f'{name} must be a boolean')
    return True, v


def _service():
    guard = getattr(current_app, 'auth_guard', None)
    return getattr(guard, 'service', None)


def _settings(prefs, stored):
    return jsonify({'settings': {'enabled': prefs['enabled'], 'sound': prefs['sound'],
                                 'stored': stored}})


@api_v1_bp.route('/notifications/settings', methods=['GET'])
def get_notification_settings():
    p = getattr(g, 'mc_principal', None)
    svc = _service()
    if p is not None and p.kind == 'token' and svc is not None:
        prefs = svc.device_notify(p.device_id)
        if prefs is not None:
            return _settings(prefs, True)
    return _settings(DEFAULTS, False)


@api_v1_bp.route('/notifications/settings', methods=['PATCH'])
def update_notification_settings():
    p = getattr(g, 'mc_principal', None)
    svc = _service()
    if p is None or p.kind != 'token' or p.device_id is None or svc is None:
        return error('not_a_device', 409,
                     'only a paired device stores notification settings; '
                     'a browser keeps its switch locally')
    body = _body()
    has_e, enabled = _bool_field(body, 'enabled')
    has_s, sound = _bool_field(body, 'sound')
    if not (has_e or has_s):
        raise ValueError('nothing to change: send enabled and/or sound')
    prefs = svc.set_device_notify(p.device_id, enabled, sound)
    if prefs is None:
        return error('not_found')
    _refresh_hub(p.device_id, prefs)
    return _settings(prefs, True)


def _refresh_hub(device_id, prefs):
    hub = getattr(current_app, 'ws_hub', None)
    if hub is not None:
        hub.set_notify_prefs(f'device:{device_id}', prefs['enabled'], prefs['sound'])


@api_v1_bp.route('/notifications', methods=['GET'])
def list_missed_notifications():
    from app.auth.guard import current_role
    from app.services.notify_backlog import DEFAULT_LIMIT, MAX_LIMIT, NotificationBacklog
    raw = request.args.get('limit')
    try:
        limit = DEFAULT_LIMIT if raw in (None, '') else int(raw)
    except ValueError:
        limit = 0
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f'limit must be an integer from 1 to {MAX_LIMIT}')
    prefs = DEFAULTS
    p = getattr(g, 'mc_principal', None)
    svc = _service()
    if p is not None and p.kind == 'token' and svc is not None:
        prefs = svc.device_notify(p.device_id) or DEFAULTS
    backlog = NotificationBacklog(lambda: current_app.db, current_app.notifications,
                                  current_role())
    return jsonify(backlog.page(request.args.get('since'), limit,
                                enabled=prefs['enabled'], sound=prefs['sound']))


@api_v1_bp.route('/notification-profiles', methods=['GET'])
def list_notification_profiles():
    notifications = getattr(current_app, 'notifications', None)
    profiles = notifications.profiles() if notifications else []
    return jsonify({'profiles': [_profile(p) for p in profiles]})


def _profile(p):
    return {'id': p['id'], 'name': p.get('name') or '', 'match': p.get('match') or 'any',
            'rules': [{k: r[k] for k in ('type', 'value') if k in r}
                      for r in (p.get('rules') or [])]}


def _profiles():
    return ProfilesService(lambda: current_app.db)


def _profile_body():
    """The body of a write; what validate_profile() would take for text is
    refused unless it is text."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ValueError('The body must be a JSON object')
    rules = body.get('rules')
    values = [body.get('name'), body.get('match')]
    for rule in rules if isinstance(rules, list) else []:
        if isinstance(rule, dict):
            values += [rule.get('type'), rule.get('value')]
    for value in values:
        if value is not None and not isinstance(value, str):
            raise ValueError('name, match, type and value must be strings')
        if value and any('\ud800' <= c <= '\udfff' for c in value):
            raise ValueError('text must be valid Unicode')
    return body


def _profiles_changed():
    notifications = getattr(current_app, 'notifications', None)
    if notifications is not None:
        notifications.invalidate()


@api_v1_bp.route('/notification-profiles', methods=['POST'])
def create_notification_profile():
    profile = _profiles().create(_profile_body(), limit=MAX_PROFILES, expect=expected())
    _profiles_changed()
    return jsonify({'profile': _profile(profile)}), 201


@api_v1_bp.route('/notification-profiles/<profile_id>', methods=['PUT'])
def update_notification_profile(profile_id):
    profile = _profiles().update(profile_id, _profile_body(), expect=expected())
    _profiles_changed()
    return jsonify({'profile': _profile(profile)})


@api_v1_bp.route('/notification-profiles/<profile_id>', methods=['DELETE'])
def delete_notification_profile(profile_id):
    gone = _profiles().delete(profile_id, expect=expected())
    _profiles_changed()
    return jsonify({'deleted': profile_id, 'channels': gone['channels']})


@api_v1_bp.route('/channels/<channel_id>', methods=['PATCH'])
def update_channel(channel_id):
    """Owner: the shared per-channel state (audit section 13 answer 3)."""
    db = current_app.db
    rows = db.channel_summaries(channel_id) if is_channel_id(channel_id) else []
    if not rows:
        raise LookupError(f'No channel {channel_id[:80]}')
    row = rows[0]
    body = _body()
    has_m, muted = _bool_field(body, 'muted')
    has_f, favorite = _bool_field(body, 'favorite')
    has_p = 'notify_profile' in body
    # '' means null too (J11): generated clients cannot send an explicit null
    profile = (body.get('notify_profile') if has_p else None)
    if profile == '':
        profile = None
    if has_p and profile is not None:
        notifications = getattr(current_app, 'notifications', None)
        known = {p['id'] for p in (notifications.profiles() if notifications else [])}
        if not isinstance(profile, str) or profile not in known:
            raise ValueError('notify_profile must be the id of an existing profile, or null')
    has_r = 'region' in body
    region = body.get('region')
    if region == '':
        region = None
    if region is not None and not isinstance(region, str):
        raise ValueError('region must be the name of an existing region, or null')
    if not (has_m or has_f or has_p or has_r):
        raise ValueError('nothing to change: send muted, favorite, notify_profile and/or region')
    if has_r:
        db.set_channel_region(channel_id, region)     # first: an unknown one changes nothing
    idx = int(row['idx'])
    if has_m or has_p:
        new_muted = muted if has_m else bool(row.get('muted'))
        new_profile = profile if has_p else row.get('notify_profile')
        if has_p and profile is not None and not has_m:
            new_muted = False          # choosing a profile unmutes, as in the web UI
        db.set_channel_notify(idx, new_muted, None if new_muted else new_profile)
    if has_f:
        db.set_channel_favorite(idx, favorite)
    from app.api.v1 import dto
    from app.services.conversations import ConversationService
    notifications = getattr(current_app, 'notifications', None)
    if notifications is not None:
        notifications.invalidate()
    item = ConversationService(lambda: db, notify_context=notifications.context_and_name
                               if notifications else None).get(f'c:{channel_id}')
    return jsonify({'conversation': dto.conversation(item)})
