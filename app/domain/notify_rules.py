"""Notification rules: which incoming message asks for attention (R17).

Pure: no I/O, no Flask. The one place the decision is made. The unread
badges of the 2.x API, the Socket.IO ``new_message`` payload the web UI
alerts on, and the ``notify`` frames of ``/api/v1/ws`` all come from here
(before R17 the browser evaluated the same rules again in app.js).

A profile is a named list of rules (``type``, optional ``value``):

- ``mention`` -- the message contains this device's name
- ``text``    -- the message contains ``value``
- ``sender``  -- the sender's name contains ``value``

Matching is case-insensitive and folds diacritics ("Krakow" matches
"krakow"), with the same table as the chat filter
(app/static/js/filter-utils.js normalizeText). A profile's ``match`` says
whether ``any`` rule or ``all`` rules must pass.

A channel goes by one profile, or by any of them (``ANY_PROFILE`` in place of
an id, B16): one that passes is enough, also one made later. Without any
profile every message asks for attention, and the choice stays. mc-app has a
port for radios it talks to directly (lib/features/notifications/
notify_rules.dart): change both.

Attention values (``evaluate``):

- ``all``     -- a channel message on a channel without a profile: badge + alert
- ``profile`` -- it passed the channel's profile (or any of them): badge + alert
- ``quiet``   -- it failed the channel's profile (or all of them): no badge, no alert
- ``muted``   -- the channel is muted: badge, no alert
- ``dm``      -- a direct message: badge + alert
- ``own``     -- our own message: neither
"""

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Dict, FrozenSet, Optional, Tuple

RULE_TYPES = ('mention', 'text', 'sender')
MATCH_MODES = ('any', 'all')
# In place of a channel's profile id: any of the profiles. No id looks like this.
ANY_PROFILE = '*'

MAX_NAME_LEN = 60
MAX_RULES = 20
MAX_VALUE_LEN = 100

ALL, PROFILE, QUIET, MUTED, DM, OWN = 'all', 'profile', 'quiet', 'muted', 'dm', 'own'
ATTENTION = (ALL, PROFILE, QUIET, MUTED, DM, OWN)
# Attention values that post an alert (and a /api/v1/ws `notify` frame)
ALERTS = frozenset({ALL, PROFILE, DM})
# ... and those that raise the unread badge
COUNTS = frozenset({ALL, PROFILE, MUTED, DM})

# Same table as normalizeText() in app/static/js/filter-utils.js.
_DIACRITIC_MAP = {
    'ą': 'a', 'á': 'a', 'à': 'a', 'â': 'a', 'ä': 'a', 'ã': 'a', 'å': 'a',
    'ć': 'c', 'č': 'c', 'ç': 'c',
    'ę': 'e', 'é': 'e', 'è': 'e', 'ê': 'e', 'ë': 'e',
    'í': 'i', 'ì': 'i', 'î': 'i', 'ï': 'i',
    'ł': 'l',
    'ń': 'n', 'ñ': 'n',
    'ó': 'o', 'ò': 'o', 'ô': 'o', 'ö': 'o', 'õ': 'o', 'ő': 'o', 'ø': 'o',
    'ś': 's', 'š': 's', 'ß': 'ss',
    'ú': 'u', 'ù': 'u', 'û': 'u', 'ü': 'u', 'ű': 'u',
    'ý': 'y', 'ÿ': 'y',
    'ź': 'z', 'ż': 'z', 'ž': 'z',
}
_DIACRITIC_TABLE = str.maketrans(_DIACRITIC_MAP)


# ================================================================
# Matching
# ================================================================

def normalize(text) -> str:
    """Lowercase and fold diacritics, exactly as the chat filter does."""
    return _fold(str(text)) if text else ''


# Kept, as an unread count tests up to 500 messages against every rule of every
# profile (ANY_PROFILE): more entries than there are rules (50 profiles of 20)
@lru_cache(maxsize=4096)
def _fold(text: str) -> str:
    return text.lower().translate(_DIACRITIC_TABLE)


def rule_matches(rule: dict, sender: str, content: str, own_name: str) -> bool:
    """True when one rule passes for a message."""
    rtype = rule.get('type')
    if rtype == 'mention':
        needle = normalize(own_name)
        return bool(needle) and needle in normalize(content)
    if rtype == 'text':
        needle = normalize(rule.get('value'))
        return bool(needle) and needle in normalize(content)
    if rtype == 'sender':
        needle = normalize(rule.get('value'))
        return bool(needle) and needle in normalize(sender)
    return False


