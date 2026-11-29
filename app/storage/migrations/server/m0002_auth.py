"""Server database v2: owner password, paired devices, web sessions, pairing
codes and server-wide settings (R13, ADR-003 section 2).

Every credential is stored as a hash: the owner password as Argon2id, device
tokens, session ids and pairing codes as SHA-256 of a random value.
"""

VERSION = 2
NAME = 'auth'


def upgrade(conn):
    conn.execute("""
        CREATE TABLE owner (
            id                  INTEGER PRIMARY KEY CHECK (id = 1),
            password_hash       TEXT NOT NULL,
            password_set_at     INTEGER NOT NULL,
            password_source     TEXT NOT NULL CHECK (password_source IN ('setup', 'env', 'cli', 'ui'))
        )""")
    conn.execute("""
        CREATE TABLE devices (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            name            TEXT NOT NULL,
            role            TEXT NOT NULL CHECK (role IN ('owner', 'viewer')),
            token_hash      TEXT NOT NULL UNIQUE CHECK (length(token_hash) = 64),
            paired_via      TEXT NOT NULL CHECK (paired_via IN ('code', 'password')),
            created_at      INTEGER NOT NULL,
            last_seen_at    INTEGER,
            last_seen_ip    TEXT,
            user_agent      TEXT
        )""")
    conn.execute("""
        CREATE TABLE web_sessions (
            id_hash         TEXT PRIMARY KEY CHECK (length(id_hash) = 64),
            created_at      INTEGER NOT NULL,
            last_seen_at    INTEGER NOT NULL,
            expires_at      INTEGER NOT NULL,
            ip              TEXT,
            user_agent      TEXT
        )""")
    conn.execute("CREATE INDEX web_sessions_expires ON web_sessions(expires_at)")
    conn.execute("""
        CREATE TABLE pairing_codes (
            code_hash       TEXT PRIMARY KEY CHECK (length(code_hash) = 64),
            role            TEXT NOT NULL CHECK (role IN ('owner', 'viewer')),
            device_name     TEXT,
            created_at      INTEGER NOT NULL,
            expires_at      INTEGER NOT NULL,
            used_at         INTEGER,
            device_id       INTEGER REFERENCES devices(id) ON DELETE SET NULL
        )""")
    conn.execute("""
        CREATE TABLE server_settings (
            key     TEXT PRIMARY KEY,
            value   TEXT NOT NULL
        )""")
