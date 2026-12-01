"""What the radio said about itself at connect (docs/v3/api-v1-gaps.md G5).

``device.device_info``: JSON of the allowed DEVICE_INFO fields (model, firmware,
limits, path hash mode), so they can be read without the radio. Never the BLE
PIN: app/domain/device.py DEVICE_INFO_FIELDS.
"""

VERSION = 4
NAME = 'device_info'


def upgrade(conn):
    if 'device_info' not in [r[1] for r in conn.execute("PRAGMA table_info(device)")]:
        conn.execute("ALTER TABLE device ADD COLUMN device_info TEXT")
