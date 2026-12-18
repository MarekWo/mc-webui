"""Copies of an incoming DM's packet heard by the radio (T23, /api/v1 revision 13).

``echoes.dm_id``: the incoming direct message a heard TXT_MSG frame belongs to
(correlated in DeviceManager), NULL for channel echoes. ``echoes.rssi``: the
RSSI of the copy (RX_LOG_DATA), also for channel echoes from now on.
"""

VERSION = 7
NAME = 'dm_echoes'


def upgrade(conn):
    columns = [r[1] for r in conn.execute("PRAGMA table_info(echoes)")]
    if 'dm_id' not in columns:
        conn.execute("ALTER TABLE echoes ADD COLUMN dm_id INTEGER "
                     "REFERENCES direct_messages(id) ON DELETE SET NULL")
    if 'rssi' not in columns:
        conn.execute("ALTER TABLE echoes ADD COLUMN rssi INTEGER")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_echoes_dm_id ON echoes(dm_id)")
