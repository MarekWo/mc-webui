"""Whether an own channel message was heard back (T25, /api/v1 revision 13).

``channel_messages.echo_state``: NULL (incoming, or sent before this), 'waiting'
(sent, no repeater echo yet), 'resent' (put on air again, checking again),
'heard' (a repeater echo came back) or 'failed' (no echo after the checks).
``channel_messages.auto_resent``: 1 once the server resent it by itself.
"""

VERSION = 6
NAME = 'echo_state'


def upgrade(conn):
    columns = [r[1] for r in conn.execute("PRAGMA table_info(channel_messages)")]
    if 'echo_state' not in columns:
        conn.execute("ALTER TABLE channel_messages ADD COLUMN echo_state TEXT")
    if 'auto_resent' not in columns:
        conn.execute("ALTER TABLE channel_messages ADD COLUMN auto_resent INTEGER NOT NULL DEFAULT 0")
