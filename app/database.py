"""
SQLite database for mc-webui v2.

Synchronous wrapper with WAL mode. Thread-safe via connection-per-call pattern.
"""

import json
import logging
import time
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any

from app.storage.backup import is_pre_migrate_backup
from app.storage.connection import ConnectionProvider, open_connection
from app.storage.radio_db.contact_paths import ContactPathRepository
from app.storage.radio_db.contacts import ContactRepository
from app.storage.radio_db.read_status import ReadStatusRepository
from app.storage.radio_db.repeaters import RepeaterRepository
from app.storage.radio_db.observer_brokers import ObserverBrokerRepository
from app.storage.radio_db.analyzers import AnalyzerRepository
from app.storage.radio_db.regions import RegionRepository
from app.storage.radio_db.channels import ChannelRepository
from app.storage.radio_db.settings import SettingsRepository
from app.storage.radio_db.device import DeviceRepository
from app.storage.migrations.runner import discover, migrate

logger = logging.getLogger(__name__)

SCHEMA_FILE = Path(__file__).parent / 'storage' / 'migrations' / 'radio' / '0001_baseline.sql'
RADIO_MIGRATIONS = discover('app.storage.migrations.radio')


class Database:
    """SQLite database with WAL mode for mc-webui v2."""

    def __init__(self, db_path: Path, backup_dir: Optional[Path] = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Where a backup goes before a schema upgrade (create_app passes the
        # same MC_CONFIG_DIR/backups as the nightly backups).
        self.backup_dir = Path(backup_dir) if backup_dir else self.db_path.parent / 'backups'
        # Follows self.db_path, which main.py re-points at device connect.
        self._provider = ConnectionProvider(lambda: self.db_path)
        self.contact_path_repo = ContactPathRepository(self._provider)
        self.contact_repo = ContactRepository(self._provider)
        self.read_status_repo = ReadStatusRepository(self._provider)
        self.repeater_repo = RepeaterRepository(self._provider)
        self.observer_broker_repo = ObserverBrokerRepository(self._provider)
        self.analyzer_repo = AnalyzerRepository(self._provider)
        self.region_repo = RegionRepository(self._provider)
        self.channel_repo = ChannelRepository(self._provider)
        self.settings_repo = SettingsRepository(self._provider)
        self.device_repo = DeviceRepository(self._provider)
        self._init_db()

    def _init_db(self):
        """Create or upgrade the schema (app/storage/migrations/radio) and enable WAL."""
        result = migrate(self.db_path, RADIO_MIGRATIONS, backup_dir=self.backup_dir)
        self.schema_version = result.to_version
        logger.info(f"Database initialized: {self.db_path}")

    def _connect(self):
        """Yield a connection with auto-commit/rollback (one transaction)."""
        return self._provider.transaction()

    # ================================================================
    # Device
    # ================================================================

    def set_device_info(self, *args, **kwargs):
        return self.device_repo.set_device_info(*args, **kwargs)

    def get_device_info(self, *args, **kwargs):
        return self.device_repo.get_device_info(*args, **kwargs)

    def get_public_key(self, *args, **kwargs):
        return self.device_repo.get_public_key(*args, **kwargs)

    # ================================================================
    # Contacts
    # ================================================================

    def upsert_contact(self, *args, **kwargs):
        return self.contact_repo.upsert_contact(*args, **kwargs)

    def get_contacts(self, *args, **kwargs):
        return self.contact_repo.get_contacts(*args, **kwargs)

    def get_contact(self, *args, **kwargs):
        return self.contact_repo.get_contact(*args, **kwargs)

    def get_contact_by_prefix(self, *args, **kwargs):
        return self.contact_repo.get_contact_by_prefix(*args, **kwargs)

    def get_contact_by_name(self, *args, **kwargs):
        return self.contact_repo.get_contact_by_name(*args, **kwargs)

    def delete_contact(self, *args, **kwargs):
        return self.contact_repo.delete_contact(*args, **kwargs)

    def hard_delete_contact(self, *args, **kwargs):
        return self.contact_repo.hard_delete_contact(*args, **kwargs)

    def downgrade_stale_device_contacts(self, *args, **kwargs):
        return self.contact_repo.downgrade_stale_device_contacts(*args, **kwargs)

    def set_contact_protected(self, *args, **kwargs):
        return self.contact_repo.set_contact_protected(*args, **kwargs)

    # ================================================================
    # Ignored / Blocked Contacts
    # ================================================================

    def set_contact_ignored(self, *args, **kwargs):
        return self.contact_repo.set_contact_ignored(*args, **kwargs)

    def set_contact_blocked(self, *args, **kwargs):
        return self.contact_repo.set_contact_blocked(*args, **kwargs)

    def is_contact_ignored(self, *args, **kwargs):
        return self.contact_repo.is_contact_ignored(*args, **kwargs)

    def is_contact_blocked(self, *args, **kwargs):
        return self.contact_repo.is_contact_blocked(*args, **kwargs)

    def get_ignored_keys(self, *args, **kwargs):
        return self.contact_repo.get_ignored_keys(*args, **kwargs)

    def get_blocked_keys(self, *args, **kwargs):
        return self.contact_repo.get_blocked_keys(*args, **kwargs)

    def set_name_blocked(self, *args, **kwargs):
        return self.contact_repo.set_name_blocked(*args, **kwargs)

    def get_blocked_names_list(self, *args, **kwargs):
        return self.contact_repo.get_blocked_names_list(*args, **kwargs)

    def get_blocked_contact_names(self, *args, **kwargs):
        return self.contact_repo.get_blocked_contact_names(*args, **kwargs)

    # ================================================================
    # Protected Contacts (DB-backed)
    # ================================================================

    def get_protected_keys(self, *args, **kwargs):
        return self.contact_repo.get_protected_keys(*args, **kwargs)

    # ================================================================
    # App Settings (key-value store)
    # ================================================================

    def get_setting(self, *args, **kwargs):
        return self.settings_repo.get_setting(*args, **kwargs)

    def set_setting(self, *args, **kwargs):
        return self.settings_repo.set_setting(*args, **kwargs)

    def get_setting_json(self, *args, **kwargs):
        return self.settings_repo.get_setting_json(*args, **kwargs)

    def set_setting_json(self, *args, **kwargs):
        return self.settings_repo.set_setting_json(*args, **kwargs)

    def migrate_protected_contacts_from_file(self, settings_path) -> int:
        """One-time migration: import protected_contacts from .webui_settings.json into DB.

        Returns number of contacts marked as protected.
        """
        import json
        from pathlib import Path
        settings_path = Path(settings_path)
        if not settings_path.exists():
            return 0

        try:
            with open(settings_path, 'r', encoding='utf-8') as f:
                settings = json.load(f)
            protected = settings.get('protected_contacts', [])
            if not protected:
                return 0

            count = 0
            with self._connect() as conn:
                for pk in protected:
                    pk = pk.lower()
                    cursor = conn.execute(
                        "UPDATE contacts SET is_protected = 1, lastmod = datetime('now') WHERE public_key = ?",
                        (pk,)
                    )
                    if cursor.rowcount > 0:
                        count += 1
                    else:
                        # Contact not in DB yet - insert minimal record
                        conn.execute(
                            """INSERT OR IGNORE INTO contacts (public_key, name, is_protected, source)
                               VALUES (?, '', 1, 'advert')""",
                            (pk,)
                        )
                        count += 1

            logger.info(f"Migrated {count} protected contacts from settings file to DB")
            return count
        except Exception as e:
            logger.error(f"Failed to migrate protected contacts: {e}")
            return 0

    def migrate_settings_from_file(self, settings_path) -> bool:
        """One-time migration: import cleanup/retention/manual_add settings from .webui_settings.json.

        Returns True if migration was performed.
        """
        import json
        from pathlib import Path
        settings_path = Path(settings_path)
        if not settings_path.exists():
            return False

        try:
            with open(settings_path, 'r', encoding='utf-8') as f:
                settings = json.load(f)

            migrated = False

            if 'cleanup_settings' in settings:
                self.set_setting_json('cleanup_settings', settings['cleanup_settings'])
                migrated = True

            if 'retention_settings' in settings:
                self.set_setting_json('retention_settings', settings['retention_settings'])
                migrated = True

            if 'manual_add_contacts' in settings:
                self.set_setting_json('manual_add_contacts', settings['manual_add_contacts'])
                migrated = True

            if migrated:
                logger.info("Migrated app settings from .webui_settings.json to DB")
            return migrated
        except Exception as e:
            logger.error(f"Failed to migrate settings: {e}")
            return False

    # ================================================================
    # Channels
    # ================================================================

    def upsert_channel(self, *args, **kwargs):
        return self.channel_repo.upsert_channel(*args, **kwargs)

    def get_channels(self, *args, **kwargs):
        return self.channel_repo.get_channels(*args, **kwargs)

    def delete_channel(self, *args, **kwargs):
        return self.channel_repo.delete_channel(*args, **kwargs)

    # ================================================================
    # Regions (MeshCore flood scopes)
    # ================================================================

    def create_region(self, *args, **kwargs):
        return self.region_repo.create_region(*args, **kwargs)

    def list_regions(self, *args, **kwargs):
        return self.region_repo.list_regions(*args, **kwargs)

    def get_region(self, *args, **kwargs):
        return self.region_repo.get_region(*args, **kwargs)

    def get_region_by_name(self, *args, **kwargs):
        return self.region_repo.get_region_by_name(*args, **kwargs)

    def delete_region(self, *args, **kwargs):
        return self.region_repo.delete_region(*args, **kwargs)

    def set_default_region(self, *args, **kwargs):
        return self.region_repo.set_default_region(*args, **kwargs)

    def get_default_region(self, *args, **kwargs):
        return self.region_repo.get_default_region(*args, **kwargs)

    # ================================================================
    # Analyzers (user-configured MeshCore Analyzer services)
    # ================================================================

    LETSMESH_ANALYZER_URL_TEMPLATE = 'https://analyzer.letsmesh.net/packets?packet_hash={packetHash}'
    LETSMESH_ANALYZER_NAME = 'Letsmesh Analyzer'
    _LETSMESH_SEED_FLAG = 'analyzer_letsmesh_seeded'

    def seed_default_analyzers(self) -> None:
        """Seed the Letsmesh Analyzer row on first startup after this feature was added.

        Uses an app_settings flag so the seed happens exactly once per installation.
        If the user later renames, disables or deletes the row, we won't re-create it.
        """
        if self.get_setting(self._LETSMESH_SEED_FLAG) is not None:
            return
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO analyzers (name, url_template) VALUES (?, ?)",
                (self.LETSMESH_ANALYZER_NAME, self.LETSMESH_ANALYZER_URL_TEMPLATE)
            )
        self.set_setting(self._LETSMESH_SEED_FLAG, '1')

    def create_analyzer(self, *args, **kwargs):
        return self.analyzer_repo.create_analyzer(*args, **kwargs)

    def list_analyzers(self, *args, **kwargs):
        return self.analyzer_repo.list_analyzers(*args, **kwargs)

    def get_analyzer(self, *args, **kwargs):
        return self.analyzer_repo.get_analyzer(*args, **kwargs)

    def update_analyzer(self, *args, **kwargs):
        return self.analyzer_repo.update_analyzer(*args, **kwargs)

    def delete_analyzer(self, *args, **kwargs):
        return self.analyzer_repo.delete_analyzer(*args, **kwargs)

    def set_default_analyzer(self, *args, **kwargs):
        return self.analyzer_repo.set_default_analyzer(*args, **kwargs)

    # ================================================================
    # Observer brokers (MQTT targets for packet capture publishing)
    # ================================================================

    def create_observer_broker(self, *args, **kwargs):
        return self.observer_broker_repo.create_observer_broker(*args, **kwargs)

    def list_observer_brokers(self, *args, **kwargs):
        return self.observer_broker_repo.list_observer_brokers(*args, **kwargs)

    def get_observer_broker(self, *args, **kwargs):
        return self.observer_broker_repo.get_observer_broker(*args, **kwargs)

    def update_observer_broker(self, *args, **kwargs):
        return self.observer_broker_repo.update_observer_broker(*args, **kwargs)

    def delete_observer_broker(self, *args, **kwargs):
        return self.observer_broker_repo.delete_observer_broker(*args, **kwargs)

    # ================================================================
    # My Repeaters (saved repeater logins for the admin panel)
    # ================================================================

    def get_repeaters(self, *args, **kwargs):
        return self.repeater_repo.get_repeaters(*args, **kwargs)

    def get_repeater(self, *args, **kwargs):
        return self.repeater_repo.get_repeater(*args, **kwargs)

    def add_repeater(self, *args, **kwargs):
        return self.repeater_repo.add_repeater(*args, **kwargs)

    def set_repeater_password(self, *args, **kwargs):
        return self.repeater_repo.set_repeater_password(*args, **kwargs)

    def update_repeater_login(self, *args, **kwargs):
        return self.repeater_repo.update_repeater_login(*args, **kwargs)

    def delete_repeater(self, *args, **kwargs):
        return self.repeater_repo.delete_repeater(*args, **kwargs)

    def set_channel_scope(self, *args, **kwargs):
        return self.region_repo.set_channel_scope(*args, **kwargs)

    def get_channel_scope(self, *args, **kwargs):
        return self.region_repo.get_channel_scope(*args, **kwargs)

    def get_all_channel_scopes(self, *args, **kwargs):
        return self.region_repo.get_all_channel_scopes(*args, **kwargs)

    # ================================================================
    # Channel Messages
    # ================================================================

    def insert_channel_message(self, channel_idx: int, sender: str, content: str,
                                timestamp: int, **kwargs) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO channel_messages
                   (channel_idx, sender, content, timestamp, sender_timestamp,
                    is_own, txt_type, snr, path_len, pkt_payload, raw_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (channel_idx, sender, content, timestamp,
                 kwargs.get('sender_timestamp'),
                 1 if kwargs.get('is_own') else 0,
                 kwargs.get('txt_type', 0),
                 kwargs.get('snr'),
                 kwargs.get('path_len'),
                 kwargs.get('pkt_payload'),
                 kwargs.get('raw_json'))
            )
            return cursor.lastrowid

    def get_channel_message_by_id(self, msg_id: int) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM channel_messages WHERE id = ?", (msg_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_channel_messages_by_ids(self, msg_ids: List[int]) -> Dict[int, Dict]:
        """Batch-fetch channel messages by id with chunked IN queries.

        Returns {msg_id: row dict}; ids with no row are simply absent.
        Chunked at 500 to stay under SQLite's host-parameter limit."""
        result: Dict[int, Dict] = {}
        if not msg_ids:
            return result
        with self._connect() as conn:
            for i in range(0, len(msg_ids), 500):
                chunk = msg_ids[i:i + 500]
                placeholders = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"SELECT * FROM channel_messages WHERE id IN ({placeholders})",
                    chunk
                ).fetchall()
                for r in rows:
                    result[r['id']] = dict(r)
        return result

    def get_channel_messages(self, channel_idx: int = None, limit: int = 50,
                              offset: int = 0, days: int = None) -> List[Dict]:
        with self._connect() as conn:
            conditions = []
            params: list = []

            if channel_idx is not None:
                conditions.append("channel_idx = ?")
                params.append(channel_idx)

            if days is not None and days > 0:
                cutoff = int((datetime.now() - timedelta(days=days)).timestamp())
                conditions.append("timestamp >= ?")
                params.append(cutoff)

            where = (" WHERE " + " AND ".join(conditions)) if conditions else ""

            if limit and limit > 0:
                query = f"""SELECT * FROM (
                    SELECT * FROM channel_messages{where}
                    ORDER BY timestamp DESC LIMIT ? OFFSET ?
                ) ORDER BY timestamp ASC"""
                params.extend([limit, offset])
            else:
                query = f"SELECT * FROM channel_messages{where} ORDER BY timestamp ASC"

            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def get_message_dates(self) -> List[Dict]:
        """Get distinct dates that have channel messages, with counts.
        Returns list of {'date': 'YYYY-MM-DD', 'message_count': N}, newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT date(timestamp, 'unixepoch', 'localtime') as date,
                          COUNT(*) as message_count
                   FROM channel_messages
                   WHERE timestamp > 0
                   GROUP BY date
                   ORDER BY date DESC"""
            ).fetchall()
            return [dict(r) for r in rows]

    def get_channel_messages_by_date(self, date_str: str,
                                      channel_idx: int = None) -> List[Dict]:
        """Get channel messages for a specific date (YYYY-MM-DD)."""
        with self._connect() as conn:
            conditions = ["date(timestamp, 'unixepoch', 'localtime') = ?"]
            params: list = [date_str]

            if channel_idx is not None:
                conditions.append("channel_idx = ?")
                params.append(channel_idx)

            where = " WHERE " + " AND ".join(conditions)
            query = f"SELECT * FROM channel_messages{where} ORDER BY timestamp ASC"
            rows = conn.execute(query, params).fetchall()
            return [dict(r) for r in rows]

    def delete_channel_messages(self, channel_idx: int) -> int:
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM channel_messages WHERE channel_idx = ?",
                (channel_idx,)
            )
            return cursor.rowcount

    # ================================================================
    # Direct Messages
    # ================================================================

    def insert_direct_message(self, contact_pubkey: str, direction: str,
                               content: str, timestamp: int, **kwargs) -> int:
        if contact_pubkey:
            contact_pubkey = contact_pubkey.lower()
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO direct_messages
                   (contact_pubkey, direction, content, timestamp, sender_timestamp,
                    txt_type, snr, path_len, expected_ack, pkt_payload, signature, raw_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (contact_pubkey, direction, content, timestamp,
                 kwargs.get('sender_timestamp'),
                 kwargs.get('txt_type', 0),
                 kwargs.get('snr'),
                 kwargs.get('path_len'),
                 kwargs.get('expected_ack'),
                 kwargs.get('pkt_payload'),
                 kwargs.get('signature'),
                 kwargs.get('raw_json'))
            )
            return cursor.lastrowid

    def get_dm_messages(self, contact_pubkey: str, limit: int = 50,
                         offset: int = 0) -> List[Dict]:
        contact_pubkey = contact_pubkey.lower()
        with self._connect() as conn:
            # Support both full key and prefix matching
            if len(contact_pubkey) < 64:
                condition = "contact_pubkey LIKE ?"
                param = contact_pubkey + '%'
            else:
                condition = "contact_pubkey = ?"
                param = contact_pubkey
            rows = conn.execute(
                f"""SELECT * FROM (
                    SELECT * FROM direct_messages
                    WHERE {condition}
                    ORDER BY timestamp DESC LIMIT ? OFFSET ?
                ) ORDER BY timestamp ASC""",
                (param, limit, offset)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_dm_conversations(self) -> List[Dict]:
        """Get list of DM conversations with last message info."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT
                    dm.contact_pubkey,
                    COALESCE(c.name, dm.contact_pubkey) AS display_name,
                    COUNT(*) AS message_count,
                    MAX(dm.timestamp) AS last_message_timestamp,
                    (SELECT content FROM direct_messages d2
                     WHERE d2.contact_pubkey = dm.contact_pubkey
                     ORDER BY d2.timestamp DESC LIMIT 1) AS last_message_preview,
                    (SELECT direction FROM direct_messages d3
                     WHERE d3.contact_pubkey = dm.contact_pubkey
                     ORDER BY d3.timestamp DESC LIMIT 1) AS last_direction
                FROM direct_messages dm
                LEFT JOIN contacts c ON dm.contact_pubkey = c.public_key
                WHERE dm.contact_pubkey IS NOT NULL
                GROUP BY dm.contact_pubkey
                ORDER BY last_message_timestamp DESC"""
            ).fetchall()
            return [dict(r) for r in rows]

    # ================================================================
    # ACKs
    # ================================================================

    def insert_ack(self, expected_ack: str, **kwargs) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO acks (expected_ack, snr, rssi, route_type, is_retry, dm_id)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (expected_ack,
                 kwargs.get('snr'),
                 kwargs.get('rssi'),
                 kwargs.get('route_type'),
                 1 if kwargs.get('is_retry') else 0,
                 kwargs.get('dm_id'))
            )

    def get_ack_for_dm(self, expected_ack: str) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM acks WHERE expected_ack = ? ORDER BY received_at DESC LIMIT 1",
                (expected_ack,)
            ).fetchone()
            return dict(row) if row else None

    def get_dm_by_id(self, dm_id: int) -> Optional[Dict]:
        """Fetch a direct message by its ID."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM direct_messages WHERE id = ?", (dm_id,)
            ).fetchone()
            return dict(row) if row else None

    def update_dm_delivery_info(self, dm_id: int, attempt: int,
                                max_attempts: int, path: str,
                                hash_size: int = 1):
        """Store successful delivery details (attempt number, path used, hop byte size)."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE direct_messages SET delivery_attempt=?, "
                "delivery_max_attempts=?, delivery_path=?, delivery_path_hash_size=? "
                "WHERE id=?",
                (attempt, max_attempts, path, hash_size, dm_id))

    def update_dm_delivery_status(self, dm_id: int, status: str):
        """Mark message delivery as failed."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE direct_messages SET delivery_status=? WHERE id=?",
                (status, dm_id))

    def get_recent_delivered_dm_with_empty_path(self, contact_pubkey: str) -> Optional[Dict]:
        """Find most recent delivered outgoing DM with empty delivery_path."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT id, delivery_attempt, delivery_max_attempts
                   FROM direct_messages
                   WHERE contact_pubkey=? AND direction='out'
                   AND (delivery_path IS NULL OR delivery_path='')
                   AND delivery_status IS NULL
                   AND delivery_attempt IS NOT NULL
                   ORDER BY id DESC LIMIT 1""",
                (contact_pubkey,)
            ).fetchone()
            return dict(row) if row else None

    def relink_orphaned_dms(self, public_key: str, name: str = '') -> int:
        """Re-link DMs with NULL contact_pubkey back to this contact.

        When a contact is deleted, ON DELETE SET NULL nullifies contact_pubkey.
        When the contact is re-added, re-link those orphaned DMs.
        Matches by pubkey prefix in raw_json (the received event of an incoming
        DM, or the marker hard_delete_contact() leaves on an outgoing one) or
        by contact name in raw_json.

        A row with no raw_json cannot be attributed to anyone and stays
        orphaned. Such rows used to be handed to whichever contact was added
        next, which filed one contact's sent messages under another.
        """
        public_key = public_key.lower()
        prefix = public_key[:12]
        with self._connect() as conn:
            if name:
                cursor = conn.execute(
                    """UPDATE direct_messages SET contact_pubkey = ?
                       WHERE contact_pubkey IS NULL
                       AND (raw_json LIKE ? OR raw_json LIKE ?)""",
                    (public_key, f'%{prefix}%', f'%"name": "{name}"%')
                )
            else:
                cursor = conn.execute(
                    """UPDATE direct_messages SET contact_pubkey = ?
                       WHERE contact_pubkey IS NULL
                       AND raw_json LIKE ?""",
                    (public_key, f'%{prefix}%')
                )
            if cursor.rowcount > 0:
                logger.info(f"Re-linked {cursor.rowcount} orphaned DMs to {public_key[:12]}...")
            return cursor.rowcount

    def find_dm_duplicate(self, contact_pubkey: Optional[str], content: str,
                           sender_timestamp: int = None,
                           window_seconds: int = 300,
                           orphan_prefix: str = '') -> Optional[Dict]:
        """Check for duplicate incoming DM (for receiver-side dedup).

        If sender_timestamp is provided, matches exact (sender, timestamp, text).
        Otherwise falls back to time-window match (same sender + text within window).
        With contact_pubkey None, the sender is the one whose key prefix
        (orphan_prefix) is in the raw_json of a DM stored without a contact.
        """
        if contact_pubkey:
            sender_sql = "contact_pubkey = ?"
            sender_arg = contact_pubkey.lower()
        elif orphan_prefix:
            sender_sql = "contact_pubkey IS NULL AND raw_json LIKE ?"
            sender_arg = '%"pubkey_prefix": "' + orphan_prefix.lower() + '"%'
        else:
            return None
        with self._connect() as conn:
            if sender_timestamp is not None:
                row = conn.execute(
                    f"""SELECT id FROM direct_messages
                       WHERE {sender_sql} AND direction = 'in'
                       AND content = ? AND sender_timestamp = ?
                       LIMIT 1""",
                    (sender_arg, content, sender_timestamp)
                ).fetchone()
            else:
                cutoff = int(time.time()) - window_seconds
                row = conn.execute(
                    f"""SELECT id FROM direct_messages
                       WHERE {sender_sql} AND direction = 'in'
                       AND content = ? AND timestamp > ?
                       LIMIT 1""",
                    (sender_arg, content, cutoff)
                ).fetchone()
            return dict(row) if row else None

    def relink_orphaned_incoming_dms(self, public_keys) -> int:
        """Attach incoming DMs stored without a contact to their sender.

        Such a DM keeps the sender's key prefix in raw_json (pubkey_prefix).
        It goes to the one key among public_keys that starts with that
        prefix, provided that key is in the contacts table; a prefix that
        matches several keys stays unattached.
        """
        keys = [k.lower() for k in public_keys if k and len(k) == 64]
        if not keys:
            return 0
        relinked = 0
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, raw_json FROM direct_messages "
                "WHERE contact_pubkey IS NULL AND direction = 'in' "
                "AND raw_json LIKE '%pubkey_prefix%'"
            ).fetchall()
            for row in rows:
                try:
                    prefix = (json.loads(row['raw_json']).get('pubkey_prefix') or '').lower()
                except (ValueError, AttributeError):
                    continue
                matches = [k for k in keys if prefix and k.startswith(prefix)]
                if len(matches) != 1:
                    continue
                cursor = conn.execute(
                    """UPDATE direct_messages SET contact_pubkey = ?
                       WHERE id = ? AND contact_pubkey IS NULL
                       AND EXISTS (SELECT 1 FROM contacts WHERE public_key = ?)""",
                    (matches[0], row['id'], matches[0])
                )
                relinked += cursor.rowcount
        if relinked:
            logger.info(f"Re-linked {relinked} incoming DMs stored without a contact")
        return relinked

    # ================================================================
    # Echoes
    # ================================================================

    def insert_echo(self, pkt_payload: str, **kwargs) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO echoes (pkt_payload, path, snr, direction, cm_id, hash_size,
                                       transport_codes)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (pkt_payload,
                 kwargs.get('path'),
                 kwargs.get('snr'),
                 kwargs.get('direction', 'incoming'),
                 kwargs.get('cm_id'),
                 kwargs.get('hash_size', 1),
                 kwargs.get('transport_codes'))
            )

    def get_echoes_for_message(self, pkt_payload: str) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM echoes WHERE pkt_payload = ? ORDER BY received_at ASC, id ASC",
                (pkt_payload,)
            ).fetchall()
            return [dict(r) for r in rows]

    def get_echoes_for_payloads(self, payloads: List[str]) -> Dict[str, List[Dict]]:
        """Batch-fetch echoes for many pkt_payloads with chunked IN queries.

        Returns {pkt_payload: [echo dicts ordered by received_at]}. The
        received_at column has one-second resolution, so ties are broken by
        id to keep the order the copies were actually heard in — the first
        one is the copy the firmware delivered.
        Chunked at 500 to stay under SQLite's host-parameter limit."""
        result: Dict[str, List[Dict]] = {}
        if not payloads:
            return result
        with self._connect() as conn:
            for i in range(0, len(payloads), 500):
                chunk = payloads[i:i + 500]
                placeholders = ",".join("?" * len(chunk))
                rows = conn.execute(
                    f"""SELECT * FROM echoes WHERE pkt_payload IN ({placeholders})
                        ORDER BY received_at ASC, id ASC""",
                    chunk
                ).fetchall()
                for r in rows:
                    result.setdefault(r['pkt_payload'], []).append(dict(r))
        return result

    def update_message_pkt_payload(self, msg_id: int, pkt_payload: str) -> None:
        """Set pkt_payload on a channel message (used for sent message echo correlation)."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE channel_messages SET pkt_payload = ? WHERE id = ?",
                (pkt_payload, msg_id)
            )

    def update_message_raw_packet(self, msg_id: int, raw_packet: str) -> None:
        """Set raw_packet on a channel message (full wire bytes for raw resend)."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE channel_messages SET raw_packet = ? WHERE id = ?",
                (raw_packet, msg_id)
            )

    def has_own_channel_message_with_pkt_payload(self, pkt_payload: str) -> bool:
        """Check if we sent a channel message with the given pkt_payload.

        Used by the CHANNEL_MSG_RECV handler to detect self-echoes of raw
        resends — when CMD_SEND_RAW_PACKET bypasses firmware's hasSeen mark
        and an echo from a repeater is processed as a "new" incoming
        message. Index `idx_cm_pkt` makes the lookup O(log n).
        """
        if not pkt_payload:
            return False
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM channel_messages "
                "WHERE pkt_payload = ? AND is_own = 1 LIMIT 1",
                (pkt_payload,)
            ).fetchone()
            return row is not None

    # ================================================================
    # Paths
    # ================================================================

    def insert_path(self, contact_pubkey: str, **kwargs) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO paths (contact_pubkey, pkt_payload, path, snr, path_len)
                   VALUES (?, ?, ?, ?, ?)""",
                (contact_pubkey,
                 kwargs.get('pkt_payload'),
                 kwargs.get('path'),
                 kwargs.get('snr'),
                 kwargs.get('path_len'))
            )

    # ================================================================
    # Contact Paths (user-configured paths for DM routing)
    # ================================================================

    def get_contact_paths(self, *args, **kwargs):
        return self.contact_path_repo.get_contact_paths(*args, **kwargs)

    def find_contact_path(self, *args, **kwargs):
        return self.contact_path_repo.find_contact_path(*args, **kwargs)

    def add_contact_path(self, *args, **kwargs):
        return self.contact_path_repo.add_contact_path(*args, **kwargs)

    def update_contact_path(self, *args, **kwargs):
        return self.contact_path_repo.update_contact_path(*args, **kwargs)

    def delete_contact_path(self, *args, **kwargs):
        return self.contact_path_repo.delete_contact_path(*args, **kwargs)

    def delete_all_contact_paths(self, *args, **kwargs):
        return self.contact_path_repo.delete_all_contact_paths(*args, **kwargs)

    def reorder_contact_paths(self, *args, **kwargs):
        return self.contact_path_repo.reorder_contact_paths(*args, **kwargs)

    def get_primary_contact_path(self, *args, **kwargs):
        return self.contact_path_repo.get_primary_contact_path(*args, **kwargs)

    def set_contact_no_auto_flood(self, *args, **kwargs):
        return self.contact_repo.set_contact_no_auto_flood(*args, **kwargs)

    def get_contact_no_auto_flood(self, *args, **kwargs):
        return self.contact_repo.get_contact_no_auto_flood(*args, **kwargs)

    def get_repeater_contacts(self, *args, **kwargs):
        return self.contact_repo.get_repeater_contacts(*args, **kwargs)

    # ================================================================
    # Advertisements
    # ================================================================

    def insert_advertisement(self, *args, **kwargs):
        return self.contact_repo.insert_advertisement(*args, **kwargs)

    def get_advertisements(self, *args, **kwargs):
        return self.contact_repo.get_advertisements(*args, **kwargs)

    # ================================================================
    # Read Status
    # ================================================================

    def mark_read(self, *args, **kwargs):
        return self.read_status_repo.mark_read(*args, **kwargs)

    def get_read_status(self, *args, **kwargs):
        return self.read_status_repo.get_read_status(*args, **kwargs)

    def set_channel_notify(self, *args, **kwargs):
        return self.read_status_repo.set_channel_notify(*args, **kwargs)

    def set_channel_muted(self, *args, **kwargs):
        return self.read_status_repo.set_channel_muted(*args, **kwargs)

    def get_muted_channels(self, *args, **kwargs):
        return self.read_status_repo.get_muted_channels(*args, **kwargs)

    def get_channel_notify_profiles(self, *args, **kwargs):
        return self.read_status_repo.get_channel_notify_profiles(*args, **kwargs)

    def clear_channel_notify_profile(self, *args, **kwargs):
        return self.read_status_repo.clear_channel_notify_profile(*args, **kwargs)

    def set_channel_favorite(self, *args, **kwargs):
        return self.read_status_repo.set_channel_favorite(*args, **kwargs)

    def get_favorite_channels(self, *args, **kwargs):
        return self.read_status_repo.get_favorite_channels(*args, **kwargs)

    # ================================================================
    # Full-Text Search
    # ================================================================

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

    # ================================================================
    # Maintenance
    # ================================================================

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
                             days_diagnostics: Optional[int] = None) -> dict:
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

    # ================================================================
    # Backup
    # ================================================================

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
