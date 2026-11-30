"""X-MC-Radio: a write meant for one radio never reaches another (J3).

A client keeps one cache per radio and may hold queued writes while the radio
behind the server is swapped; the same channel has the same id on every
radio. A write that names its radio is refused with 409 ``radio_changed``
when the server drives another one, or none it knows yet. An empty header
names no radio: refused too. Device management (/auth) is not about a radio.

``expected()`` is what the request saw when it came in, named radio or not;
the send services check it again right before the packet command
(app/services/sends.py Expected).
"""

import dataclasses
from typing import Optional

from flask import current_app, g, request

from app.api.v1 import api_v1_bp
from app.api.v1.errors import error
from app.api.v1.openapi import RADIO_HEADER
from app.services.sends import Expected, db_path, live_radio
from app.services.sync import radio_of

SAFE = ('GET', 'HEAD', 'OPTIONS')
NOT_ABOUT_A_RADIO = '/api/v1/auth/'


@api_v1_bp.before_request
def _radio_must_match():
    if request.method in SAFE or request.path.startswith(NOT_ABOUT_A_RADIO):
        return None
    path = db_path(current_app.db)
    manager = getattr(current_app, 'device_manager', None)
    live = live_radio(manager) if getattr(manager, 'is_connected', False) else ''
    wanted = request.headers.get(RADIO_HEADER)
    stored = radio_of(current_app.db) if wanted is not None or not live else None
    if wanted is not None:
        # None while a swap is under way: the radio on the line and the one
        # the database belongs to do not agree
        driven = None if live and stored and live != stored else stored or live or None
        if wanted.strip().lower() != driven:
            return error('radio_changed', 409,
                         'the server drives another radio: read GET /device, then decide again')
    g.mc_expected = Expected(radio=live or stored or '', db_path=path)
    return None


def expected(channel_id: Optional[str] = None) -> Expected:
    return dataclasses.replace(g.mc_expected, channel_id=channel_id)
