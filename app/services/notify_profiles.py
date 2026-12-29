"""Changing the notification profiles (docs/v3/api-v1-gaps.md G7). Flask-free.

Every change reads, checks and writes the list in one writer job, so two
changes at once cannot lose each other. The 2.x routes and /api/v1 use it; the
rules themselves are in app/domain/notify_rules.py.
"""

import logging
import secrets
from typing import Callable, Dict, List, Optional

from app.domain.notify_rules import ANY_PROFILE, validate_profile
from app.services.sends import DatabaseSwapped, Expected, RadioChanged, db_path, in_database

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
        """{'slots', 'channels'}: those that used it, on every message now.
        A channel on any of the profiles (ANY_PROFILE) keeps that."""
        def change(profiles):
            kept = [p for p in profiles if p.get('id') != profile_id]
            if len(kept) == len(profiles):
                raise ProfileNotFound('Profile not found')
            return kept
        slots, channels = self._edit(change, expect)
        return {'slots': slots, 'channels': channels}

    def change_channel(self, channel_id: str, changes: Dict,
                       expect: Optional[Expected] = None) -> None:
        """Any of ``muted``, ``favorite``, ``notify_profile`` (an id, ANY_PROFILE
        or None: none) and ``region`` of a channel. Read, checked and written in one writer job: a
        profile deleted meanwhile does not come back, and any bad value changes
        nothing. LookupError, ValueError, RadioChanged."""
        db = self._db()

        def job():
            rows = db.channel_summaries(channel_id)
            if not rows:
                raise LookupError(f'No channel {channel_id[:80]}')
            row, slot = rows[0], int(rows[0]['idx'])
            known = [ANY_PROFILE] + [p['id'] for p in db.get_notification_profiles()]
            profile = changes.get('notify_profile')
            if profile is not None and profile not in known:
                raise ValueError('notify_profile must be the id of an existing profile, '
                                 f'"{ANY_PROFILE}" for any of them, or null')
            if 'region' in changes:
                db.set_channel_region(channel_id, changes['region'])    # an unknown one raises
            if 'muted' in changes or 'notify_profile' in changes:
                if 'notify_profile' not in changes and row.get('notify_profile') in known:
                    profile = row['notify_profile']
                # Choosing a profile unmutes, as in the web UI
                chosen = changes.get('notify_profile') is not None
                muted = changes.get('muted', False if chosen else bool(row.get('muted')))
                db.set_channel_notify(slot, muted, None if muted else profile)
            if 'favorite' in changes:
                db.set_channel_favorite(slot, changes['favorite'])
        try:
            in_database(db, db_path(db) if expect is None else expect.db_path, job)
        except DatabaseSwapped:
            raise RadioChanged('the radio changed meanwhile: nothing was changed') from None
