"""Room servers (stage 3, R18): per-room settings and the author of a room post.

- ``rooms``: one row per room server the owner configured. ``password`` is
  sealed at rest like repeater passwords (LABEL_ROOM_PASSWORD); ``viewers``
  is what viewer devices may do with the room (hidden / read / post).
- ``direct_messages.author_prefix``: a room pushes stored posts as txt_type 2
  (signed plain) DMs from the room itself; the 4-byte author key prefix
  (meshcore ``signature``, 8 hex) was kept only in raw_json until now and is
  backfilled from there. On every open (REAPPLY; all of it is idempotent):
  2.x may have stored posts in the file since (a rollback in place).
"""

import logging

logger = logging.getLogger(__name__)

VERSION = 2
NAME = 'rooms'
REAPPLY = True


def upgrade(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS rooms (
            public_key           TEXT PRIMARY KEY
                                 CHECK (length(public_key) = 64
                                        AND public_key = lower(public_key)),
            password             TEXT,            -- sealed (enc:v1:...), NULL = none saved
            auto_login           INTEGER NOT NULL DEFAULT 0 CHECK (auto_login IN (0, 1)),
            viewers              TEXT NOT NULL DEFAULT 'hidden'
                                 CHECK (viewers IN ('hidden', 'read', 'post')),
            muted                INTEGER NOT NULL DEFAULT 0 CHECK (muted IN (0, 1)),
            last_login_at        INTEGER,         -- unix epoch (server clock)
            last_login_role      TEXT,            -- app.domain.rooms.ROLES
            last_login_server_ts INTEGER,         -- the room's clock at that login
            created_at           INTEGER NOT NULL DEFAULT (strftime('%s', 'now'))
        )""")

    columns = {r[1] for r in conn.execute("PRAGMA table_info(direct_messages)").fetchall()}
    first = 'author_prefix' not in columns
    if first:
        conn.execute("ALTER TABLE direct_messages ADD COLUMN author_prefix TEXT")
    filled = conn.execute(
        """UPDATE direct_messages
              SET author_prefix = lower(json_extract(raw_json, '$.signature'))
            WHERE txt_type = 2 AND author_prefix IS NULL
              AND CASE WHEN json_valid(raw_json)
                       THEN json_type(raw_json, '$.signature') END = 'text'
              AND CASE WHEN json_valid(raw_json)
                       THEN json_extract(raw_json, '$.signature') END <> ''""").rowcount
    if filled:
        logger.info(f"Migration: author prefix on {filled} room post(s)")
    if filled and not first:
        # As in 0001: no event announced these, clients with a cursor resync
        conn.execute("UPDATE sync_state SET value = lower(hex(randomblob(8))) "
                     "WHERE key = 'log_id'")
