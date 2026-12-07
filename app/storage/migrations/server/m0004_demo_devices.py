"""Server database v4: devices that joined the public demo (API revision 6).

``paired_via`` gains ``'demo'``: a viewer token handed out by
``POST /api/v1/auth/demo-device`` while MC_DEMO is on. Such rows expire when
unused and are pruned when there are too many (app/auth/service.py).

SQLite cannot change a CHECK constraint, so the table is rebuilt. The runner
migrates with foreign keys on, so dropping the old table nulls
``pairing_codes.device_id`` (ON DELETE SET NULL): those links are saved first
and put back. The AUTOINCREMENT counter is carried over too, so no new device
ever gets the id of a revoked one (ids name callers: ``device:<id>``).
"""

VERSION = 4
NAME = 'demo_devices'


def upgrade(conn):
    row = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'devices'").fetchone()
    seq = row[0] if row else None
    links = conn.execute("SELECT code_hash, device_id FROM pairing_codes "
                         "WHERE device_id IS NOT NULL").fetchall()
    conn.execute("""
        CREATE TABLE devices_v4 (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            name            TEXT NOT NULL,
            role            TEXT NOT NULL CHECK (role IN ('owner', 'viewer')),
            token_hash      TEXT NOT NULL UNIQUE CHECK (length(token_hash) = 64),
            paired_via      TEXT NOT NULL CHECK (paired_via IN ('code', 'password', 'demo')),
            created_at      INTEGER NOT NULL,
            last_seen_at    INTEGER,
            last_seen_ip    TEXT,
            user_agent      TEXT,
            notify_enabled  INTEGER NOT NULL DEFAULT 1 CHECK (notify_enabled IN (0, 1)),
            notify_sound    INTEGER NOT NULL DEFAULT 1 CHECK (notify_sound IN (0, 1)),
            -- A demo device may only ever be a viewer.
            CHECK (paired_via != 'demo' OR role = 'viewer')
        )""")
    cols = ('id, name, role, token_hash, paired_via, created_at, last_seen_at, '
            'last_seen_ip, user_agent, notify_enabled, notify_sound')
    conn.execute(f"INSERT INTO devices_v4 ({cols}) SELECT {cols} FROM devices")
    conn.execute("DROP TABLE devices")
    conn.execute("ALTER TABLE devices_v4 RENAME TO devices")
    conn.execute("CREATE INDEX devices_demo_seen ON devices(paired_via, last_seen_at)")
    for code_hash, device_id in links:
        conn.execute("UPDATE pairing_codes SET device_id = ? WHERE code_hash = ?",
                     (device_id, code_hash))
    if seq is not None:
        conn.execute("UPDATE sqlite_sequence SET seq = MAX(seq, ?) WHERE name = 'devices'", (seq,))
        if conn.execute("SELECT changes()").fetchone()[0] == 0:
            conn.execute("INSERT INTO sqlite_sequence (name, seq) VALUES ('devices', ?)", (seq,))
