"""
Notification profiles — what counts as news on a channel.

A profile is a named list of rules a channel message is tested against. A
channel in profile mode raises its unread badge and posts a browser
notification only for messages that pass; the rest still land in the chat,
they just do not call for attention. It may also go by any of the profiles
(``ANY_PROFILE``): one that passes is enough. Profiles apply to channels only — a
direct message is always news.

Rules (`type`, optional `value`):

- ``mention`` — the message contains this device's name
- ``text``    — the message contains ``value``
- ``sender``  — the sender's name contains ``value``

Matching is case-insensitive and folds diacritics ("Kraków" matches "krakow"),
using the same table as the chat filter, so a rule behaves like the search box
the user already knows. A profile's ``match`` says whether ``any`` rule or
``all`` rules must pass.

Profiles live as one JSON list under the ``notification_profiles`` key of
``app_settings``; which channel uses which profile is the ``notify_profile``
column of ``read_status`` (see read_status.py).

Since R17 the rules are evaluated on the server only (app/domain/notify_rules
and app/services/notifications): the unread counts here and the ``notify``
decision the web UI and /api/v1/ws alerts on come from the same code. This
module keeps the 2.x reads; changes go through app/services/notify_profiles.
"""

import logging
from typing import Dict, List, Optional, Tuple

from flask import current_app

logger = logging.getLogger(__name__)

SETTING_KEY = 'notification_profiles'

from app.services.notify_profiles import new_profile_id  # noqa: E402,F401
# The rules themselves live in app/domain/notify_rules.py (R17); re-exported
# here for the 2.x routes and the existing tests.
from app.domain.notify_rules import (  # noqa: E402,F401
    ANY_PROFILE, MATCH_MODES, MAX_NAME_LEN, MAX_RULES, MAX_VALUE_LEN, RULE_TYPES,
    normalize, profile_matches, profiles_for, rule_matches, validate_profile,
)


def summarize(profile: dict) -> str:
    """One-line description for logs."""
    parts = []
    for r in profile.get('rules') or []:
        if r.get('type') == 'mention':
            parts.append('mention')
        else:
            parts.append(f"{r.get('type')}={r.get('value')!r}")
    return f"{profile.get('name')!r} ({profile.get('match')}: {', '.join(parts)})"


# ================================================================
# Storage
# ================================================================

def _get_db():
    return getattr(current_app, 'db', None)


def load_profiles() -> List[dict]:
    """All profiles, in the order they were created."""
    db = _get_db()
    if not db:
        return []
    return db.get_notification_profiles()


def profiles_by_id() -> Dict[str, dict]:
    return {p['id']: p for p in load_profiles()}


def get_profile(profile_id: str) -> Optional[dict]:
    return profiles_by_id().get(profile_id)

