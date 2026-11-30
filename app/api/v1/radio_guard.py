"""X-MC-Radio: a write meant for one radio never reaches another (J3).

A client keeps one cache per radio and may hold queued writes while the radio
behind the server is swapped; the same channel has the same id on every
radio. A write that names its radio is refused with 409 ``radio_changed``
when the server drives another one, or none it knows yet.
"""

from flask import current_app, request

from app.api.v1 import api_v1_bp
from app.api.v1.errors import error
from app.services.sync import radio_of

RADIO_HEADER = 'X-MC-Radio'
SAFE = ('GET', 'HEAD', 'OPTIONS')


def driven_radio():
    """The radio on the line and the radio the database belongs to, when they
    agree; None while a swap is under way."""
    stored = radio_of(current_app.db)
    manager = getattr(current_app, 'device_manager', None)
    if getattr(manager, 'is_connected', False):
        info = getattr(manager, 'self_info', None)
        live = str((info or {}).get('public_key') or '').lower() if isinstance(info, dict) else ''
        if live and stored and live != stored:
            return None
        return stored or live or None
    return stored


@api_v1_bp.before_request
def _radio_must_match():
    wanted = request.headers.get(RADIO_HEADER)
    if not wanted or request.method in SAFE:
        return None
    if wanted.strip().lower() != driven_radio():
        return error('radio_changed', 409,
                     'the server drives another radio: read GET /device, then decide again')
    return None
