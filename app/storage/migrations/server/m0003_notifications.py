"""Server database v3: per-device notification settings (R17).

Audit section 13 answer 3: the master notification switch and the sound are
per device and live with the device token. Shared state (profiles, the
profile per channel, channel mute) stays in the radio database.
"""

VERSION = 3
NAME = 'notifications'


def upgrade(conn):
    conn.execute("ALTER TABLE devices ADD COLUMN notify_enabled INTEGER NOT NULL DEFAULT 1 "
                 "CHECK (notify_enabled IN (0, 1))")
    conn.execute("ALTER TABLE devices ADD COLUMN notify_sound INTEGER NOT NULL DEFAULT 1 "
                 "CHECK (notify_sound IN (0, 1))")
