"""Baseline of the per-radio database: the v2 schema plus every ALTER v2 made.

The schema script (0001_baseline.sql, formerly app/schema.sql) and the column
ALTERs / path dedupe below are moved verbatim from Database._init_db (R4).
All of it is idempotent, and REAPPLY keeps it running on every open, as
before, until 3.0 freezes the baseline; later changes become 0002 and up.
"""

import logging
import sqlite3
from pathlib import Path

from app.storage.migrations.runner import run_script

logger = logging.getLogger(__name__)

VERSION = 1
NAME = 'baseline'
REAPPLY = True

SCHEMA_FILE = Path(__file__).with_name('0001_baseline.sql')


def upgrade(conn):
    run_script(conn, SCHEMA_FILE.read_text(encoding='utf-8'))
    _run_migrations(conn)


def _run_migrations(conn):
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

    # Stable channel ids (R12): columns, index, backfill
    _add_channel_ids(conn)

    # Configured paths used to allow exact duplicates - the same route
    # could be added twice from the Add Path dialog or imported again
    # from the device, in Contacts and in My Repeaters alike.
    _dedupe_contact_paths(conn)

def _dedupe_contact_paths(conn):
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


def _add_channel_ids(conn):
    """channels.channel_id and channel_messages.channel_id (stage 3, R12).

    A message without an id gets the one of the channel its slot holds now,
    which is the best a file without history of slot changes can say. On every
    open, because 2.x may have written to the file since (a rollback in place).
    Each message is tried once (the highest id tried is in sync_state): one
    whose slot was empty then must not join a channel put there later.
    """
    from app.domain.ids import channel_id

    ch_cols = {r[1] for r in conn.execute("PRAGMA table_info(channels)").fetchall()}
    if 'channel_id' not in ch_cols:
        conn.execute("ALTER TABLE channels ADD COLUMN channel_id TEXT")
        logger.info("Migration: added channels.channel_id column")
    cm_cols = {r[1] for r in conn.execute("PRAGMA table_info(channel_messages)").fetchall()}
    if 'channel_id' not in cm_cols:
        conn.execute("ALTER TABLE channel_messages ADD COLUMN channel_id TEXT")
        logger.info("Migration: added channel_messages.channel_id column")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_cm_channel_id "
                 "ON channel_messages(channel_id, timestamp)")

    # The event log's id (R12): a cursor names the file it came from
    conn.execute("INSERT OR IGNORE INTO sync_state (key, value) "
                 "VALUES ('log_id', lower(hex(randomblob(8))))")

    state = {row[0]: row[1] for row in conn.execute(
        "SELECT key, value FROM sync_state WHERE key IN "
        "('channel_ids_backfilled', 'channel_ids_backfilled_to')").fetchall()}
    first = 'channel_ids_backfilled' not in state
    top = conn.execute("SELECT COALESCE(MAX(id), 0) FROM channel_messages").fetchone()[0]
    tried = int(state.get('channel_ids_backfilled_to') or 0)

    updated = 0
    for idx, name, secret, stored in conn.execute(
            "SELECT idx, name, secret, channel_id FROM channels").fetchall():
        # Not ``stored``: 2.x changes a slot's channel without it, and the next
        # radio sync (upsert_channel) turns that into the proper events.
        cid = channel_id(secret, name)
        if cid is None:
            continue
        if stored is None:
            conn.execute("UPDATE channels SET channel_id = ? WHERE idx = ?", (cid, idx))
        if top > tried:
            updated += conn.execute(
                "UPDATE channel_messages SET channel_id = ? "
                "WHERE channel_id IS NULL AND channel_idx = ? AND id > ?",
                (cid, idx, tried)).rowcount
    if top > tried or first:
        conn.executemany("INSERT OR REPLACE INTO sync_state (key, value) VALUES (?, ?)",
                         [('channel_ids_backfilled', '1'),
                          ('channel_ids_backfilled_to', str(max(top, tried)))])
    if updated:
        logger.info(f"Migration: channel ids on {updated} channel messages")
    if updated and not first:
        # No event announced these messages: a new log id makes clients with
        # a cursor of this file resync.
        conn.execute("UPDATE sync_state SET value = lower(hex(randomblob(8))) "
                     "WHERE key = 'log_id'")
