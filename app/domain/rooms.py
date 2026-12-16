"""Room server rules (stage 3, R18): login role, who may post, viewer modes.

Pure: no project, Flask or meshcore imports.

Firmware references (MeshCore simple_room_server/MyMesh.cpp, ClientACL.h):
- ACL role = permissions & 3: 0 guest, 1 read-only, 2 read-write, 3 admin.
- Admin password -> admin; room ("guest") password -> read-write; any other
  password with allow.read.only on -> guest (role 0). Blank password resumes
  an existing ACL entry with whatever role it had.
- A plain post from a role-0 client is dropped with no ACK; every other role
  (read-only included: the room server checks only for role 0) is stored,
  if its timestamp passes the replay check: the room keeps the client's
  last timestamp (by the client's clock, first set by the login), drops a
  lower one without an ACK and ACKs an equal one without storing it
  (app/services/rooms.py next_timestamp).
- LOGIN_SUCCESS legacy byte (meshcore `permissions`): 1 admin, 2 role 0,
  0 anything else. `acl_permissions` (the full ACL byte) and
  `server_timestamp` exist only on newer firmware (companion v1.10+).
"""

from typing import Optional

ROLES = ('admin', 'read_write', 'read_only', 'guest')
_ACL_ROLES = {3: 'admin', 2: 'read_write', 1: 'read_only', 0: 'guest'}
_POSTING_ROLES = frozenset(('admin', 'read_write', 'read_only'))

VIEWER_MODES = ('hidden', 'read', 'post')
DEFAULT_VIEWER_MODE = 'hidden'


def _byte(value) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def role_from_login(payload: Optional[dict]) -> str:
    """Role granted by a LOGIN_SUCCESS payload (or a login result dict).

    acl_permissions wins when present; otherwise the legacy permissions byte:
    1 admin, 2 guest, anything else read-write (old firmware cannot tell
    read-only from read-write, and both may post).
    """
    payload = payload or {}
    acl = _byte(payload.get('acl_permissions'))
    if acl is not None:
        return _ACL_ROLES[acl & 3]
    legacy = _byte(payload.get('permissions'))
    if legacy == 1:
        return 'admin'
    if legacy == 2:
        return 'guest'
    return 'read_write'


def acl_role(payload: Optional[dict]) -> Optional[str]:
    """Role from the ACL byte of newer firmware (companion v1.10+), None
    before it."""
    acl = _byte((payload or {}).get('acl_permissions'))
    return None if acl is None else _ACL_ROLES[acl & 3]


def repeater_role(payload: Optional[dict]) -> str:
    """Role a repeater granted (T18): the ACL byte when there is one, else
    the legacy byte, which a repeater sets to 1 for admin and 0 otherwise."""
    role = acl_role(payload)
    if role is not None:
        return role
    return 'admin' if (payload or {}).get('is_admin') else 'guest'


def can_post(role: Optional[str]) -> bool:
    """True when the room server stores (and ACKs) a post from this role."""
    return role in _POSTING_ROLES


def is_viewer_mode(value) -> bool:
    return isinstance(value, str) and value in VIEWER_MODES


def pick_author(candidates) -> Optional[dict]:
    """The contact a room post's 4-byte author prefix names, of the
    candidates sharing that prefix (blocked ones already left out): the
    only one, else the only chat contact (type 1) among them, else None."""
    candidates = [c for c in (candidates or []) if isinstance(c, dict)]
    if len(candidates) == 1:
        return candidates[0]
    chats = [c for c in candidates if c.get('type') == 1]
    return chats[0] if len(chats) == 1 else None
