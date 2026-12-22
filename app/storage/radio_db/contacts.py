"""Contacts, ignore/block lists, protection and adverts.

Repository of the per-radio database; method bodies moved verbatim from
app/database.py in stage 3 R4. Database delegates to it.
"""

import json
import logging
from typing import Optional, List, Dict, Tuple

from app.domain.contact_cleanup import Facts, Node, hops_of
from app.domain.contacts import CONTACT_FLAG_FIELDS
from app.geo import advert_position, is_valid_contact_type, sanitize_contact_latlon

from app.storage.connection import ConnectionProvider

logger = logging.getLogger(__name__)


class ContactRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _connect(self):
        return self._provider.transaction()

    @property
    def db_path(self):
        return self._provider.path

    def upsert_contact(self, public_key: str, name: str = '', heard: bool = True,
                       **kwargs) -> None:
        """``heard``: the write comes from the air (an advert, a DM). Only
        then does ``last_seen`` move; a sync from the radio, an import or an
        admin write leaves it as it is (T1: a reconnect gave every contact
        the same "last seen"). A new row that was not heard takes its last
        advert (if sane) rather than now. ``lastmod`` moves on every write."""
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
            # The device path: out_path_len None (not known) keeps the stored one
            'out_path': kwargs.get('out_path') or '',
            'out_path_len': kwargs.get('out_path_len'),
            'last_advert': kwargs.get('last_advert'),
            'adv_lat': adv_lat,
            'adv_lon': adv_lon,
            'source': kwargs.get('source', 'advert'),
            'is_protected': kwargs.get('is_protected', 0),
            'heard': 1 if heard else 0,
        }

        with self._connect() as conn:
            conn.execute(
                """INSERT INTO contacts (public_key, name, type, flags, out_path, out_path_len,
                       last_advert, adv_lat, adv_lon, source, is_protected, last_seen)
                   VALUES (:public_key, :name, COALESCE(:type, 0), COALESCE(:flags, 0),
                       :out_path, COALESCE(:out_path_len, 0),
                       :last_advert, :adv_lat, :adv_lon, :source, :is_protected,
                       CASE WHEN :heard = 0
                                 AND CAST(:last_advert AS INTEGER) > 1577836800
                                 AND CAST(:last_advert AS INTEGER) <= CAST(strftime('%s', 'now') AS INTEGER)
                            THEN datetime(CAST(:last_advert AS INTEGER), 'unixepoch')
                            ELSE datetime('now') END)
                   ON CONFLICT(public_key) DO UPDATE SET
                       name = CASE WHEN excluded.name != '' THEN excluded.name ELSE contacts.name END,
                       type = CASE WHEN :type IS NULL THEN contacts.type ELSE excluded.type END,
                       flags = CASE WHEN :flags IS NULL THEN contacts.flags ELSE excluded.flags END,
                       out_path = CASE WHEN :out_path_len IS NOT NULL OR excluded.out_path != '' THEN excluded.out_path ELSE contacts.out_path END,
                       out_path_len = COALESCE(:out_path_len, contacts.out_path_len),
                       last_advert = COALESCE(excluded.last_advert, contacts.last_advert),
                       adv_lat = COALESCE(excluded.adv_lat, contacts.adv_lat),
                       adv_lon = COALESCE(excluded.adv_lon, contacts.adv_lon),
                       last_seen = CASE WHEN :heard = 1 THEN datetime('now') ELSE contacts.last_seen END,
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

    def get_contacts_changed_since(self, since: int, margin: int = 5) -> Tuple[List[Dict], int]:
        """(rows whose ``lastmod`` is at ``since`` or later, the ``since`` of
        the next call), in the order of get_contacts(). Every write of a row
        sets ``lastmod`` (an advert or a DM heard, a sync, a flag). One-second
        resolution and writes committed a moment after their statement: the
        next ``since`` is this read's time less ``margin`` seconds, so a row
        may come twice but is never missed."""
        with self._connect() as conn:
            now = conn.execute("SELECT CAST(strftime('%s', 'now') AS INTEGER)").fetchone()[0]
            rows = conn.execute(
                "SELECT * FROM contacts WHERE lastmod >= datetime(?, 'unixepoch') "
                "ORDER BY last_seen DESC", (int(since),)).fetchall()
            return [dict(r) for r in rows], max(0, now - margin)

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

    def cleanup_facts(self, keys: Optional[List[str]] = None) -> Facts:
        """What the cleanup rules need (app/domain/contact_cleanup.py), in one
        read: every contact, or only ``keys`` (at most some hundred). A date
        SQLite cannot read is None. ``on_device`` is what is stored; days are
        days of the server's time zone."""
        where = f"WHERE public_key IN ({','.join('?' * len(keys))})" if keys is not None else ''
        with self._connect() as conn:
            def column(sql):
                return frozenset(r[0] for r in conn.execute(sql).fetchall())
            rows = conn.execute(f"""
                SELECT public_key, name, type, flags, source, is_protected, adv_lat, adv_lon,
                       CAST(last_advert AS INTEGER) AS advert,
                       CAST(strftime('%s', first_seen) AS INTEGER) AS first_ts,
                       CAST(strftime('%s', last_seen) AS INTEGER) AS last_ts,
                       date(first_seen, 'localtime') = date(last_seen, 'localtime')
                           AND date(last_seen, 'localtime') < date('now', 'localtime') AS one_day
                FROM contacts {where}""", tuple(keys or ())).fetchall()
            paths = conn.execute("SELECT DISTINCT path_hex, hash_size FROM contact_paths").fetchall()
            facts = Facts(
                now=conn.execute("SELECT CAST(strftime('%s', 'now') AS INTEGER)").fetchone()[0],
                with_messages=column("SELECT DISTINCT contact_pubkey FROM direct_messages "
                                     "WHERE contact_pubkey IS NOT NULL"),
                with_paths=column("SELECT DISTINCT contact_pubkey FROM contact_paths"),
                my_repeaters=column("SELECT lower(public_key) FROM repeaters"),
                rooms=column("SELECT public_key FROM rooms"),
                blocked=column("SELECT public_key FROM blocked_contacts"),
                ignored=column("SELECT public_key FROM ignored_contacts"),
                hops=hops_of((r[0], r[1]) for r in paths))
        for r in rows:
            position = advert_position(r['adv_lat'], r['adv_lon'])
            facts.nodes.append(Node(
                public_key=r['public_key'], name=r['name'] or '', type=r['type'] or 0,
                on_device=r['source'] == 'device', first_seen=r['first_ts'],
                last_seen=r['last_ts'], last_advert=r['advert'], one_day=bool(r['one_day']),
                position=None if position[0] is None else position,
                protected=bool(r['is_protected']),
                favourite=bool((r['flags'] or 0) & CONTACT_FLAG_FIELDS['favourite'])))
        return facts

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

    def set_contact_flags(self, public_key: str, flags: int) -> bool:
        """Store the flags byte the radio accepted (R15)."""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE contacts SET flags = ?, lastmod = datetime('now') WHERE public_key = ?",
                (int(flags) & 0xFF, public_key.lower()))
            return cursor.rowcount > 0

    def set_contact_out_path(self, public_key: str, out_path: str, out_path_len: int) -> bool:
        """Store the device path (J5): hops -1 = flood, 0 = direct."""
        with self._connect() as conn:
            cursor = conn.execute(
                """UPDATE contacts SET out_path = ?, out_path_len = ?, lastmod = datetime('now')
                   WHERE public_key = ?""", (out_path, int(out_path_len), public_key.lower()))
            return cursor.rowcount > 0

    def set_contact_state(self, public_key: str, protected: Optional[bool] = None,
                          ignored: Optional[bool] = None, blocked: Optional[bool] = None,
                          no_auto_flood: Optional[bool] = None) -> bool:
        """Set any of a contact's switches (None = unchanged) in one transaction;
        setting ignored clears blocked and the other way round. True when
        something changed."""
        pk = public_key.lower()
        with self._connect() as conn:
            if conn.execute("SELECT 1 FROM contacts WHERE public_key = ?", (pk,)).fetchone() is None:
                return False
            changed = 0
            for column, value in (('is_protected', protected), ('no_auto_flood', no_auto_flood)):
                if value is not None:
                    changed += conn.execute(
                        f"""UPDATE contacts SET {column} = ?, lastmod = datetime('now')
                            WHERE public_key = ? AND COALESCE({column}, 0) != ?""",
                        (int(value), pk, int(value))).rowcount
            for table, other, value in (('ignored_contacts', 'blocked_contacts', ignored),
                                        ('blocked_contacts', 'ignored_contacts', blocked)):
                if value is None:
                    continue
                gone = other if value else table
                changed += conn.execute(f"DELETE FROM {gone} WHERE public_key = ?", (pk,)).rowcount
                if value:
                    changed += conn.execute(
                        f"INSERT OR IGNORE INTO {table} (public_key) VALUES (?)", (pk,)).rowcount
            return changed > 0

    def get_blocked_contacts(self) -> List[Dict]:
        """{public_key, name} of the blocked contacts."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT b.public_key, c.name FROM blocked_contacts b
                   LEFT JOIN contacts c ON c.public_key = b.public_key
                   ORDER BY b.public_key""").fetchall()
            return [dict(r) for r in rows]

    def set_contact_protected(self, public_key: str, protected: bool) -> bool:
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE contacts SET is_protected = ?, lastmod = datetime('now') WHERE public_key = ?",
                (1 if protected else 0, public_key.lower())
            )
            return cursor.rowcount > 0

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

    def get_protected_keys(self) -> set:
        """Return set of public_keys that are protected."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT public_key FROM contacts WHERE is_protected = 1"
            ).fetchall()
            return {r['public_key'] for r in rows}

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
