"""Room servers on /api/v1 (R18).

A room is a type-3 contact; its posts are direct messages of the
conversation ``d:<public key>`` (kind ``room``). The room's settings
(saved password, auto-login, viewers, mute) are the owner's; viewers see a
room only when the owner shares it (viewers ``read`` or ``post``) and never
its password state or auto-login.

- ``GET /rooms``, ``GET /rooms/{public_key}``: viewers too (shared rooms only;
  a hidden room is a 404 for them).
- ``PATCH /rooms/{public_key}`` (owner): password (write-only; null or ''
  forgets it), auto_login, viewers, muted.
- ``POST /rooms/{public_key}/login`` (owner): {password?, save?} -> 202 with
  the ``room.login`` operation; the password stays in the operation's
  closure (app/services/capabilities.py).
- ``POST /rooms/{public_key}/logout`` (owner): local logout, auto-login off.

Posting is ``POST /conversations/d:<public key>/messages`` (app/api/v1/sending.py).
"""
from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp, dto
from app.api.v1.radio_guard import expected
from app.auth.guard import current_principal, current_role
from app.auth.service import principal_key
from app.domain.rooms import VIEWER_MODES, can_post, is_viewer_mode
from app.radio.commands import NotConnected
from app.services.capabilities import CAPABILITIES
from app.services.conversations import is_public_key


def is_owner() -> bool:
    return current_role() == 'owner'


def viewer_can_send() -> bool:
    guard = getattr(current_app, 'auth_guard', None)
    if guard is None or not getattr(guard, 'enabled', False):
        return True
    return bool(guard.viewer_can_send())


def session_state(public_key: str) -> dict:
    """The radio's session with a room, or 'not logged in' when the manager
    has no room service (tests' stand-ins, before connect)."""
    rooms = getattr(current_app.device_manager, 'rooms', None)
    if rooms is None:
        return {'logged_in': False, 'role': None, 'logged_in_at': None,
                'last_heard': None, 'stale': False}
    return rooms.session_state(public_key)


def viewer_may_post(viewers) -> bool:
    return viewers == 'post' and viewer_can_send()


def room_view(owner: bool):
    """callable(dm summary row) -> the ``room`` block of a conversation."""
    allowed = None if owner else viewer_can_send()

    def view(item: dict) -> dict:
        state = session_state(item['pk'])
        may = bool(state.get('logged_in')) and can_post(state.get('role'))
        viewers = item.get('room_viewers') or 'hidden'
        if owner:
            return {'can_post': may, 'logged_in': bool(state.get('logged_in')),
                    'role': state.get('role'), 'viewers': viewers}
        return {'can_post': may and viewers == 'post' and allowed}
    return view


# -- endpoints ---------------------------------------------------------------------

def _row(public_key: str) -> dict:
    """The room (a type-3 contact) as the caller may see it; 404 otherwise.
    A room the owner does not share is a 404 for viewers, not a 403."""
    key = (public_key or '').lower()
    rows = current_app.db.room_summaries(key) if is_public_key(key) else []
    if not rows or (not is_owner() and rows[0]['viewers'] not in ('read', 'post')):
        raise LookupError(f'No room {str(public_key)[:80]}')
    return rows[0]


def _room(row: dict) -> dict:
    owner = is_owner()
    return dto.room(row, session_state(row['public_key']), owner=owner,
                    viewer_send=None if owner else viewer_can_send())


def _body() -> dict:
    body = request.get_json(silent=True)
    if body is None:
        return {}
    if not isinstance(body, dict):
        raise ValueError('The body must be a JSON object')
    return body


@api_v1_bp.route('/rooms', methods=['GET'])
def list_rooms():
    owner = is_owner()
    rows = [r for r in current_app.db.room_summaries()
            if owner or r['viewers'] in ('read', 'post')]
    return jsonify({'rooms': [_room(r) for r in rows]})


@api_v1_bp.route('/rooms/<public_key>', methods=['GET'])
def get_room(public_key):
    return jsonify({'room': _room(_row(public_key))})


@api_v1_bp.route('/rooms/<public_key>', methods=['PATCH'])
def update_room(public_key):
    """Owner: saved password (write-only; null or '' forgets it), auto-login,
    what viewers may do, mute."""
    row = _row(public_key)
    key = row['public_key']
    body = _body()
    fields = {}
    for name in ('auto_login', 'muted'):
        if name in body:
            if not isinstance(body[name], bool):
                raise ValueError(f'{name} must be true or false')
            fields[name] = body[name]
    if 'viewers' in body:
        if not is_viewer_mode(body['viewers']):
            raise ValueError(f"viewers must be one of {', '.join(VIEWER_MODES)}")
        fields['viewers'] = body['viewers']
    has_password = 'password' in body
    password = body.get('password')
    if has_password and password is not None and (
            not isinstance(password, str) or len(password) > 64):
        raise ValueError('password must be a string of at most 64 characters, or null')
    if not fields and not has_password:
        raise ValueError('nothing to change: send password, auto_login, viewers and/or muted')
    db = current_app.db
    if fields:
        db.save_room_settings(key, **fields)
    if has_password:
        db.set_room_password(key, password or None)
    return jsonify({'room': _room(db.room_summaries(key)[0])})


@api_v1_bp.route('/rooms/<public_key>/login', methods=['POST'])
def login_room(public_key):
    """Owner: start a login (operation room.login); 202 with the operation."""
    row = _row(public_key)
    body = _body()
    params = {'public_key': row['public_key']}
    for name in ('password', 'save'):
        if name in body:
            params[name] = body[name]
    CAPABILITIES['room.login'].validate(params)       # 400 before anything is sent
    manager = current_app.device_manager
    if not getattr(manager, 'is_connected', False) or getattr(manager, 'capabilities', None) is None:
        raise NotConnected('the radio is not connected')
    op = manager.capabilities.start('room.login', params,
                                    started_by=principal_key(current_principal()),
                                    expect=expected())
    return jsonify({'operation': op.public()}), 202


@api_v1_bp.route('/rooms/<public_key>/logout', methods=['POST'])
def logout_room(public_key):
    """Owner: log out locally and switch auto-login off."""
    row = _row(public_key)
    rooms = getattr(current_app.device_manager, 'rooms', None)
    if rooms is None:
        raise NotConnected('the radio is not connected')
    rooms.logout(row['public_key'])
    return jsonify({'room': _room(current_app.db.room_summaries(row['public_key'])[0])})
