"""The sync feed for clients (R16): pages of the event log, filtered by role.

Flask-free: GET /api/v1/sync (app/api/v1/sync.py) and the WebSocket hub use
the same pieces.

- ``public_event``: what a client sees of an event: its ``cursor`` (resume
  point right after it) instead of the internal ``log`` / ``seq``.
- ``visible_to(role, type)``: viewers never see operation.*,
  observer_broker.*, repeater.* or analyzer.* events. A skipped event still
  advances the cursor, so a viewer's page can be empty with ``more: true``.
- ``parse_cursor``: the client's cursor is opaque, at most 256 characters.
  Today it is the radio log cursor ``<log_id>.<seq>``; a later composite
  cursor joins parts with ``~``, the radio part first. A malformed cursor is
  not an error: it answers ``resync_required`` with the head cursor.
"""

import re
from typing import Callable, Optional, Tuple

from app.storage.radio_db.events import cursor_of

MAX_CURSOR = 256
PART_SEPARATOR = '~'
DEFAULT_LIMIT = 500
MAX_LIMIT = 1000

# room.: owner settings (R18); viewers learn about rooms from the rooms API
HIDDEN_FROM_VIEWERS = ('operation.', 'observer_broker.', 'repeater.', 'analyzer.', 'room.')

_RADIO_CURSOR = re.compile(r'^[0-9A-Za-z_-]{1,64}\.\d{1,19}$')


def visible_to(role: Optional[str], type_: str) -> bool:
    if role == 'owner':
        return True
    return not str(type_).startswith(HIDDEN_FROM_VIEWERS)


def public_event(event: dict) -> dict:
    return {
        'cursor': cursor_of(event),
        'ts': event['ts'],
        'type': event['type'],
        'kind': event['kind'],
        'id': event['id'],
        'conversation': event.get('conversation'),
        'data': event.get('data') or None,
    }


def render(event: dict) -> Tuple[Optional[str], Optional[int], dict]:
    """(log_id, seq, public event): the WebSocket hub's render hook."""
    return event.get('log'), event.get('seq'), public_event(event)


def parse_cursor(value) -> Optional[str]:
    """The radio log cursor inside a client cursor, or None (resync)."""
    if not isinstance(value, str) or not value or len(value) > MAX_CURSOR:
        return None
    radio = value.split(PART_SEPARATOR, 1)[0]
    return radio if _RADIO_CURSOR.match(radio) else None


def make_cursor(radio: str) -> str:
    return radio


def radio_of(db) -> Optional[str]:
    """The public key of the radio this database belongs to (J3); None before
    its first connect. A client's cache belongs to one radio: channel ids are
    hashes of the key, so Public has the same id on every radio."""
    get = getattr(db, 'get_device_info', None)
    row = get() if get else None
    return ((row or {}).get('public_key') or '').lower() or None


class SyncService:
    def __init__(self, db: Callable):
        self._db = db   # callable -> Database (anything with read_events)

    def page(self, since: Optional[str], limit: int = DEFAULT_LIMIT,
             role: Optional[str] = 'owner') -> dict:
        if not 1 <= int(limit) <= MAX_LIMIT:
            raise ValueError(f'limit must be between 1 and {MAX_LIMIT}')
        radio = parse_cursor(since)
        db = self._db()
        page = db.read_events(radio, int(limit))
        return {
            'events': [public_event(e) for e in page.events if visible_to(role, e['type'])],
            'cursor': make_cursor(page.cursor),
            'more': page.more,
            'resync_required': page.resync_required,
            'resync_reason': page.reason,
            'radio': radio_of(db),
        }
