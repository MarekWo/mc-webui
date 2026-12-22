"""Which contacts a cleanup picks, which it never touches (T30). Pure.

One set of rules for /api/v1, the web page and the nightly job. Everything a
rule needs is in ``Facts``, read in one go by the contact repository.

A missing date, position or name never makes a contact match: "not heard for
N days" needs to know when it was heard, "farther than" where it is.
"""
import math
from dataclasses import dataclass, field
from typing import Dict, FrozenSet, List, Optional, Tuple

SCOPES = ('device', 'cache', 'all')
ALL_TYPES = (1, 2, 3, 4)
DAY = 86400
EARTH_KM = 6371.0
# Contacts whose key starts with a hop of a saved path; chats never forward
FORWARDING_TYPES = (2, 3)

# The filters in the order of an answer's ``reasons``
FILTERS = ('name_contains', 'name_excludes', 'types', 'not_heard_days', 'farther_than_km',
           'no_position', 'heard_one_day', 'same_name')
# Why a contact that matched is kept back
HOLDS = ('protected', 'favourite', 'direct_messages', 'own_paths', 'my_repeater', 'saved_path',
         'room', 'blocked')

Position = Tuple[float, float]


@dataclass(frozen=True)
class Filters:
    """What must hold for a contact to match: all of it (AND)."""
    name_contains: str = ''
    name_excludes: str = ''
    types: Tuple[int, ...] = ()
    not_heard_days: int = 0
    farther_than_km: float = 0
    no_position: bool = False
    heard_one_day: bool = False
    same_name: bool = False
    # Only for a nightly job saved by 2.x, never from a client: the last
    # advert (clock of the sender) must be as old too (see migrate_settings)
    advert_days: int = 0

    def active(self) -> List[str]:
        return [name for name in FILTERS if getattr(self, name)]

    def selects(self) -> bool:
        """False: nothing narrows the choice (all four types do not)."""
        return any(name != 'types' or set(self.types) != set(ALL_TYPES) for name in self.active())

    def public(self) -> dict:
        """The filters that are on, as a client sends them."""
        return {name: list(self.types) if name == 'types' else getattr(self, name)
                for name in self.active()}


@dataclass
class Node:
    """A contact as the rules see it. Times: unix seconds of the server, None
    when not known; ``last_advert``: the clock of the sender."""
    public_key: str
    name: str = ''
    type: int = 0
    on_device: bool = False
    first_seen: Optional[int] = None
    last_seen: Optional[int] = None
    last_advert: Optional[int] = None
    one_day: bool = False               # first and last heard on one day, now over
    position: Optional[Position] = None
    protected: bool = False
    favourite: bool = False             # its flag; kept while only cached here


@dataclass
class Facts:
    now: int = 0                        # the clock that wrote the dates
    nodes: List[Node] = field(default_factory=list)
    with_messages: FrozenSet[str] = frozenset()
    with_paths: FrozenSet[str] = frozenset()        # that have saved paths of their own
    my_repeaters: FrozenSet[str] = frozenset()
    rooms: FrozenSet[str] = frozenset()
    blocked: FrozenSet[str] = frozenset()
    ignored: FrozenSet[str] = frozenset()
    hops: FrozenSet[str] = frozenset()  # key prefixes in the saved contact paths


@dataclass
class Match:
    node: Node
    distance_km: Optional[float] = None
    newer: Optional[Node] = None


@dataclass
class Selection:
    matches: List[Match]
    kept_back: int                      # contacts
    kept_reasons: Dict[str, int]        # a contact may count under several


def distance_km(a: Position, b: Position) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = (math.sin((lat2 - lat1) / 2) ** 2
         + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2)
    return 2 * EARTH_KM * math.asin(math.sqrt(min(1.0, h)))


def hops_of(paths) -> FrozenSet[str]:
    """The key prefixes in saved paths, given as (hex, bytes per hop)."""
    out = set()
    for path, size in paths:
        width = 2 * int(size or 1)
        path = (path or '').lower()
        out.update(path[i:i + width] for i in range(0, len(path) - width + 1, width))
    return frozenset(out)


