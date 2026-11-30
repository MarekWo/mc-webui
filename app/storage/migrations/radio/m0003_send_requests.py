"""Idempotent sends (docs/v3/api-v1-gaps.md J1).

``send_requests``: what a client's own id of a send became. ``state`` is
'sending' (the boot named is at it), 'sent' (``message`` is cm:<n> / dm:<n>)
or 'unknown' (the radio never answered: it may be on air). Kept a week.
"""

VERSION = 3
NAME = 'send_requests'


def upgrade(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS send_requests (
            caller       TEXT NOT NULL,       -- principal key (device:<id>, session:...)
            client_id    TEXT NOT NULL,
            conversation TEXT NOT NULL,
            text_hash    TEXT NOT NULL,       -- sha256 of the trimmed text
            state        TEXT NOT NULL CHECK (state IN ('sending', 'sent', 'unknown')),
            boot_id      TEXT NOT NULL,
            message      TEXT,
            created_at   INTEGER NOT NULL,
            PRIMARY KEY (caller, client_id)
        )""")
