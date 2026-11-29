"""Room servers on /api/v1 (R18).

A room is a type-3 contact; its posts are direct messages of the
conversation ``d:<public key>`` (kind ``room``). The room's settings
(saved password, auto-login, viewers, mute) are the owner's; viewers see a
room only when the owner shares it (viewers ``read`` or ``post``) and never
its password state or auto-login.
"""
from flask import current_app

from app.auth.guard import current_role
from app.domain.rooms import can_post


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
