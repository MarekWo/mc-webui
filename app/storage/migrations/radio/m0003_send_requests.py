"""Idempotent sends (docs/v3/api-v1-gaps.md J1).

``send_requests``: what a client's own id of a send became. ``state`` is
'sending' (the boot named is at it), 'sent' (``message`` is cm:<n> / dm:<n>),
'refused' (by the radio) or 'unknown' (it never answered: it may be on air).
How long rows stay: app/storage/radio_db/send_requests.py.
"""

VERSION = 3
NAME = 'send_requests'


def upgrade(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS send_requests (
            caller       TEXT NOT NULL,       -- device:<id>, session:..., auth_off@<address>
            client_id    TEXT NOT NULL,
            conversation TEXT NOT NULL,
            text_hash    TEXT NOT NULL,       -- sha256 of the trimmed text
            state        TEXT NOT NULL CHECK (state IN ('sending', 'sent', 'refused', 'unknown')),
            boot_id      TEXT NOT NULL,
            message      TEXT,
            created_at   INTEGER NOT NULL,
            PRIMARY KEY (caller, client_id)
        )""")