def holds(node: Node, facts: Facts) -> List[str]:
    """Why this contact is never deleted by a cleanup; [] when it may be."""
    key, out = node.public_key, []
    if node.protected:
        out.append('protected')
    if node.favourite:
        out.append('favourite')
    if key in facts.with_messages:
        out.append('direct_messages')
    if key in facts.with_paths:
        out.append('own_paths')
    if key in facts.my_repeaters:
        out.append('my_repeater')
    if node.type in FORWARDING_TYPES and any(key[:n] in facts.hops for n in (2, 4, 6)):
        out.append('saved_path')
    if key in facts.rooms:
        out.append('room')
    if key in facts.blocked:            # forgetting it would unblock it
        out.append('blocked')
    return out


def in_scope(node: Node, scope: str) -> bool:
    return scope == 'all' or node.on_device == (scope == 'device')


def _silent(stamp: Optional[int], now: float, days: int) -> bool:
    return stamp is not None and now - stamp > days * DAY


def select(facts: Facts, scope: str, filters: Filters, now: float,
           own: Optional[Position] = None) -> Selection:
    """The contacts a cleanup would delete, the longest silent first."""
    if scope not in SCOPES or not filters.selects():
        raise ValueError('a cleanup needs a scope and a filter')
    if filters.farther_than_km and own is None:
        raise ValueError('a distance needs the own position')
    contains, excludes = filters.name_contains.casefold(), filters.name_excludes.casefold()
    newest = _newest_by_name(facts.nodes) if filters.same_name else {}
    matches, kept, reasons = [], 0, dict.fromkeys(HOLDS, 0)
    for node in facts.nodes:
        name = node.name.casefold()
        if (not in_scope(node, scope)
                or (filters.types and node.type not in filters.types)
                or (contains and contains not in name)
                or (excludes and excludes in name)
                or (filters.not_heard_days
                    and not _silent(node.last_seen, now, filters.not_heard_days))
                or (filters.advert_days and node.last_advert
                    and not _silent(node.last_advert, now, filters.advert_days))
                or (filters.no_position and node.position is not None)
                or (filters.heard_one_day and not node.one_day)):
            continue
        away = distance_km(own, node.position) if own and node.position else None
        if filters.farther_than_km and (away is None or away <= filters.farther_than_km):
            continue
        newer = None
        if filters.same_name:
            newer = newest.get(node.name.strip())
            if newer is None or node.last_seen is None or newer.last_seen <= node.last_seen:
                continue
        why = holds(node, facts)
        if why:
            kept += 1
            for reason in why:
                reasons[reason] += 1
            continue
        matches.append(Match(node, away, newer))
    matches.sort(key=lambda m: (m.node.last_seen or 0, m.node.public_key))
    return Selection(matches, kept, reasons)


def _newest_by_name(nodes) -> Dict[str, Node]:
    out: Dict[str, Node] = {}
    for node in nodes:
        name = node.name.strip()
        if name and node.last_seen is not None and (
                name not in out or node.last_seen > out[name].last_seen):
            out[name] = node
    return out


# -- the nightly job ----------------------------------------------------------------

DEFAULT_HOUR = 1


def default_settings() -> dict:
    return {'enabled': False, 'hour': DEFAULT_HOUR, 'scope': 'device',
            'filters': {'types': list(ALL_TYPES), 'not_heard_days': 30}, 'paused': False}


def migrate_settings(old: dict) -> dict:
    """The nightly job as 2.x saved it ({types, date_field, days, name_filter}),
    in today's form. It must never delete a contact the old one would have kept:

    - ``last_advert`` with days: goes on by ``last_seen``, and asks for the old
      condition too (``advert_days``) until the filters are saved again. The
      sender's clock may run ahead, so either date alone picks other contacts;
    - ``lastmod``: that job failed every night and deleted nothing, so it is
      switched off (``paused``) until the owner looks at its filters;
    - without days, or without a type: switched off as well.
    """
    out = default_settings()
    days, types = _count(old.get('days', 30)), old.get('types', list(ALL_TYPES))
    types = [t for t in types if t in ALL_TYPES] if isinstance(types, list) else []
    enabled = old.get('enabled') is True
    sound = bool(days and types) and old.get('date_field', 'last_advert') == 'last_advert'
    filters = {'types': types or list(ALL_TYPES), 'not_heard_days': days or 30}
    if isinstance(old.get('name_filter'), str) and old['name_filter'].strip():
        filters['name_contains'] = old['name_filter'].strip()
    hour = old.get('hour')
    out.update(enabled=enabled and sound, paused=enabled and not sound, filters=filters,
               hour=hour if _count(hour) == hour and hour <= 23 else DEFAULT_HOUR)
    if sound:
        out['advert_days'] = days
    return out


def _count(value) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0
