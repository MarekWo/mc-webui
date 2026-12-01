"""Changing the notification profiles (docs/v3/api-v1-gaps.md G7). Flask-free.

Every change reads, checks and writes the list in one writer job, so two
changes at once cannot lose each other. The 2.x routes and /api/v1 use it; the
rules themselves are in app/domain/notify_rules.py.
"""

import logging
import secrets
from typing import Callable, Dict, List, Optional

from app.domain.notify_rules import validate_profile
from app.services.sends import DatabaseSwapped, Expected, RadioChanged, in_database

logger = logging.getLogger(__name__)

MAX_PROFILES = 50


class ProfileNotFound(LookupError):
    pass


class ProfileExists(Exception):
    """Another profile has that name."""


class TooManyProfiles(Exception):
    """The server keeps no more of them."""


def new_profile_id(existing: List[dict]) -> str:
    taken = [p.get('id') for p in existing]
    while True:
        candidate = secrets.token_hex(4)
        if candidate not in taken:
            return candidate


def _check_name(profiles: List[dict], name: str, except_id: Optional[str] = None) -> None:
    wanted = name.casefold()
    if any(p.get('id') != except_id and str(p.get('name', '')).casefold() == wanted
           for p in profiles):
        raise ProfileExists(f'Profile "{name}" already exists')


class ProfilesService:

    def __init__(self, db: Callable):
        self._db = db           # callable -> Database

    def _edit(self, change: Callable, expect: Optional[Expected]):
        db = self._db()
        if expect is None:
            return db.edit_notification_profiles(change)
        try:
            return in_database(db, expect.db_path, db.edit_notification_profiles, change)
        except DatabaseSwapped:
            raise RadioChanged('the radio changed meanwhile: nothing was changed') from None

    def create(self, data, limit: Optional[int] = None,
               expect: Optional[Expected] = None) -> Dict:
        """The new profile, the last in the list. ValueError, ProfileExists,
        TooManyProfiles (with ``limit`` of them there already)."""
        clean, err = validate_profile(data)
        if err:
            raise ValueError(err)
        made: Dict = {}

        def change(profiles):
            _check_name(profiles, clean['name'])
            if limit is not None and len(profiles) >= limit:
                raise TooManyProfiles(f'at most {limit} profiles')
            made.update(id=new_profile_id(profiles), **clean)
            return profiles + [made]
        self._edit(change, expect)
        return made

    def update(self, profile_id: str, data, expect: Optional[Expected] = None) -> Dict:
        """Replace name, match and rules; it keeps its place."""
        clean, err = validate_profile(data)
        made: Dict = {}

        def change(profiles):
            at = next((i for i, p in enumerate(profiles) if p.get('id') == profile_id), None)
            if at is None:
                raise ProfileNotFound('Profile not found')
            if err:
                raise ValueError(err)
            _check_name(profiles, clean['name'], except_id=profile_id)
            made.update(id=profile_id, **clean)
            profiles[at] = made
            return profiles
        self._edit(change, expect)
        return made

    def delete(self, profile_id: str, expect: Optional[Expected] = None) -> Dict:
        """{'slots', 'channels'}: those that used it, on every message now."""
        def change(profiles):
            kept = [p for p in profiles if p.get('id') != profile_id]
            if len(kept) == len(profiles):
                raise ProfileNotFound('Profile not found')
            return kept
        slots, channels = self._edit(change, expect)
        return {'slots': slots, 'channels': channels}
