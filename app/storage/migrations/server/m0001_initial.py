"""Server database v1: instance metadata and the registry of radios served.

Owner, devices, client settings and sync cursors arrive with the items that
use them (R13, R17, R12) as 0002 and up.
"""

VERSION = 1
NAME = 'initial'


def upgrade(conn):
    conn.execute("""
        CREATE TABLE server_meta (
            key     TEXT PRIMARY KEY,
            value   TEXT NOT NULL
        )""")
    conn.execute("INSERT INTO server_meta (key, value) VALUES ('schema_created_at', datetime('now'))")
    conn.execute("""
        CREATE TABLE radios (
            public_key          TEXT PRIMARY KEY CHECK (length(public_key) = 64),
            db_file             TEXT NOT NULL UNIQUE,   -- file name in the radio database directory
            name                TEXT,
            first_seen_at       INTEGER NOT NULL,       -- unix seconds
            last_connected_at   INTEGER NOT NULL
        )""")
