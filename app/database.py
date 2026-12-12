"""
SQLite database for mc-webui v2.

Synchronous wrapper with WAL mode. Thread-safe via connection-per-call pattern.
"""

import json
import sqlite3
import shutil
import logging
import time
from pathlib import Path
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Any

from app.geo import is_valid_contact_type, sanitize_contact_latlon

logger = logging.getLogger(__name__)

SCHEMA_FILE = Path(__file__).parent / 'schema.sql'


def _normalize_path_hex(path_hex: str) -> str:
    """Store routing paths in one shape so duplicates compare equal."""
    return (path_hex or '').strip().lower()


class Database:
    """SQLite database with WAL mode for mc-webui v2."""

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _init_db(self):
        """Create tables and enable WAL mode."""
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            schema_sql = SCHEMA_FILE.read_text(encoding='utf-8')
            conn.executescript(schema_sql)
            self._run_migrations(conn)
        logger.info(f"Database initialized: {self.db_path}")

    def _run_migrations(self, conn):
        """Run schema migrations for columns added after initial release."""
        # Check if contacts.no_auto_flood column exists
        columns = {r[1] for r in conn.execute("PRAGMA table_info(contacts)").fetchall()}
        if 'no_auto_flood' not in columns:
            conn.execute("ALTER TABLE contacts ADD COLUMN no_auto_flood INTEGER DEFAULT 0")
            logger.info("Migration: added contacts.no_auto_flood column")

        # Add delivery tracking columns to direct_messages
        dm_columns = {r[1] for r in conn.execute("PRAGMA table_info(direct_messages)").fetchall()}
        for col, typedef in [
            ('delivery_status', 'TEXT'),
            ('delivery_attempt', 'INTEGER'),
            ('delivery_max_attempts', 'INTEGER'),
            ('delivery_path', 'TEXT'),
            ('delivery_path_hash_size', 'INTEGER DEFAULT 1'),
        ]:
            if col not in dm_columns:
                conn.execute(f"ALTER TABLE direct_messages ADD COLUMN {col} {typedef}")
                logger.info(f"Migration: added direct_messages.{col} column")

        # Add hash_size column to echoes (path_hash_mode support)
        echo_columns = {r[1] for r in conn.execute("PRAGMA table_info(echoes)").fetchall()}
        if 'hash_size' not in echo_columns:
            conn.execute("ALTER TABLE echoes ADD COLUMN hash_size INTEGER NOT NULL DEFAULT 1")
            logger.info("Migration: added echoes.hash_size column")

        # Add transport_codes column to echoes (the packet's region-scope stamp)
        if 'transport_codes' not in echo_columns:
            conn.execute("ALTER TABLE echoes ADD COLUMN transport_codes TEXT")
            logger.info("Migration: added echoes.transport_codes column")

        # Add is_favorite column to read_status (channel favorites)
        rs_columns = {r[1] for r in conn.execute("PRAGMA table_info(read_status)").fetchall()}
        if 'is_favorite' not in rs_columns:
            conn.execute("ALTER TABLE read_status ADD COLUMN is_favorite INTEGER DEFAULT 0")
            logger.info("Migration: added read_status.is_favorite column")

        # Add notify_profile column to read_status (per-channel notification profile)
        if 'notify_profile' not in rs_columns:
            conn.execute("ALTER TABLE read_status ADD COLUMN notify_profile TEXT")
            logger.info("Migration: added read_status.notify_profile column")

        # Add raw_packet column to channel_messages (raw resend support)
        cm_columns = {r[1] for r in conn.execute("PRAGMA table_info(channel_messages)").fetchall()}
        if 'raw_packet' not in cm_columns:
            conn.execute("ALTER TABLE channel_messages ADD COLUMN raw_packet TEXT")
            logger.info("Migration: added channel_messages.raw_packet column")

        # Add preset column to observer_brokers (app/observer_auth.py PRESETS;
        # NULL = a broker the user typed in)
        ob_columns = {r[1] for r in conn.execute("PRAGMA table_info(observer_brokers)").fetchall()}
        if 'preset' not in ob_columns:
            conn.execute("ALTER TABLE observer_brokers ADD COLUMN preset TEXT")
            logger.info("Migration: added observer_brokers.preset column")

        # Configured paths used to allow exact duplicates - the same route
        # could be added twice from the Add Path dialog or imported again
        # from the device, in Contacts and in My Repeaters alike.
        self._dedupe_contact_paths(conn)

    def _dedupe_contact_paths(self, conn):
        """Collapse identical configured paths, then keep them unique.

        Runs once: after the duplicates are gone the unique index below
        rejects any that a future caller tries to insert. Paths are stored
        lowercase so the index does not need to be case-insensitive - the
        UI uppercases them for display either way.
        """
        conn.execute(
            "UPDATE contact_paths SET path_hex = lower(trim(path_hex)) "
            "WHERE path_hex <> lower(trim(path_hex))"
        )

        rows = conn.execute(
            """SELECT id, contact_pubkey, path_hex, hash_size, is_primary
               FROM contact_paths ORDER BY sort_order ASC, id ASC"""
        ).fetchall()
        keepers = {}
        duplicates = []
        promote = []
        for row in rows:
            key = (row['contact_pubkey'], row['path_hex'], row['hash_size'])
            keeper = keepers.get(key)
            if keeper is None:
                keepers[key] = row
                continue
            duplicates.append(row['id'])
            # The copy being dropped may be the one marked primary
            if row['is_primary'] and not keeper['is_primary']:
                promote.append(keeper['id'])

        if duplicates:
            conn.executemany(
                "DELETE FROM contact_paths WHERE id = ?",
                [(i,) for i in duplicates]
            )
            if promote:
                conn.executemany(
                    "UPDATE contact_paths SET is_primary = 1 WHERE id = ?",
                    [(i,) for i in promote]
                )
            logger.info(f"Migration: removed {len(duplicates)} duplicate contact path(s)")

        try:
            conn.execute(
                """CREATE UNIQUE INDEX IF NOT EXISTS idx_cp_unique
                   ON contact_paths(contact_pubkey, path_hex, hash_size)"""
            )
        except sqlite3.DatabaseError as e:
            # The application-level check still guards every caller
            logger.warning(f"Could not create contact_paths unique index: {e}")

    @contextmanager
    def _connect(self):
        """Yield a connection with auto-commit/rollback."""
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    # ================================================================
    # Device
    # ================================================================

    def set_device_info(self, public_key: str, name: str, self_info: str = None) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO device (id, public_key, name, self_info)
                   VALUES (1, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       public_key = excluded.public_key,
                       name = excluded.name,
                       self_info = COALESCE(excluded.self_info, device.self_info)""",
                (public_key, name, self_info)
            )

    def get_device_info(self) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM device WHERE id = 1").fetchone()
            return dict(row) if row else None

    def get_public_key(self) -> Optional[str]:
        """Get device public key (used for DB filename resolution)."""
        with self._connect() as conn:
            row = conn.execute("SELECT public_key FROM device WHERE id = 1").fetchone()
            return row['public_key'] if row and row['public_key'] else None

    # ================================================================
    # Contacts
    # ================================================================

    def upsert_contact(self, public_key: str, name: str = '', **kwargs) -> None:
        public_key = public_key.lower()

        # Adverts are unvalidated mesh input: a corrupted packet can carry a
        # latitude of 1642 or a type of 210. Coordinates are dropped rather
        # than stored, because one out-of-range value blows up map bounds for
        # every other contact. A bogus type is only logged - it already
        # renders as UNKNOWN and is filtered out of the maps, and keeping the
        # raw value preserves the evidence that the advert was corrupted.
        #
        # type and flags are kept as stored when the caller does not know
        # them (omitted or None): a DM or an advert carries neither, and
        # overwriting with 0 turned repeaters into plain contacts and cleared
        # favourite/telemetry flags. A new row gets the schema default (0).
        contact_type = kwargs.get('type')
        flags = kwargs.get('flags')
        if contact_type is not None and not is_valid_contact_type(contact_type):
            logger.warning(
                f"Corrupted advert type for {name or public_key[:12]} "
                f"({public_key[:8]}...): type={contact_type!r}"
            )
        adv_lat, adv_lon = sanitize_contact_latlon(
            kwargs.get('adv_lat'), kwargs.get('adv_lon'),
            label=f"{name or public_key[:12]} ({public_key[:8]}...)"
        )

        fields = {
            'public_key': public_key,
            'name': name,
            'type': contact_type,
            'flags': flags,
            'out_path': kwargs.get('out_path', ''),
            'out_path_len': kwargs.get('out_path_len', 0),
            'last_advert': kwargs.get('last_advert'),
            'adv_lat': adv_lat,
            'adv_lon': adv_lon,
            'source': kwargs.get('source', 'advert'),
            'is_protected': kwargs.get('is_protected', 0),
        }

        with self._connect() as conn:
            conn.execute(
                """INSERT INTO contacts (public_key, name, type, flags, out_path, out_path_len,
                       last_advert, adv_lat, adv_lon, source, is_protected)
                   VALUES (:public_key, :name, COALESCE(:type, 0), COALESCE(:flags, 0),
                       :out_path, :out_path_len,
                       :last_advert, :adv_lat, :adv_lon, :source, :is_protected)
                   ON CONFLICT(public_key) DO UPDATE SET
                       name = CASE WHEN excluded.name != '' THEN excluded.name ELSE contacts.name END,
                       type = CASE WHEN :type IS NULL THEN contacts.type ELSE excluded.type END,
                       flags = CASE WHEN :flags IS NULL THEN contacts.flags ELSE excluded.flags END,
                       out_path = CASE WHEN excluded.out_path != '' THEN excluded.out_path ELSE contacts.out_path END,
                       out_path_len = CASE WHEN excluded.out_path_len > 0 THEN excluded.out_path_len ELSE contacts.out_path_len END,
                       last_advert = COALESCE(excluded.last_advert, contacts.last_advert),
                       adv_lat = COALESCE(excluded.adv_lat, contacts.adv_lat),
                       adv_lon = COALESCE(excluded.adv_lon, contacts.adv_lon),
                       last_seen = datetime('now'),
                       source = CASE
                           WHEN excluded.source = 'device' THEN 'device'
                           WHEN contacts.source = 'device' THEN contacts.source
                           ELSE excluded.source
                       END,
                       is_protected = CASE WHEN contacts.is_protected = 1 THEN 1 ELSE excluded.is_protected END,
                       lastmod = datetime('now')""",
                fields
            )

    def get_contacts(self) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM contacts ORDER BY last_seen DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_contact(self, public_key: str) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM contacts WHERE public_key = ?",
                (public_key.lower(),)
            ).fetchone()
            return dict(row) if row else None

    def get_contact_by_prefix(self, prefix: str) -> Optional[Dict]:
        """Find a contact by public key prefix (LIKE match)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM contacts WHERE public_key LIKE ? AND length(public_key) = 64 LIMIT 1",
                (prefix.lower() + '%',)
            ).fetchone()
            return dict(row) if row else None

    def get_contact_by_name(self, name: str) -> Optional[Dict]:
        """Find a contact by exact name match."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM contacts WHERE name = ? AND length(public_key) = 64 LIMIT 1",
                (name,)
            ).fetchone()
            return dict(row) if row else None

    def delete_contact(self, public_key: str) -> bool:
        """Move contact to cache (source='advert') instead of deleting.

        Contact stays visible in cache and @mentions but not in device list.
        upsert_contact() overwrites source on re-add (back to 'device').
        """
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE contacts SET source = 'advert', lastmod = datetime('now') WHERE public_key = ?",
                (public_key.lower(),)
            )
            return cursor.rowcount > 0

    def hard_delete_contact(self, public_key: str) -> bool:
        """Permanently delete a contact from the database.

        Also clears ignored/blocked rows that reference this contact
        via FK without ON DELETE CASCADE.
        """
        pk = public_key.lower()
        with self._connect() as conn:
            conn.execute("DELETE FROM ignored_contacts WHERE public_key = ?", (pk,))
            conn.execute("DELETE FROM blocked_contacts WHERE public_key = ?", (pk,))
            # The delete below nulls contact_pubkey on this contact's DMs
            # (ON DELETE SET NULL). Outgoing rows carry nothing else that says
            # who they were sent to, so leave the key on them for
            # relink_orphaned_dms() to find if the contact comes back.
            conn.execute(
                """UPDATE direct_messages SET raw_json = ?
                   WHERE contact_pubkey = ? AND raw_json IS NULL""",
                (json.dumps({'orphaned_from': pk}), pk)
            )
            cursor = conn.execute("DELETE FROM contacts WHERE public_key = ?", (pk,))
            return cursor.rowcount > 0

    def downgrade_stale_device_contacts(self, active_device_keys: set) -> int:
        """Downgrade contacts marked 'device' that are no longer on the device."""
        with self._connect() as conn:
            all_device = conn.execute(
                "SELECT public_key FROM contacts WHERE source = 'device'"
            ).fetchall()
            stale_keys = [r['public_key'] for r in all_device
                          if r['public_key'] not in active_device_keys]
            if stale_keys:
                conn.executemany(
                    "UPDATE contacts SET source = 'advert', lastmod = datetime('now') WHERE public_key = ?",
                    [(k,) for k in stale_keys]
                )
            return len(stale_keys)

    def set_contact_protected(self, public_key: str, protected: bool) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE contacts SET is_protected = ?, lastmod = datetime('now') WHERE public_key = ?",
                (1 if protected else 0, public_key.lower())
            )
            return cursor.rowcount > 0

    # ================================================================
    # Ignored / Blocked Contacts
    # ================================================================

    def set_contact_ignored(self, public_key: str, ignored: bool) -> bool:
        pk = public_key.lower()
        with self._connect() as conn:
            if ignored:
                conn.execute(
                    "INSERT OR IGNORE INTO ignored_contacts (public_key) VALUES (?)", (pk,))
                # Remove from blocked if setting ignored
                conn.execute(
                    "DELETE FROM blocked_contacts WHERE public_key = ?", (pk,))
            else:
                conn.execute(
                    "DELETE FROM ignored_contacts WHERE public_key = ?", (pk,))
            return True

    def set_contact_blocked(self, public_key: str, blocked: bool) -> bool:
        pk = public_key.lower()
        with self._connect() as conn:
            if blocked:
                conn.execute(
                    "INSERT OR IGNORE INTO blocked_contacts (public_key) VALUES (?)", (pk,))
                # Remove from ignored if setting blocked
                conn.execute(
                    "DELETE FROM ignored_contacts WHERE public_key = ?", (pk,))
            else:
                conn.execute(
                    "DELETE FROM blocked_contacts WHERE public_key = ?", (pk,))
            return True

    def is_contact_ignored(self, public_key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM ignored_contacts WHERE public_key = ?",
                (public_key.lower(),)
            ).fetchone()
            return row is not None

    def is_contact_blocked(self, public_key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM blocked_contacts WHERE public_key = ?",
                (public_key.lower(),)
            ).fetchone()
            return row is not None

    def get_ignored_keys(self) -> set:
        with self._connect() as conn:
            rows = conn.execute("SELECT public_key FROM ignored_contacts").fetchall()
            return {r['public_key'] for r in rows}

    def get_blocked_keys(self) -> set:
        with self._connect() as conn:
            rows = conn.execute("SELECT public_key FROM blocked_contacts").fetchall()
            return {r['public_key'] for r in rows}

    def set_name_blocked(self, name: str, blocked: bool) -> bool:
        with self._connect() as conn:
            if blocked:
                conn.execute(
                    "INSERT OR IGNORE INTO blocked_names (name) VALUES (?)", (name,))
            else:
                conn.execute(
                    "DELETE FROM blocked_names WHERE name = ?", (name,))
            return True

    def get_blocked_names_list(self) -> list:
        """Return list of directly blocked names (from blocked_names table)."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT name, created_at FROM blocked_names ORDER BY created_at DESC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_blocked_contact_names(self) -> set:
        """Return all blocked names: from blocked_contacts (by pubkey) + blocked_names (by name)."""
        with self._connect() as conn:
            # Names from pubkey-blocked contacts
            rows1 = conn.execute(
                """SELECT c.name FROM blocked_contacts bc
                   JOIN contacts c ON bc.public_key = c.public_key
                   WHERE c.name != ''"""
            ).fetchall()
            # Names from directly blocked names
            rows2 = conn.execute(
                "SELECT name FROM blocked_names"
            ).fetchall()
            return {r['name'] for r in rows1} | {r['name'] for r in rows2}

    # ================================================================
    # Protected Contacts (DB-backed)
    # ================================================================

    def get_protected_keys(self) -> set:
        """Return set of public_keys that are protected."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT public_key FROM contacts WHERE is_protected = 1"
            ).fetchall()
            return {r['public_key'] for r in rows}

    # ================================================================
    # App Settings (key-value store)
    # ================================================================

    def get_setting(self, key: str) -> Optional[str]:
        """Get a setting value (JSON string) by key."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = ?", (key,)
            ).fetchone()
            return row['value'] if row else None

    def set_setting(self, key: str, value: str) -> None:
        """Set a setting value (JSON string)."""
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO app_settings (key, value)
                   VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET
                       value = excluded.value,
                       updated_at = datetime('now')""",
                (key, value)
            )

    def get_setting_json(self, key: str, default=None):
        """Get a setting, JSON-decoded. Returns default if not found."""
        import json
        raw = self.get_setting(key)
        if raw is None:
            return default
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return default

    def set_setting_json(self, key: str, value) -> None:
        """Set a setting, JSON-encoding the value."""
        import json
        self.set_setting(key, json.dumps(value, ensure_ascii=False))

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

    def upsert_channel(self, idx: int, name: str, secret: str = None) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO channels (idx, name, secret)
                   VALUES (?, ?, ?)
                   ON CONFLICT(idx) DO UPDATE SET
                       name = excluded.name,
                       secret = COALESCE(excluded.secret, channels.secret),
                       updated_at = datetime('now')""",
                (idx, name, secret)
            )

    def get_channels(self) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM channels ORDER BY idx"
            ).fetchall()
            return [dict(r) for r in rows]

    def delete_channel(self, idx: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM channels WHERE idx = ?", (idx,))
            return cursor.rowcount > 0

    # ================================================================
    # Regions (MeshCore flood scopes)
    # ================================================================

    def create_region(self, name: str, key_hex: str) -> int:
        """Insert a new region. Raises sqlite3.IntegrityError on duplicate name."""
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO regions (name, key_hex) VALUES (?, ?)""",
                (name, key_hex)
            )
            return cursor.lastrowid

    def list_regions(self) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM regions ORDER BY name COLLATE NOCASE"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_region(self, region_id: int) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM regions WHERE id = ?", (region_id,)
            ).fetchone()
            return dict(row) if row else None

    def get_region_by_name(self, name: str) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM regions WHERE name = ?", (name,)
            ).fetchone()
            return dict(row) if row else None

    def delete_region(self, region_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM regions WHERE id = ?", (region_id,))
            return cursor.rowcount > 0

    def set_default_region(self, region_id: Optional[int]) -> None:
        """Clear any existing default, then set the given region as default.

        Passing None clears the default flag on all regions.
        """
        with self._connect() as conn:
            conn.execute("UPDATE regions SET is_default = 0, updated_at = datetime('now') WHERE is_default = 1")
            if region_id is not None:
                conn.execute(
                    "UPDATE regions SET is_default = 1, updated_at = datetime('now') WHERE id = ?",
                    (region_id,)
                )

    def get_default_region(self) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM regions WHERE is_default = 1 LIMIT 1"
            ).fetchone()
            return dict(row) if row else None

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

    def create_analyzer(self, name: str, url_template: str) -> int:
        """Insert a new analyzer. Raises sqlite3.IntegrityError on duplicate name."""
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO analyzers (name, url_template) VALUES (?, ?)",
                (name, url_template)
            )
            return cursor.lastrowid

    def list_analyzers(self) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM analyzers ORDER BY name COLLATE NOCASE"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_analyzer(self, analyzer_id: int) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM analyzers WHERE id = ?", (analyzer_id,)
            ).fetchone()
            return dict(row) if row else None

    def update_analyzer(self, analyzer_id: int, name: Optional[str] = None,
                        url_template: Optional[str] = None,
                        is_disabled: Optional[bool] = None) -> bool:
        """Update fields on an analyzer. Pass None to leave a field unchanged."""
        sets = []
        params: List[Any] = []
        if name is not None:
            sets.append("name = ?")
            params.append(name)
        if url_template is not None:
            sets.append("url_template = ?")
            params.append(url_template)
        if is_disabled is not None:
            sets.append("is_disabled = ?")
            params.append(1 if is_disabled else 0)
        if not sets:
            return False
        sets.append("updated_at = datetime('now')")
        params.append(analyzer_id)
        with self._connect() as conn:
            cursor = conn.execute(
                f"UPDATE analyzers SET {', '.join(sets)} WHERE id = ?",
                params
            )
            return cursor.rowcount > 0

    def delete_analyzer(self, analyzer_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM analyzers WHERE id = ?", (analyzer_id,))
            return cursor.rowcount > 0

    def set_default_analyzer(self, analyzer_id: Optional[int]) -> None:
        """Clear any existing default, then set the given analyzer as default.

        Passing None clears the default flag on all analyzers.
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE analyzers SET is_default = 0, updated_at = datetime('now') "
                "WHERE is_default = 1"
            )
            if analyzer_id is not None:
                conn.execute(
                    "UPDATE analyzers SET is_default = 1, updated_at = datetime('now') "
                    "WHERE id = ?",
                    (analyzer_id,)
                )

    # ================================================================
    # Observer brokers (MQTT targets for packet capture publishing)
    # ================================================================

    def create_observer_broker(self, name: str, host: str, port: int = 1883,
                               username: str = '', password: str = '',
                               use_tls: bool = False, tls_verify: bool = True,
                               preset: Optional[str] = None,
                               is_disabled: bool = False) -> int:
        """Insert a new observer broker. Raises sqlite3.IntegrityError on duplicate name."""
        with self._connect() as conn:
            cursor = conn.execute(
                """INSERT INTO observer_brokers
                       (name, host, port, username, password, use_tls, tls_verify, preset,
                        is_disabled)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (name, host, port, username, password,
                 1 if use_tls else 0, 1 if tls_verify else 0, preset or None,
                 1 if is_disabled else 0)
            )
            return cursor.lastrowid

    def list_observer_brokers(self) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM observer_brokers ORDER BY name COLLATE NOCASE"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_observer_broker(self, broker_id: int) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM observer_brokers WHERE id = ?", (broker_id,)
            ).fetchone()
            return dict(row) if row else None

    def update_observer_broker(self, broker_id: int, name: Optional[str] = None,
                               host: Optional[str] = None, port: Optional[int] = None,
                               username: Optional[str] = None, password: Optional[str] = None,
                               use_tls: Optional[bool] = None,
                               tls_verify: Optional[bool] = None,
                               is_disabled: Optional[bool] = None,
                               preset: Optional[str] = None) -> bool:
        """Update fields on an observer broker. Pass None to leave a field unchanged.

        ``preset=''`` turns a preset broker back into a typed-in one (NULL).
        """
        sets = []
        params: List[Any] = []
        if preset is not None:
            sets.append("preset = ?")
            params.append(preset or None)
        for column, value in (("name", name), ("host", host), ("port", port),
                              ("username", username), ("password", password)):
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(value)
        for column, value in (("use_tls", use_tls), ("tls_verify", tls_verify),
                              ("is_disabled", is_disabled)):
            if value is not None:
                sets.append(f"{column} = ?")
                params.append(1 if value else 0)
        if not sets:
            return False
        sets.append("updated_at = datetime('now')")
        params.append(broker_id)
        with self._connect() as conn:
            cursor = conn.execute(
                f"UPDATE observer_brokers SET {', '.join(sets)} WHERE id = ?",
                params
            )
            return cursor.rowcount > 0

    def delete_observer_broker(self, broker_id: int) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM observer_brokers WHERE id = ?", (broker_id,))
            return cursor.rowcount > 0

    # ================================================================
    # My Repeaters (saved repeater logins for the admin panel)
    # ================================================================

    def get_repeaters(self) -> List[Dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM repeaters ORDER BY added_at"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_repeater(self, public_key: str) -> Optional[Dict]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM repeaters WHERE public_key = ?", (public_key,)
            ).fetchone()
            return dict(row) if row else None

    def add_repeater(self, public_key: str) -> bool:
        """Add a repeater entry. Returns False if it already exists."""
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO repeaters (public_key) VALUES (?)",
                (public_key,)
            )
            return cursor.rowcount > 0

    def set_repeater_password(self, public_key: str, password: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE repeaters SET password = ? WHERE public_key = ?",
                (password, public_key)
            )
            return cursor.rowcount > 0

    def update_repeater_login(self, public_key: str, role: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE repeaters SET last_login_at = datetime('now'), "
                "last_login_role = ? WHERE public_key = ?",
                (role, public_key)
            )
            return cursor.rowcount > 0

    def delete_repeater(self, public_key: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM repeaters WHERE public_key = ?", (public_key,))
            return cursor.rowcount > 0

    def set_channel_scope(self, channel_idx: int, region_id: Optional[int]) -> None:
        """Set or clear the region mapping for a channel.

        region_id=None removes the mapping (firmware default will apply).
        """
        with self._connect() as conn:
            if region_id is None:
                conn.execute("DELETE FROM channel_scopes WHERE channel_idx = ?", (channel_idx,))
            else:
                conn.execute(
                    """INSERT INTO channel_scopes (channel_idx, region_id)
                       VALUES (?, ?)
                       ON CONFLICT(channel_idx) DO UPDATE SET
                           region_id = excluded.region_id,
                           updated_at = datetime('now')""",
                    (channel_idx, region_id)
                )

    def get_channel_scope(self, channel_idx: int) -> Optional[Dict]:
        """Return the region dict assigned to this channel, or None."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT r.id AS region_id, r.name, r.key_hex, r.is_default
                   FROM channel_scopes cs
                   JOIN regions r ON r.id = cs.region_id
                   WHERE cs.channel_idx = ?""",
                (channel_idx,)
            ).fetchone()
            return dict(row) if row else None

    def get_all_channel_scopes(self) -> Dict[int, Dict]:
        """Bulk-load the full channel->region mapping for UI rendering."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT cs.channel_idx, r.id AS region_id, r.name, r.key_hex, r.is_default
                   FROM channel_scopes cs
                   JOIN regions r ON r.id = cs.region_id"""
            ).fetchall()
            return {r['channel_idx']: dict(r) for r in rows}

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

    def get_contact_paths(self, contact_pubkey: str) -> List[Dict]:
        """Get all configured paths for a contact, ordered by sort_order."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT * FROM contact_paths
                   WHERE contact_pubkey = ?
                   ORDER BY sort_order ASC, id ASC""",
                (contact_pubkey.lower(),)
            ).fetchall()
            return [dict(r) for r in rows]

    def find_contact_path(self, contact_pubkey: str, path_hex: str,
                          hash_size: int = 1,
                          exclude_id: Optional[int] = None) -> Optional[Dict]:
        """Find a configured path with the same route, or None.

        The route is the hex plus the hash size - the same bytes read with a
        different hash size are a different set of hops, so both are compared.
        """
        sql = """SELECT * FROM contact_paths
                 WHERE contact_pubkey = ? AND path_hex = ? AND hash_size = ?"""
        params = [contact_pubkey.lower(), _normalize_path_hex(path_hex), hash_size]
        if exclude_id is not None:
            sql += " AND id != ?"
            params.append(exclude_id)
        with self._connect() as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def add_contact_path(self, contact_pubkey: str, path_hex: str,
                         hash_size: int = 1, label: str = '',
                         is_primary: bool = False) -> int:
        """Add a new path for a contact. Returns the new row ID."""
        pk = contact_pubkey.lower()
        path_hex = _normalize_path_hex(path_hex)
        with self._connect() as conn:
            if is_primary:
                conn.execute(
                    "UPDATE contact_paths SET is_primary = 0 WHERE contact_pubkey = ?",
                    (pk,)
                )
            # Auto-assign sort_order as max+1
            row = conn.execute(
                "SELECT COALESCE(MAX(sort_order), -1) + 1 AS next_order FROM contact_paths WHERE contact_pubkey = ?",
                (pk,)
            ).fetchone()
            next_order = row['next_order'] if row else 0
            cursor = conn.execute(
                """INSERT INTO contact_paths
                   (contact_pubkey, path_hex, hash_size, label, is_primary, sort_order)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (pk, path_hex, hash_size, label, 1 if is_primary else 0, next_order)
            )
            return cursor.lastrowid

    def update_contact_path(self, path_id: int, **kwargs) -> bool:
        """Update fields on a contact path (path_hex, hash_size, label, is_primary)."""
        allowed = {'path_hex', 'hash_size', 'label', 'is_primary', 'sort_order'}
        updates = {k: v for k, v in kwargs.items() if k in allowed}
        if not updates:
            return False
        if 'path_hex' in updates:
            updates['path_hex'] = _normalize_path_hex(updates['path_hex'])
        with self._connect() as conn:
            # If setting as primary, clear others first
            if updates.get('is_primary'):
                row = conn.execute(
                    "SELECT contact_pubkey FROM contact_paths WHERE id = ?", (path_id,)
                ).fetchone()
                if row:
                    conn.execute(
                        "UPDATE contact_paths SET is_primary = 0 WHERE contact_pubkey = ?",
                        (row['contact_pubkey'],)
                    )
            set_clause = ", ".join(f"{k} = ?" for k in updates)
            values = list(updates.values()) + [path_id]
            cursor = conn.execute(
                f"UPDATE contact_paths SET {set_clause} WHERE id = ?", values
            )
            return cursor.rowcount > 0

    def delete_contact_path(self, path_id: int) -> bool:
        """Delete a single configured path."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM contact_paths WHERE id = ?", (path_id,)
            )
            return cursor.rowcount > 0

    def delete_all_contact_paths(self, contact_pubkey: str) -> int:
        """Delete all configured paths for a contact. Returns count deleted."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM contact_paths WHERE contact_pubkey = ?",
                (contact_pubkey.lower(),)
            )
            return cursor.rowcount

    def reorder_contact_paths(self, contact_pubkey: str, path_ids: List[int]) -> bool:
        """Set sort_order based on the order of IDs in the list."""
        pk = contact_pubkey.lower()
        with self._connect() as conn:
            for order, pid in enumerate(path_ids):
                conn.execute(
                    "UPDATE contact_paths SET sort_order = ? WHERE id = ? AND contact_pubkey = ?",
                    (order, pid, pk)
                )
            return True

    def get_primary_contact_path(self, contact_pubkey: str) -> Optional[Dict]:
        """Get the primary path (or first by sort_order if none marked primary)."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT * FROM contact_paths
                   WHERE contact_pubkey = ?
                   ORDER BY is_primary DESC, sort_order ASC
                   LIMIT 1""",
                (contact_pubkey.lower(),)
            ).fetchone()
            return dict(row) if row else None

    def set_contact_no_auto_flood(self, contact_pubkey: str, value: bool) -> bool:
        """Set the no_auto_flood flag for a contact."""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE contacts SET no_auto_flood = ?, lastmod = datetime('now') WHERE public_key = ?",
                (1 if value else 0, contact_pubkey.lower())
            )
            return cursor.rowcount > 0

    def get_contact_no_auto_flood(self, contact_pubkey: str) -> bool:
        """Get the no_auto_flood flag for a contact."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT no_auto_flood FROM contacts WHERE public_key = ?",
                (contact_pubkey.lower(),)
            ).fetchone()
            return bool(row['no_auto_flood']) if row and row['no_auto_flood'] else False

    def get_repeater_contacts(self) -> List[Dict]:
        """Get all repeater contacts (type=2) from DB, including ignored ones."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT c.public_key, c.name, c.last_advert, c.adv_lat, c.adv_lon,
                          CASE WHEN ic.public_key IS NOT NULL THEN 1 ELSE 0 END AS is_ignored
                   FROM contacts c
                   LEFT JOIN ignored_contacts ic ON c.public_key = ic.public_key
                   WHERE c.type = 2
                   ORDER BY c.name ASC"""
            ).fetchall()
            return [dict(r) for r in rows]

    # ================================================================
    # Advertisements
    # ================================================================

    def insert_advertisement(self, public_key: str, name: str, **kwargs) -> None:
        with self._connect() as conn:
            conn.execute(
                """INSERT INTO advertisements
                   (public_key, name, type, lat, lon, timestamp, snr, raw_payload)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (public_key.lower(), name,
                 kwargs.get('type', 0),
                 kwargs.get('lat'),
                 kwargs.get('lon'),
                 kwargs.get('timestamp', 0),
                 kwargs.get('snr'),
                 kwargs.get('raw_payload'))
            )

    def get_advertisements(self, limit: int = 100, public_key: str = None) -> list:
        with self._connect() as conn:
            if public_key:
                rows = conn.execute(
                    """SELECT * FROM advertisements
                       WHERE public_key = ?
                       ORDER BY timestamp DESC LIMIT ?""",
                    (public_key.lower(), limit)
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM advertisements
                       ORDER BY timestamp DESC LIMIT ?""",
                    (limit,)
                ).fetchall()
            return [dict(r) for r in rows]

    # ================================================================
    # Read Status
    # ================================================================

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
        messages passing a notification profile. The three are one state, so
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
        """Channels in profile mode: {channel_idx: profile_id}."""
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
        conn = sqlite3.connect(str(self.db_path), timeout=30, isolation_level=None)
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

        source = sqlite3.connect(str(self.db_path))
        dest = sqlite3.connect(str(backup_path))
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
            if datetime.fromtimestamp(f.stat().st_mtime) < cutoff:
                f.unlink()
                removed += 1
                logger.info(f"Removed old backup: {f.name}")
        return removed
