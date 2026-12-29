"""Read markers, mute, favourites, notification profiles.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import logging
from typing import Optional, List, Dict


from app.storage.connection import ConnectionProvider

logger = logging.getLogger(__name__)


class ReadStatusRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def mark_read(self, key: str, timestamp: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO read_status (key, last_seen_ts)
                   VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                       last_seen_ts = MAX(read_status.last_seen_ts, excluded.last_seen_ts),
                       updated_at = datetime('now')""",
                (key, timestamp)
            )

    def get_read_status(self) -> Dict[str, Dict]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM read_status").fetchall()
            return {r['key']: dict(r) for r in rows}

    def set_channel_notify(self, channel_idx: int, muted: bool,
                           profile_id: Optional[str] = None) -> None:
        """
        Set how a channel asks for attention: muted, every message, or only
        messages passing a notification profile (its id, or ANY_PROFILE of
        app/domain/notify_rules.py). The three are one state, so
        both columns are always written together — a mute never leaves a
        profile behind to resurface on unmute.
        """
        key = f"chan_{channel_idx}"
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO read_status (key, is_muted, notify_profile)
                   VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                       is_muted = excluded.is_muted,
                       notify_profile = excluded.notify_profile,
                       updated_at = datetime('now')""",
                (key, 1 if muted else 0, profile_id if (profile_id and not muted) else None)
            )

    def set_channel_muted(self, channel_idx: int, muted: bool) -> None:
        self.set_channel_notify(channel_idx, muted, None)

    def get_muted_channels(self) -> List[int]:
        """Get list of muted channel indices."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key FROM read_status WHERE is_muted = 1 AND key LIKE 'chan_%'"
            ).fetchall()
            return [int(r['key'][5:]) for r in rows]

    def get_channel_notify_profiles(self) -> Dict[int, str]:
        """Channels in profile mode: {channel_idx: profile_id or ANY_PROFILE}."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT key, notify_profile FROM read_status
                   WHERE notify_profile IS NOT NULL AND notify_profile != ''
                     AND key LIKE 'chan_%'"""
            ).fetchall()
            return {int(r['key'][5:]): r['notify_profile'] for r in rows}

    def clear_channel_notify_profile(self, profile_id: str) -> List[int]:
        """
        Detach a profile from every channel using it (they fall back to every
        message). Returns the indices that were affected.
        """
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key FROM read_status WHERE notify_profile = ? AND key LIKE 'chan_%'",
                (profile_id,)
            ).fetchall()
            conn.execute(
                """UPDATE read_status SET notify_profile = NULL, updated_at = datetime('now')
                   WHERE notify_profile = ?""",
                (profile_id,)
            )
            return [int(r['key'][5:]) for r in rows]

    def set_channel_favorite(self, channel_idx: int, favorite: bool) -> None:
        key = f"chan_{channel_idx}"
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO read_status (key, is_favorite)
                   VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                       is_favorite = excluded.is_favorite,
                       updated_at = datetime('now')""",
                (key, 1 if favorite else 0)
            )

    def get_favorite_channels(self) -> List[int]:
        """Get list of favorite channel indices."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key FROM read_status WHERE is_favorite = 1 AND key LIKE 'chan_%'"
            ).fetchall()
            return [int(r['key'][5:]) for r in rows]
