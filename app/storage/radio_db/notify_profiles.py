"""The notification profiles and the channels that use them (G7).

Profiles are one JSON list in ``app_settings``; every change of it is one
writer job: read, edit, write, its events.
"""

import json
import logging
from typing import Callable, Dict, List, Tuple

from app.storage.connection import ConnectionProvider
from app.storage.radio_db.events import EventLog
from app.storage.radio_db.read_status import ReadStatusRepository
from app.storage.radio_db.settings import SettingsRepository

logger = logging.getLogger(__name__)

SETTING_KEY = 'notification_profiles'


class NotifyProfileRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider
        self._settings = SettingsRepository(provider)
        self._read_status = ReadStatusRepository(provider)
        self._events = EventLog(provider)

    def load(self) -> List[Dict]:
        """Every stored profile, in the order they were created."""
        profiles = self._settings.get_setting_json(SETTING_KEY, [])
        if not isinstance(profiles, list):
            logger.warning("notification_profiles setting is not a list; ignoring it")
            return []
        return [p for p in profiles if isinstance(p, dict) and p.get('id')]

    def edit(self, change: Callable[[List[Dict]], List[Dict]]) -> Tuple[List[int], List[str]]:
        """Store ``change(profiles)`` (which may raise: nothing is changed).
        Channels of a profile that is gone then go back to every message:
        ([their slots], [their ids])."""
        with self._provider.transaction() as conn:
            before = self.load()
            after = change([dict(p) for p in before])
            self._settings.set_setting(SETTING_KEY, json.dumps(after, ensure_ascii=False))
            self._events.append(conn, 'setting.changed', 'setting', SETTING_KEY, coalesce=True)
            slots, channels = [], []
            kept = [p['id'] for p in after]
            for gone in [p['id'] for p in before if p['id'] not in kept]:
                cleared, ids = self._clear(conn, gone)
                slots += cleared
                channels += ids
            return slots, channels

    def clear_channels(self, profile_id: str) -> List[int]:
        """Detach a profile from every channel; the slots that had it."""
        with self._provider.transaction() as conn:
            return self._clear(conn, profile_id)[0]

    def _clear(self, conn, profile_id: str) -> Tuple[List[int], List[str]]:
        slots = self._read_status.clear_channel_notify_profile(profile_id)
        ids = []
        for slot in slots:
            row = conn.execute("SELECT channel_id FROM channels WHERE idx = ?",
                               (slot,)).fetchone()
            if row and row[0] and row[0] not in ids:
                ids.append(row[0])
                self._events.append(conn, 'channel.prefs_changed', 'channel', row[0],
                                    coalesce=True)
        return slots, ids
