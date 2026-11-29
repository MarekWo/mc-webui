"""Search, status, stats, retention, vacuum and backups.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import logging
import time
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any


from app.storage.backup import is_pre_migrate_backup
from app.storage.connection import ConnectionProvider, open_connection
from app.storage.radio_db.events import DEFAULT_RETENTION_DAYS, EventLog

logger = logging.getLogger(__name__)


class MaintenanceRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def search_messages(self, query: str, limit: int = 50) -> List[Dict]:
        """Search channel and direct messages using FTS5."""
        results = []
        with self._connect() as conn:
            # Search channel messages
            rows = conn.execute(
                """SELECT cm.*, 'channel' AS msg_source
                   FROM channel_messages cm
                   JOIN channel_messages_fts fts ON cm.id = fts.rowid
                   WHERE channel_messages_fts MATCH ?
                   ORDER BY cm.timestamp DESC LIMIT ?""",
                (query, limit)
            ).fetchall()
            results.extend(dict(r) for r in rows)

            # Search direct messages
            rows = conn.execute(
                """SELECT dm.*, 'dm' AS msg_source
                   FROM direct_messages dm
                   JOIN direct_messages_fts fts ON dm.id = fts.rowid
                   WHERE direct_messages_fts MATCH ?
                   ORDER BY dm.timestamp DESC LIMIT ?""",
                (query, limit)
            ).fetchall()
            results.extend(dict(r) for r in rows)

        # Sort combined results by timestamp descending
        results.sort(key=lambda r: r['timestamp'], reverse=True)
        return results[:limit]

    def get_status_summary(self) -> Dict[str, Any]:
        """Message count + newest channel timestamp, for /api/status.

        /api/status is polled by every open tab, so it gets a dedicated query
        instead of reusing get_stats() + get_channel_messages(limit=1):

        - get_stats() counts 11 tables to answer a question about 2. The
          COUNT(*) over echoes alone costs ~200ms on a 20k-row table and its
          result was discarded — and echoes only ever grow.
        - get_channel_messages(limit=1) was a `SELECT *` whose ORDER BY
          timestamp has no usable index (idx_cm_channel_ts leads with
          channel_idx), so it scanned the table through two temp B-trees and
          materialized every column, raw_packet included, to read one field.
          MAX(timestamp) is served straight off that index instead.

        Together with folding both into a single connection this is ~46ms
        where the pair cost ~371ms.
        """
        with self._connect() as conn:
            row = conn.execute(
                """SELECT (SELECT COUNT(*) FROM channel_messages) AS channel_count,
                          (SELECT COUNT(*) FROM direct_messages) AS dm_count,
                          (SELECT MAX(timestamp) FROM channel_messages) AS latest_timestamp"""
            ).fetchone()
            return {
                'message_count': (row['channel_count'] or 0) + (row['dm_count'] or 0),
                'latest_message_timestamp': row['latest_timestamp'],
            }

    def get_stats(self) -> Dict[str, Any]:
        """Get row counts for all tables."""
        tables = ['device', 'contacts', 'channels', 'channel_messages',
                  'direct_messages', 'acks', 'echoes', 'paths',
                  'contact_paths', 'advertisements', 'read_status']
        stats = {}
        with self._connect() as conn:
            for table in tables:
                row = conn.execute(f"SELECT COUNT(*) as cnt FROM {table}").fetchone()
                stats[table] = row['cnt']
            # DB file size
            stats['db_size_bytes'] = self.db_path.stat().st_size if self.db_path.exists() else 0
        return stats

    def cleanup_old_messages(self, days: int, include_dms: bool = False,
                             include_adverts: bool = False,
                             days_dms: Optional[int] = None,
                             days_adverts: Optional[int] = None,
                             include_diagnostics: bool = True,
                             days_diagnostics: Optional[int] = None,
                             days_events: Optional[int] = None) -> dict:
        """Delete old rows from message + diagnostic tables. Returns counts per table.

        - channel_messages, direct_messages, advertisements use unix `timestamp`.
        - echoes, paths, acks use TEXT `received_at` (datetime('now') format).
        Diagnostic tables are joined to messages but are mostly write-heavy
        debug data, so they get a tighter default retention.
        """
        result = {}
        now = datetime.now()

        def _cutoff_unix(d):
            return int((now - timedelta(days=d)).timestamp())

        def _cutoff_text(d):
            return (now - timedelta(days=d)).strftime('%Y-%m-%d %H:%M:%S')

        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM channel_messages WHERE timestamp < ?",
                (_cutoff_unix(days),)
            )
            result['channel_messages'] = cursor.rowcount

            if include_dms:
                dm_days = days_dms if days_dms is not None else days
                cursor = conn.execute(
                    "DELETE FROM direct_messages WHERE timestamp < ?",
                    (_cutoff_unix(dm_days),)
                )
                result['direct_messages'] = cursor.rowcount

            if include_adverts:
                adv_days = days_adverts if days_adverts is not None else days
                cursor = conn.execute(
                    "DELETE FROM advertisements WHERE timestamp < ?",
                    (_cutoff_unix(adv_days),)
                )
                result['advertisements'] = cursor.rowcount

            if include_diagnostics:
                diag_days = days_diagnostics if days_diagnostics is not None else min(days, 30)
                diag_cutoff = _cutoff_text(diag_days)
                cursor = conn.execute(
                    "DELETE FROM echoes WHERE received_at < ?", (diag_cutoff,)
                )
                result['echoes'] = cursor.rowcount
                cursor = conn.execute(
                    "DELETE FROM paths WHERE received_at < ?", (diag_cutoff,)
                )
                result['paths'] = cursor.rowcount
                cursor = conn.execute(
                    "DELETE FROM acks WHERE received_at < ?", (diag_cutoff,)
                )
                result['acks'] = cursor.rowcount
                # Finished DM retries (R11), on the same window as their acks.
                # Not reported in the result: its keys are part of the 2.x API.
                retry_cutoff = _cutoff_unix(diag_days)
                conn.execute(
                    """DELETE FROM dm_ack_codes WHERE dm_id IN (SELECT dm_id FROM dm_retries
                       WHERE state != 'active' AND finished_at < ?)""", (retry_cutoff,))
                conn.execute(
                    "DELETE FROM dm_retries WHERE state != 'active' AND finished_at < ?",
                    (retry_cutoff,))

            # R12: one 'messages.pruned' event says what retention removed (no
            # tombstone per row), and the event log keeps its own window
            # (Marek, 2026-11-28: own setting, 30 days by default).
            log = EventLog(self._provider)
            if any(v for v in result.values()):
                # Cutoffs (unix seconds, R16): a client drops its own copies
                # older than these instead of re-reading every conversation.
                data = {k: v for k, v in result.items() if v}
                data['channel_before'] = _cutoff_unix(days)
                if include_dms:
                    data['dm_before'] = _cutoff_unix(days_dms if days_dms is not None else days)
                log.append(conn, 'messages.pruned', 'retention', 'messages', coalesce=True,
                           data=data)
            event_days = days_events if days_events is not None else DEFAULT_RETENTION_DAYS
            log.prune(conn, int((now - timedelta(days=event_days)).timestamp() * 1000))

        return result

    def vacuum(self) -> dict:
        """Run VACUUM to reclaim space freed by DELETEs.

        VACUUM rewrites the entire database file, so it briefly takes an
        exclusive lock — writers wait, readers continue in WAL mode. Caller
        gets back the size before/after and the duration so it can be
        surfaced to the user.
        """
        size_before = self.db_path.stat().st_size if self.db_path.exists() else 0
        started = time.time()
        conn = open_connection(self.db_path, timeout=30, isolation_level=None)
        try:
            conn.execute("VACUUM")
        finally:
            conn.close()
        elapsed = time.time() - started
        size_after = self.db_path.stat().st_size if self.db_path.exists() else 0
        return {
            'size_before': size_before,
            'size_after': size_after,
            'freed': size_before - size_after,
            'elapsed_seconds': round(elapsed, 2),
        }

    def create_backup(self, backup_dir: Path) -> Path:
        """Create a backup using sqlite3.backup(). Returns backup file path."""
        backup_dir = Path(backup_dir)
        backup_dir.mkdir(parents=True, exist_ok=True)

        date_str = datetime.now().strftime('%Y-%m-%d')
        prefix = self.db_path.stem  # e.g. "mc_9cebbd27"
        backup_path = backup_dir / f"{prefix}.{date_str}.db"

        source = open_connection(self.db_path)
        dest = open_connection(backup_path)
        try:
            source.backup(dest)
            logger.info(f"Backup created: {backup_path}")
        finally:
            dest.close()
            source.close()

        return backup_path

    def list_backups(self, backup_dir: Path) -> List[Dict]:
        """List available backups sorted by date descending."""
        backup_dir = Path(backup_dir)
        if not backup_dir.exists():
            return []

        backups = []
        for f in sorted(backup_dir.glob("*.db"), reverse=True):
            backups.append({
                'filename': f.name,
                'path': str(f),
                'size_bytes': f.stat().st_size,
                'created': datetime.fromtimestamp(f.stat().st_mtime).isoformat()
            })
        return backups

    def cleanup_old_backups(self, backup_dir: Path, retention_days: int) -> int:
        """Remove backups older than retention_days. Returns count removed."""
        backup_dir = Path(backup_dir)
        if not backup_dir.exists():
            return 0

        cutoff = datetime.now() - timedelta(days=retention_days)
        removed = 0
        for f in backup_dir.glob("*.db"):
            if is_pre_migrate_backup(f):
                continue    # kept by count, not age (app/storage/backup.py)
            if datetime.fromtimestamp(f.stat().st_mtime) < cutoff:
                f.unlink()
                removed += 1
                logger.info(f"Removed old backup: {f.name}")
        return removed
