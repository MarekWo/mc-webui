"""Observer broker presets (app/observer_auth.py PRESETS).

``observer_brokers.preset``: preset id, NULL for a broker the user typed in.
A preset decides host, port, transport, TLS and token auth in code.
"""

VERSION = 5
NAME = 'observer_broker_preset'


def upgrade(conn):
    if 'preset' not in [r[1] for r in conn.execute("PRAGMA table_info(observer_brokers)")]:
        conn.execute("ALTER TABLE observer_brokers ADD COLUMN preset TEXT")
