"""Owner, devices, web sessions, pairing codes and server settings (m0002).

Plain values in, plain dicts out: hashing and policy live in app/auth. Every
write runs on the server DB writer; check-then-write sequences (first
password, pairing-code consumption) are one writer job each, so two racing
requests cannot both win.
"""

from typing import Dict, List, Optional

from app.storage.connection import ConnectionProvider


class AuthRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _write(self, fn, *args):
        writer = self._provider.writer
        return writer.call(fn, *args) if writer is not None else fn(*args)

    def _write_async(self, fn, *args):
        """Fire-and-forget (last-seen touches); never waited for."""
        writer = self._provider.writer
        if writer is None:
            fn(*args)
            return
        writer.submit(fn, *args)

    def _one(self, sql, args=()) -> Optional[Dict]:
        with self._provider.transaction() as conn:
            row = conn.execute(sql, args).fetchone()
            return dict(row) if row else None

    def _all(self, sql, args=()) -> List[Dict]:
        with self._provider.transaction() as conn:
            return [dict(r) for r in conn.execute(sql, args)]

    # ------------------------------------------------------------ owner

    def get_owner(self) -> Optional[Dict]:
        return self._one("SELECT password_hash, password_set_at, password_source FROM owner WHERE id = 1")

    def create_owner(self, password_hash: str, source: str, at: int) -> bool:
        """Insert the first password; False when one already exists."""
        return self._write(self._create_owner, password_hash, source, at)

    def _create_owner(self, password_hash, source, at):
        with self._provider.transaction() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO owner (id, password_hash, password_set_at, password_source) "
                "VALUES (1, ?, ?, ?)", (password_hash, at, source))
            return cur.rowcount == 1

    def set_owner(self, password_hash: str, source: str, at: int,
                  keep_session_hash: Optional[str] = None) -> int:
        """Replace the password and end every web session except ``keep``.
        Returns the number of sessions ended."""
        return self._write(self._set_owner, password_hash, source, at, keep_session_hash)

    def _set_owner(self, password_hash, source, at, keep):
        with self._provider.transaction() as conn:
            conn.execute(
                """INSERT INTO owner (id, password_hash, password_set_at, password_source)
                   VALUES (1, ?, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET password_hash = excluded.password_hash,
                       password_set_at = excluded.password_set_at,
                       password_source = excluded.password_source""",
                (password_hash, at, source))
            return conn.execute("DELETE FROM web_sessions WHERE id_hash IS NOT ?",
                                (keep,)).rowcount

    # ------------------------------------------------------------ web sessions

    def create_session(self, id_hash: str, at: int, expires_at: int,
                       ip: Optional[str], user_agent: Optional[str],
                       device_id: Optional[int] = None, keep: int = 0):
        """``device_id``: the paired device this session was opened from (m0005);
        with ``keep`` > 0 only that many of its sessions stay (the newest, this
        one included). Returns the hashes of the sessions dropped to make room,
        or None when the device no longer exists (nothing is written)."""
        return self._write(self._create_session, id_hash, at, expires_at, ip, user_agent,
                           device_id, keep)

    def _create_session(self, id_hash, at, expires_at, ip, ua, device_id, keep):
        with self._provider.transaction() as conn:
            if device_id is not None and conn.execute(
                    "SELECT 1 FROM devices WHERE id = ?", (device_id,)).fetchone() is None:
                return None
            conn.execute(
                "INSERT INTO web_sessions (id_hash, created_at, last_seen_at, expires_at, ip, "
                "user_agent, device_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (id_hash, at, at, expires_at, ip, ua, device_id))
            dropped = []
            if device_id is not None and keep > 0:
                dropped = [r[0] for r in conn.execute(
                    "SELECT id_hash FROM web_sessions WHERE device_id = ? AND id_hash != ? "
                    "ORDER BY created_at DESC, rowid DESC LIMIT -1 OFFSET ?",
                    (device_id, id_hash, keep - 1)).fetchall()]
                for h in dropped:
                    conn.execute("DELETE FROM web_sessions WHERE id_hash = ?", (h,))
            return dropped

    def get_session(self, id_hash: str) -> Optional[Dict]:
        """The session row plus ``device_role`` and ``device_paired_via`` of its
        device (NULL for an owner password session)."""
        return self._one(
            "SELECT s.*, d.role AS device_role, d.paired_via AS device_paired_via, "
            "d.last_seen_at AS device_last_seen_at, d.created_at AS device_created_at "
            "FROM web_sessions s LEFT JOIN devices d ON d.id = s.device_id "
            "WHERE s.id_hash = ?", (id_hash,))

    def list_sessions(self, now: int) -> List[Dict]:
        return self._all("SELECT * FROM web_sessions WHERE expires_at > ? ORDER BY last_seen_at DESC",
                         (now,))

    def touch_session(self, id_hash: str, at: int, expires_at: int) -> None:
        self._write_async(self._touch_session, id_hash, at, expires_at)

    def _touch_session(self, id_hash, at, expires_at):
        with self._provider.transaction() as conn:
            conn.execute("UPDATE web_sessions SET last_seen_at = ?, expires_at = ? WHERE id_hash = ?",
                         (at, expires_at, id_hash))

    def delete_session(self, id_hash: str) -> int:
        return self._write(self._delete_sessions, id_hash, None)

    def delete_sessions(self, except_hash: Optional[str] = None) -> int:
        return self._write(self._delete_sessions, None, except_hash)

    def _delete_sessions(self, only, keep):
        with self._provider.transaction() as conn:
            if only is not None:
                return conn.execute("DELETE FROM web_sessions WHERE id_hash = ?", (only,)).rowcount
            return conn.execute("DELETE FROM web_sessions WHERE id_hash IS NOT ?", (keep,)).rowcount

    def purge_expired(self, now: int) -> int:
        return self._write(self._purge_expired, now)

    def _purge_expired(self, now):
        with self._provider.transaction() as conn:
            n = conn.execute("DELETE FROM web_sessions WHERE expires_at <= ?", (now,)).rowcount
            n += conn.execute("DELETE FROM pairing_codes WHERE expires_at <= ? AND used_at IS NULL",
                              (now,)).rowcount
            # Used codes are kept a day for the "paired" confirmation, then go.
            n += conn.execute("DELETE FROM pairing_codes WHERE used_at IS NOT NULL AND used_at <= ?",
                              (now - 86400,)).rowcount
            return n

    # ------------------------------------------------------------ devices

    def create_device(self, name: str, role: str, token_hash: str, paired_via: str, at: int,
                      ip: Optional[str] = None, user_agent: Optional[str] = None) -> int:
        return self._write(self._create_device, name, role, token_hash, paired_via, at, ip, user_agent)

    @staticmethod
    def _insert_device(conn, name, role, token_hash, paired_via, at, ip, ua):
        cur = conn.execute(
            """INSERT INTO devices (name, role, token_hash, paired_via, created_at,
                                    last_seen_at, last_seen_ip, user_agent)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (name, role, token_hash, paired_via, at, at, ip, ua))
        return cur.lastrowid

    def _create_device(self, name, role, token_hash, paired_via, at, ip, ua):
        with self._provider.transaction() as conn:
            return self._insert_device(conn, name, role, token_hash, paired_via, at, ip, ua)

    # -- demo devices (m0004) -------------------------------------------------

    def create_demo_device(self, name: str, token_hash: str, at: int, idle_before: int,
                           cap: int, ip: Optional[str] = None,
                           user_agent: Optional[str] = None):
        """Drop demo devices unused since ``idle_before``, make room under
        ``cap`` by dropping the least recently used, then add a viewer, all in
        one writer job. Returns (device_id, ids dropped)."""
        return self._write(self._create_demo_device, name, token_hash, at, idle_before,
                           cap, ip, user_agent)

    def _create_demo_device(self, name, token_hash, at, idle_before, cap, ip, ua):
        with self._provider.transaction() as conn:
            dropped = self._drop_demo(conn, idle_before)
            count = conn.execute(
                "SELECT COUNT(*) FROM devices WHERE paired_via = 'demo'").fetchone()[0]
            if count >= cap:
                rows = conn.execute(
                    "SELECT id FROM devices WHERE paired_via = 'demo' "
                    "ORDER BY COALESCE(last_seen_at, created_at), id LIMIT ?",
                    (count - cap + 1,)).fetchall()
                for (device_id,) in rows:
                    self._delete_device_row(conn, device_id)
                    dropped.append(device_id)
            device_id = self._insert_device(conn, name, 'viewer', token_hash, 'demo', at, ip, ua)
            return device_id, dropped

    def purge_demo_devices(self, idle_before: Optional[int] = None) -> List[int]:
        """Delete demo devices unused since ``idle_before`` (None: all of them).
        Returns their ids."""
        return self._write(self._purge_demo, idle_before)

    def _purge_demo(self, idle_before):
        with self._provider.transaction() as conn:
            return self._drop_demo(conn, idle_before)

    @staticmethod
    def _drop_demo(conn, idle_before) -> List[int]:
        if idle_before is None:
            sql, args = "SELECT id FROM devices WHERE paired_via = 'demo'", ()
        else:
            sql = ("SELECT id FROM devices WHERE paired_via = 'demo' "
                   "AND COALESCE(last_seen_at, created_at) < ?")
            args = (idle_before,)
        ids = [r[0] for r in conn.execute(sql, args).fetchall()]
        for device_id in ids:
            AuthRepository._delete_device_row(conn, device_id)
        return ids

    @staticmethod
    def _delete_device_row(conn, device_id) -> int:
        """A device and the web sessions opened from it (m0005), together."""
        conn.execute("DELETE FROM web_sessions WHERE device_id = ?", (device_id,))
        return conn.execute("DELETE FROM devices WHERE id = ?", (device_id,)).rowcount

    def device_by_token(self, token_hash: str) -> Optional[Dict]:
        return self._one("SELECT * FROM devices WHERE token_hash = ?", (token_hash,))

    def get_device(self, device_id: int) -> Optional[Dict]:
        return self._one("SELECT * FROM devices WHERE id = ?", (device_id,))

    def list_devices(self) -> List[Dict]:
        return self._all("SELECT * FROM devices ORDER BY created_at")

    def update_device(self, device_id: int, name: Optional[str] = None,
                      role: Optional[str] = None) -> bool:
        return self._write(self._update_device, device_id, name, role)

    def _update_device(self, device_id, name, role):
        with self._provider.transaction() as conn:
            cur = conn.execute(
                "UPDATE devices SET name = COALESCE(?, name), role = COALESCE(?, role) WHERE id = ?",
                (name, role, device_id))
            return cur.rowcount == 1

    def set_device_notify(self, device_id: int, enabled: Optional[bool] = None,
                          sound: Optional[bool] = None) -> bool:
        """Per-device notification settings (m0003); None keeps a value."""
        return self._write(self._set_device_notify, device_id,
                           None if enabled is None else int(bool(enabled)),
                           None if sound is None else int(bool(sound)))

    def _set_device_notify(self, device_id, enabled, sound):
        with self._provider.transaction() as conn:
            cur = conn.execute(
                "UPDATE devices SET notify_enabled = COALESCE(?, notify_enabled), "
                "notify_sound = COALESCE(?, notify_sound) WHERE id = ?",
                (enabled, sound, device_id))
            return cur.rowcount == 1

    def touch_device(self, device_id: int, at: int, ip: Optional[str]) -> None:
        self._write_async(self._touch_device, device_id, at, ip)

    def _touch_device(self, device_id, at, ip):
        with self._provider.transaction() as conn:
            conn.execute("UPDATE devices SET last_seen_at = ?, last_seen_ip = ? WHERE id = ?",
                         (at, ip, device_id))

    def delete_device(self, device_id: int) -> bool:
        return self._write(self._delete_devices, device_id)

    def delete_all_devices(self) -> int:
        return self._write(self._delete_devices, None)

    def _delete_devices(self, device_id):
        with self._provider.transaction() as conn:
            if device_id is None:
                conn.execute("DELETE FROM web_sessions WHERE device_id IS NOT NULL")
                return conn.execute("DELETE FROM devices").rowcount
            return self._delete_device_row(conn, device_id) == 1

    # ------------------------------------------------------------ pairing codes

    def replace_pairing_code(self, code_hash: str, role: str, device_name: Optional[str],
                             at: int, expires_at: int) -> None:
        """One active code at a time: unused older codes are dropped."""
        self._write(self._replace_pairing_code, code_hash, role, device_name, at, expires_at)

    def _replace_pairing_code(self, code_hash, role, device_name, at, expires_at):
        with self._provider.transaction() as conn:
            conn.execute("DELETE FROM pairing_codes WHERE used_at IS NULL")
            conn.execute(
                "INSERT INTO pairing_codes (code_hash, role, device_name, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?)", (code_hash, role, device_name, at, expires_at))

    def latest_pairing_code(self) -> Optional[Dict]:
        return self._one("SELECT * FROM pairing_codes ORDER BY created_at DESC, rowid DESC LIMIT 1")

    def cancel_pairing_codes(self) -> int:
        return self._write(self._cancel_pairing_codes)

    def _cancel_pairing_codes(self):
        with self._provider.transaction() as conn:
            return conn.execute("DELETE FROM pairing_codes WHERE used_at IS NULL").rowcount

    def consume_pairing_code(self, code_hash: str, now: int, device_name: Optional[str],
                             token_hash: str, ip: Optional[str], user_agent: Optional[str]) -> Optional[Dict]:
        """Use a valid code and create its device in one job.
        Returns {device_id, role, name} or None (unknown, used or expired)."""
        return self._write(self._consume_pairing_code, code_hash, now, device_name,
                           token_hash, ip, user_agent)

    def _consume_pairing_code(self, code_hash, now, device_name, token_hash, ip, ua):
        with self._provider.transaction() as conn:
            row = conn.execute(
                "SELECT role, device_name FROM pairing_codes "
                "WHERE code_hash = ? AND used_at IS NULL AND expires_at > ?",
                (code_hash, now)).fetchone()
            if row is None:
                return None
            name = (device_name or row['device_name'] or 'Device').strip()[:64] or 'Device'
            device_id = self._insert_device(conn, name, row['role'], token_hash, 'code',
                                            now, ip, ua)
            conn.execute("UPDATE pairing_codes SET used_at = ?, device_id = ? WHERE code_hash = ?",
                         (now, device_id, code_hash))
            return {'device_id': device_id, 'role': row['role'], 'name': name}

    # ------------------------------------------------------------ settings

    def get_setting(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self._one("SELECT value FROM server_settings WHERE key = ?", (key,))
        return row['value'] if row else default

    def set_setting(self, key: str, value: str) -> None:
        self._write(self._set_setting, key, value)

    def _set_setting(self, key, value):
        with self._provider.transaction() as conn:
            conn.execute(
                "INSERT INTO server_settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