def profile_matches(profile: dict, sender: str, content: str, own_name: str) -> bool:
    """
    True when a message passes the profile.

    A profile without rules passes nothing: validation never stores one, so
    reaching that case means the data was edited by hand, and staying quiet is
    the safer misreading of an intent nobody spelled out.
    """
    rules = profile.get('rules') or []
    if not rules:
        return False
    results = (rule_matches(r, sender, content, own_name) for r in rules)
    if profile.get('match') == 'all':
        return all(results)
    return any(results)


def profiles_for(profiles: Dict[str, dict], profile_id: Optional[str]) -> Dict[str, dict]:
    """The profiles a channel with ``profile_id`` goes by, of those there are;
    one that passes is enough. Empty (none chosen, a deleted one, or
    ``ANY_PROFILE`` without any): every message asks for attention."""
    if profile_id == ANY_PROFILE:
        return profiles
    return {profile_id: profiles[profile_id]} if profile_id in profiles else {}


# ================================================================
# Validation
# ================================================================

def validate_profile(data) -> Tuple[Optional[dict], Optional[str]]:
    """
    Check a profile sent by a client and return it cleaned up.

    Returns ``(profile, None)`` on success or ``(None, error)`` with a message
    fit for a 400 response. The id is not part of the check: the caller
    assigns or preserves it.
    """
    if not isinstance(data, dict):
        return None, 'Profile must be an object'

    name = str(data.get('name') or '').strip()
    if not name:
        return None, 'Name is required'
    if len(name) > MAX_NAME_LEN:
        return None, f'Name is too long (max {MAX_NAME_LEN} characters)'

    match = data.get('match') or 'any'
    if match not in MATCH_MODES:
        return None, "Match must be 'any' or 'all'"

    raw_rules = data.get('rules')
    if not isinstance(raw_rules, list) or not raw_rules:
        return None, 'At least one rule is required'
    if len(raw_rules) > MAX_RULES:
        return None, f'Too many rules (max {MAX_RULES})'

    rules = []
    for raw in raw_rules:
        if not isinstance(raw, dict):
            return None, 'Each rule must be an object'
        rtype = raw.get('type')
        if rtype not in RULE_TYPES:
            return None, f'Unknown rule type: {rtype!r}'
        if rtype == 'mention':
            rules.append({'type': 'mention'})
            continue
        value = str(raw.get('value') or '').strip()
        if not value:
            return None, 'Rule text cannot be empty'
        if len(value) > MAX_VALUE_LEN:
            return None, f'Rule text is too long (max {MAX_VALUE_LEN} characters)'
        rules.append({'type': rtype, 'value': value})

    return {'name': name, 'match': match, 'rules': rules}, None


# ================================================================
# The decision
# ================================================================

@dataclass(frozen=True)
class NotifyContext:
    """The shared notification state (audit section 13 answer 3): profile
    definitions, the profile assigned to each channel slot, muted slots."""
    profiles: Dict[str, dict] = field(default_factory=dict)        # id -> profile
    channel_profiles: Dict[int, str] = field(default_factory=dict)  # slot -> profile id or ANY_PROFILE
    muted: FrozenSet[int] = frozenset()


@dataclass(frozen=True)
class Decision:
    attention: str                       # one of ATTENTION
    profile_id: Optional[str] = None     # the (first) profile that passed (attention 'profile')

    @property
    def alerts(self) -> bool:
        return self.attention in ALERTS

    @property
    def counts(self) -> bool:
        return self.attention in COUNTS


def channel_attention(ctx: NotifyContext, channel_idx, sender: str, content: str,
                      own_name: str) -> Decision:
    """The decision for a received channel message on ``channel_idx``."""
    try:
        slot = int(channel_idx)
    except (TypeError, ValueError):
        return Decision(ALL)
    if slot in ctx.muted:
        return Decision(MUTED)
    profiles = profiles_for(ctx.profiles, ctx.channel_profiles.get(slot))
    if not profiles:
        # Also a profile deleted under the channel: count everything (fail
        # open), as the 2.x unread count always has.
        return Decision(ALL)
    for profile_id, profile in profiles.items():
        if profile_matches(profile, sender or '', content or '', own_name or ''):
            return Decision(PROFILE, profile_id)
    return Decision(QUIET)


def evaluate(message: dict, ctx: NotifyContext, own_name: str) -> Decision:
    """The decision for one ``new_message`` payload (channel or dm)."""
    if message.get('is_own'):
        return Decision(OWN)
    if message.get('type') == 'dm':
        # A room post (R18): a muted room is quiet like a muted channel, and
        # so is the backlog a room re-sends right after a login
        if message.get('room'):
            if message.get('room_muted'):
                return Decision(MUTED)
            if message.get('backlog'):
                return Decision(QUIET)
        return Decision(DM)
    return channel_attention(ctx, message.get('channel_idx'), message.get('sender'),
                             message.get('content'), own_name)
