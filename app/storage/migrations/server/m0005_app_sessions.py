"""Server database v5: web sessions opened by a paired app (API revision 8).

``POST /api/v1/auth/web-session-code`` + ``/auth/app-signin`` turn a device
token into a browser session for the app's built-in web view. Such a session
names its device: it has the device's role (read from the device row at every
lookup, so a role change bites at once) and ends with the device. Owner
password sessions keep ``device_id`` NULL.

ADD COLUMN with a REFERENCES clause needs a NULL default, which is what we
want. The service also deletes a device's sessions itself in the same writer
job, so nothing depends on the foreign-key pragma.
"""

VERSION = 5
NAME = 'app_sessions'


def upgrade(conn):
    conn.execute("ALTER TABLE web_sessions ADD COLUMN device_id INTEGER "
                 "REFERENCES devices(id) ON DELETE CASCADE")
    conn.execute("CREATE INDEX web_sessions_device ON web_sessions(device_id)")
