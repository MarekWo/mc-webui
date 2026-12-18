"""Reads behind /api/v1 (R16): conversations, message pages, batch lookups.

Every query names its columns (never ``SELECT *``), so wire bytes, raw JSON
and channel secrets cannot reach a client through here; app/api/v1/dto.py
shapes the rows.

- Message pages are keyset-paged on ``(timestamp, id)``: stable while new
  messages arrive, no OFFSET.
- Messages of blocked senders are filtered in SQL, before LIMIT, and left out
  of unread counts and last messages too (2.x hides them the same way): a
  channel message by sender name (a blocked contact's name or a blocked name),
  a DM by its contact's key. Own channel messages are never hidden, whatever
  the radio is called: who sent one always finds it.
- What a channel message's packet tells (hops, hash, region, echo count)
  comes from app/services/message_meta.py, which may need the channel key.
- A DM read marker is the newest of ``dm_pk_<key>`` and ``dm_pk_<12-hex
  prefix>`` (2.x wrote those).
"""

import json
import re
from typing import Dict, List, Optional, Tuple

from app.storage.connection import ConnectionProvider

BLOCKED_NAMES = """(SELECT c.name FROM blocked_contacts bc
                     JOIN contacts c ON bc.public_key = c.public_key WHERE c.name != ''
                   UNION SELECT name FROM blocked_names)"""

CM_COLUMNS = """m.id, m.channel_id, m.sender, m.content, m.timestamp, m.sender_timestamp,
    m.is_own, m.txt_type, m.snr, m.path_len, m.echo_state, m.auto_resent"""

# The newest ACK of a DM, of any of its attempts. By dm_id: a code is four
# bytes and comes back for other messages (an ACK without dm_id is nobody's).
ACK = ("(SELECT k.{col} FROM acks k WHERE k.dm_id = d.id "
       "ORDER BY k.received_at DESC, k.id DESC LIMIT 1)")

def sender_prefix_sql(t: str = 'd') -> str:
    """The sender key prefix (12 hex) of an incoming DM stored without a
    contact, from the received event in raw_json; NULL for any other row.
    The inner CASE keeps json_extract away from text that is not JSON (one
    such row must not break a whole list)."""
    raw = f"{t}.raw_json"
    value = f"json_extract({raw}, '$.pubkey_prefix')"
    return (f"(CASE WHEN {t}.contact_pubkey IS NULL AND {t}.direction = 'in' "
            f"AND json_valid({raw}) THEN (CASE WHEN json_type({raw}, '$.pubkey_prefix') = 'text' "
            f"AND lower({value}) GLOB '{'[0-9a-f]' * 12}' THEN lower({value}) END) END)")


SENDER_PREFIX = sender_prefix_sql('d')

DM_COLUMNS = f"{SENDER_PREFIX} AS sender_prefix, " + """d.id, d.contact_pubkey, d.direction, d.content, d.timestamp, d.sender_timestamp,
    d.txt_type, d.snr, d.path_len, d.delivery_status, d.delivery_attempt,
    d.delivery_max_attempts, d.delivery_path, d.delivery_path_hash_size, d.author_prefix,
    (d.pkt_payload IS NOT NULL) AS has_packet,
    """ + f"""{ACK.format(col='id')} AS ack_id, {ACK.format(col='snr')} AS ack_snr,
    {ACK.format(col='route_type')} AS ack_route,
    (SELECT pc.type FROM contacts pc WHERE pc.public_key = d.contact_pubkey) AS peer_type"""

# attention_count looks at no more than this many unread messages per channel
UNREAD_TEXTS_CAP = 500

CM_VISIBLE = f"(m.is_own = 1 OR m.sender NOT IN {BLOCKED_NAMES})"
DM_VISIBLE = "d.contact_pubkey NOT IN (SELECT public_key FROM blocked_contacts)"
# Viewers see chats only: a DM with a repeater, room or sensor is an admin
# channel (a plain text to a repeater is a CLI command, its reply the output)
CHAT_CONTACT = "EXISTS (SELECT 1 FROM contacts cc WHERE cc.public_key = {pk} AND cc.type = 1)"
DM_CHAT_ONLY = " AND COALESCE(d.txt_type, 0) = 0 AND " + CHAT_CONTACT.format(pk='d.contact_pubkey')
# ... and the rooms the owner shares with viewers (R18: rooms.viewers 'read'
# or 'post'): their posts (txt_type 2) and plain texts. CLI texts (txt_type
# 1, 3) stay owner-only everywhere.
SHARED_ROOM = ("EXISTS (SELECT 1 FROM contacts rc JOIN rooms rr ON rr.public_key = rc.public_key "
               "WHERE rc.public_key = {pk} AND rc.type = 3 AND rr.viewers IN ('read', 'post'))")
VIEWER_PEER = "(" + CHAT_CONTACT + " OR " + SHARED_ROOM + ")"
DM_VIEWER_ONLY = (" AND ((COALESCE(d.txt_type, 0) = 0 AND " + CHAT_CONTACT.format(pk='d.contact_pubkey')
                  + ") OR (COALESCE(d.txt_type, 0) IN (0, 2) AND "
                  + SHARED_ROOM.format(pk='d.contact_pubkey') + "))")

# The newest DM read marker of the key q.pk: the full key, or the 12-hex
# prefix 2.x wrote. No other prefix length: a short one would cover many
# contacts (pk_0 .. pk_f would mark every conversation read).
DM_READ_TS = """COALESCE((SELECT MAX(rs.last_seen_ts) FROM read_status rs
    WHERE lower(rs.key) IN ('dm_pk_' || q.pk, 'dm_pk_' || substr(q.pk, 1, 12))), 0)"""

Key = Tuple[int, int]          # (timestamp, id)

_PREFIX8 = re.compile(r'^[0-9a-f]{8}$')


class ReadModelRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def _connect(self):
        return self._provider.transaction()

    # -- conversations -------------------------------------------------------

    def channel_summaries(self, channel_id: Optional[str] = None) -> List[Dict]:
        """Every slot's channel with its read marker, unread count, newest
        visible message id, mute and favourite; one channel with ``channel_id``."""
        where = "ch.channel_id IS NOT NULL" + (" AND ch.channel_id = ?" if channel_id else "")
        args = (channel_id,) if channel_id else ()
        with self._connect() as conn:
            rows = conn.execute(f"""
                SELECT q.*,
                  (SELECT COUNT(*) FROM channel_messages m
                    WHERE m.channel_id = q.channel_id AND m.timestamp > q.read_ts
                      AND m.is_own = 0 AND {CM_VISIBLE}) AS unread_count,
                  (SELECT m.id FROM channel_messages m
                    WHERE m.channel_id = q.channel_id AND {CM_VISIBLE}
                    ORDER BY m.timestamp DESC, m.id DESC LIMIT 1) AS last_id
                FROM (SELECT ch.idx, ch.name, ch.channel_id,
                             COALESCE(rs.last_seen_ts, 0) AS read_ts,
                             COALESCE(rs.is_muted, 0) AS muted,
                             COALESCE(rs.is_favorite, 0) AS favorite,
                             rs.notify_profile AS notify_profile,
                             r.name AS region
                      FROM channels ch
                      LEFT JOIN read_status rs ON rs.key = 'chan_' || ch.idx
                      LEFT JOIN channel_scopes cs ON cs.channel_idx = ch.idx
                      LEFT JOIN regions r ON r.id = cs.region_id
                      WHERE {where}) q
                ORDER BY q.idx""", args).fetchall()
            return [dict(r) for r in rows]

    def unread_channel_texts(self, channel_id: str, after_ts: int) -> List[Dict]:
        """(sender, content) of a channel's unread messages from others, for
        the profile-aware attention count (R17); the newest UNREAD_TEXTS_CAP only,
        so the work per request is bounded (review L1)."""
        with self._connect() as conn:
            rows = conn.execute(f"""
                SELECT m.sender, m.content FROM channel_messages m
                 WHERE m.channel_id = ? AND m.timestamp > ? AND m.is_own = 0
                   AND {CM_VISIBLE}
                 ORDER BY m.timestamp DESC LIMIT ?""",
                (channel_id, after_ts or 0, UNREAD_TEXTS_CAP)).fetchall()
            return [dict(r) for r in rows]

    def dm_summaries(self, public_key: Optional[str] = None,
                     chat_only: bool = False) -> List[Dict]:
        """DM conversations (a full contact key with messages) of unblocked
        contacts; with ``public_key`` that one, also when it has no messages
        yet but is a contact. ``chat_only`` (viewers): chat contacts with
        plain texts only, and shared rooms with posts and plain texts. Rows
        carry the peer's contact type and a room's viewers setting and mute
        (R18)."""
        only = DM_VIEWER_ONLY if chat_only else ''
        if public_key:
            inner = """SELECT ? AS pk WHERE (EXISTS (SELECT 1 FROM direct_messages
                           WHERE contact_pubkey = ?) OR EXISTS (SELECT 1 FROM contacts
                           WHERE public_key = ?))
                         AND ? NOT IN (SELECT public_key FROM blocked_contacts)"""
            args = (public_key,) * 4
            if chat_only:
                inner += " AND " + VIEWER_PEER.format(pk='?')
                args += (public_key, public_key)
        else:
            inner = """SELECT DISTINCT d.contact_pubkey AS pk FROM direct_messages d
                       WHERE d.contact_pubkey IS NOT NULL AND length(d.contact_pubkey) = 64
                         AND """ + DM_VISIBLE + only
            args = ()
        with self._connect() as conn:
            rows = conn.execute(f"""
                SELECT q.pk, q.name, q.read_ts, q.peer_type, q.room_viewers, q.room_muted,
                  q.contact_flags,
                  (SELECT COUNT(*) FROM direct_messages d
                    WHERE d.contact_pubkey = q.pk AND d.direction = 'in'
                      AND d.timestamp > q.read_ts{only}) AS unread_count,
                  (SELECT d.id FROM direct_messages d WHERE d.contact_pubkey = q.pk{only}
                    ORDER BY d.timestamp DESC, d.id DESC LIMIT 1) AS last_id
                FROM (SELECT q.pk, c.name, c.type AS peer_type, c.flags AS contact_flags,
                             {DM_READ_TS} AS read_ts,
                             r.viewers AS room_viewers, COALESCE(r.muted, 0) AS room_muted
                      FROM ({inner}) q LEFT JOIN contacts c ON c.public_key = q.pk
                      LEFT JOIN rooms r ON r.public_key = q.pk) q
                ORDER BY q.pk""", args).fetchall()
            return [dict(r) for r in rows]

    def dm_prefix_summaries(self, prefix: Optional[str] = None) -> List[Dict]:
        """Prefix conversations (owners only): incoming DMs stored without a
        contact, one conversation per sender key prefix (12 hex), in the
        shape of dm_summaries (no name, no peer type). With ``prefix`` that
        one, when it has messages. One pass over the rows without a contact
        (the CTE is read once), whatever the number of prefixes.

        The read marker: ``dm_pk_<prefix>`` (what marking it read writes;
        DM_READ_TS still reads it once the DMs move to the full key) or that
        of a full key with this prefix (a deleted contact's DMs keep the
        marker the owner set on d:<public key>)."""
        where, args = '', ()
        if prefix:
            where, args = ' WHERE o.pk = ?', (prefix,)
        with self._connect() as conn:
            rows = conn.execute(f"""
                WITH o AS MATERIALIZED (
                    SELECT d.id, d.timestamp, {SENDER_PREFIX} AS pk FROM direct_messages d
                     WHERE d.contact_pubkey IS NULL AND d.direction = 'in'),
                g AS (SELECT o.pk,
                             COALESCE((SELECT MAX(rs.last_seen_ts) FROM read_status rs
                                WHERE lower(rs.key) = 'dm_pk_' || o.pk
                                   OR (lower(rs.key) LIKE 'dm_pk_' || o.pk || '%'
                                       AND length(rs.key) = 70)), 0) AS read_ts
                        FROM o{where} GROUP BY o.pk HAVING o.pk IS NOT NULL)
                SELECT g.pk, NULL AS name, g.read_ts, NULL AS peer_type,
                       NULL AS room_viewers, 0 AS room_muted,
                  (SELECT COUNT(*) FROM o WHERE o.pk = g.pk AND o.timestamp > g.read_ts)
                    AS unread_count,
                  (SELECT o.id FROM o WHERE o.pk = g.pk
                    ORDER BY o.timestamp DESC, o.id DESC LIMIT 1) AS last_id
                FROM g ORDER BY g.pk""", args).fetchall()
            return [dict(r) for r in rows]

    def dm_peers(self, public_keys: List[str], chat_only: bool = False) -> Dict[str, Dict]:
        """{key: name, type, read marker, room mute and last login} of those
        of the peers the caller may see (J2): what dm_summaries tells about
        each, in one query, with one pass over the read markers."""
        if not public_keys:
            return {}
        only = " AND " + VIEWER_PEER.format(pk='q.value') if chat_only else ''
        with self._connect() as conn:
            rows = conn.execute(f"""
                WITH marks AS (SELECT lower(key) AS k, MAX(last_seen_ts) AS ts FROM read_status
                               WHERE lower(key) GLOB 'dm_pk_*' GROUP BY lower(key))
                SELECT q.value AS pk, c.name, c.type AS peer_type,
                       MAX(COALESCE(a.ts, 0), COALESCE(b.ts, 0)) AS read_ts,
                       COALESCE(r.muted, 0) AS room_muted,
                       r.last_login_at, r.last_login_server_ts
                FROM json_each(?) q
                LEFT JOIN contacts c ON c.public_key = q.value
                LEFT JOIN rooms r ON r.public_key = q.value
                LEFT JOIN marks a ON a.k = 'dm_pk_' || q.value
                LEFT JOIN marks b ON b.k = 'dm_pk_' || substr(q.value, 1, 12)
                WHERE q.value NOT IN (SELECT public_key FROM blocked_contacts){only}""",
                (json.dumps(sorted(set(public_keys))),)).fetchall()
            return {r['pk']: dict(r) for r in rows}

    # -- message pages -------------------------------------------------------

    @staticmethod
    def _page(conn, sql: str, args: list, before: Optional[Key], after: Optional[Key],
              limit: int, alias: str) -> Tuple[List[Dict], bool]:
        if after is not None:
            sql += f" AND ({alias}.timestamp, {alias}.id) > (?, ?)"
            sql += f" ORDER BY {alias}.timestamp ASC, {alias}.id ASC LIMIT ?"
            rows = conn.execute(sql, args + [after[0], after[1], limit + 1]).fetchall()
            more = len(rows) > limit
            return [dict(r) for r in rows[:limit]], more
        if before is not None:
            sql += f" AND ({alias}.timestamp, {alias}.id) < (?, ?)"
            args = args + [before[0], before[1]]
        sql += f" ORDER BY {alias}.timestamp DESC, {alias}.id DESC LIMIT ?"
        rows = conn.execute(sql, args + [limit + 1]).fetchall()
        more = len(rows) > limit
        out = [dict(r) for r in rows[:limit]]
        out.reverse()
        return out, more

    def channel_page(self, channel_id: str, before: Optional[Key] = None,
                     after: Optional[Key] = None, limit: int = 50) -> Tuple[List[Dict], bool]:
        """(messages oldest first, has_more): the newest ``limit`` before
        ``before`` (or overall), or the oldest ``limit`` after ``after``."""
        with self._connect() as conn:
            return self._page(conn, f"SELECT {CM_COLUMNS} FROM channel_messages m "
                                    f"WHERE m.channel_id = ? AND {CM_VISIBLE}",
                              [channel_id], before, after, limit, 'm')

    def dm_page(self, public_key: str, before: Optional[Key] = None,
                after: Optional[Key] = None, limit: int = 50,
                chat_only: bool = False) -> Tuple[List[Dict], bool]:
        only = DM_VIEWER_ONLY if chat_only else ''
        if len(public_key) != 64:
            # A prefix conversation (owners only: viewers never get here)
            where = f"d.contact_pubkey IS NULL AND {SENDER_PREFIX} = ?"
        else:
            where = f"d.contact_pubkey = ? AND {DM_VISIBLE}{only}"
        with self._connect() as conn:
            return self._page(conn, f"SELECT {DM_COLUMNS} FROM direct_messages d WHERE {where}",
                              [public_key], before, after, limit, 'd')

    # -- by id ---------------------------------------------------------------

    def channel_messages_by_ids(self, ids: List[int]) -> Dict[int, Dict]:
        if not ids:
            return {}
        marks = ','.join('?' * len(ids))
        with self._connect() as conn:
            rows = conn.execute(f"SELECT {CM_COLUMNS} FROM channel_messages m "
                                f"WHERE m.id IN ({marks}) AND {CM_VISIBLE}", ids).fetchall()
            return {r['id']: dict(r) for r in rows}

    def direct_messages_by_ids(self, ids: List[int], chat_only: bool = False) -> Dict[int, Dict]:
        if not ids:
            return {}
        marks = ','.join('?' * len(ids))
        only = DM_VIEWER_ONLY if chat_only else ''
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT {DM_COLUMNS} FROM direct_messages d WHERE d.id IN ({marks}) "
                f"AND (d.contact_pubkey IS NULL OR {DM_VISIBLE}){only}", ids).fetchall()
            return {r['id']: dict(r) for r in rows}

    def contacts_by_prefixes(self, prefixes: List[str]) -> Dict[str, List[Dict]]:
        """{8-hex prefix: [{public_key, name, type}, ...]} of the unblocked
        contacts with that key prefix, for room post authors (R18; pick one
        with app.domain.rooms.pick_author). Anything but 8 lowercase hex
        characters is ignored. One key range per prefix (p <= key < p + 'g':
        'g' sorts after every hex digit), so the primary key index serves it."""
        wanted = sorted({p for p in prefixes if isinstance(p, str) and _PREFIX8.match(p)})[:200]
        if not wanted:
            return {}
        ranges = ' OR '.join('(c.public_key >= ? AND c.public_key < ?)' for _ in wanted)
        args = [v for p in wanted for v in (p, p + 'g')]
        out: Dict[str, List[Dict]] = {}
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT c.public_key, c.name, c.type FROM contacts c "
                f"WHERE ({ranges}) AND length(c.public_key) = 64 "
                f"AND c.public_key NOT IN (SELECT public_key FROM blocked_contacts) "
                f"ORDER BY c.public_key", args).fetchall()
        for r in rows:
            out.setdefault(r['public_key'][:8], []).append(
                {'public_key': r['public_key'], 'name': r['name'] or '', 'type': r['type']})
        return out

    def room_summaries(self, public_key: Optional[str] = None) -> List[Dict]:
        """Every room server contact (type 3) with its settings, defaults
        where it has no row (R18). Never the password: ``has_password``."""
        where = "c.type = 3 AND length(c.public_key) = 64"
        args: tuple = ()
        if public_key:
            where += " AND c.public_key = ?"
            args = (public_key,)
        with self._connect() as conn:
            rows = conn.execute(f"""
                SELECT c.public_key, c.name, COALESCE(r.viewers, 'hidden') AS viewers,
                       COALESCE(r.auto_login, 0) AS auto_login, COALESCE(r.muted, 0) AS muted,
                       (r.password IS NOT NULL AND r.password <> '') AS has_password,
                       r.last_login_at, r.last_login_role, r.last_login_server_ts
                FROM contacts c LEFT JOIN rooms r ON r.public_key = c.public_key
                WHERE {where} ORDER BY c.name COLLATE NOCASE, c.public_key""", args).fetchall()
        out = []
        for r in rows:
            row = dict(r)
            for flag in ('auto_login', 'muted', 'has_password'):
                row[flag] = bool(row[flag])
            out.append(row)
        return out

    def newest_message_ts(self, kind: str, key: str) -> int:
        """Timestamp of the newest visible message of a conversation, or 0."""
        with self._connect() as conn:
            if kind == 'c':
                row = conn.execute(f"SELECT MAX(m.timestamp) FROM channel_messages m "
                                   f"WHERE m.channel_id = ? AND {CM_VISIBLE}", (key,)).fetchone()
            elif len(key) != 64:
                row = conn.execute(f"SELECT MAX(d.timestamp) FROM direct_messages d "
                                   f"WHERE d.contact_pubkey IS NULL AND {SENDER_PREFIX} = ?",
                                   (key,)).fetchone()
            else:
                row = conn.execute("SELECT MAX(timestamp) FROM direct_messages "
                                   "WHERE contact_pubkey = ?", (key,)).fetchone()
            return int(row[0] or 0)

    def slot_of_channel(self, channel_id: str) -> Optional[int]:
        with self._connect() as conn:
            row = conn.execute("SELECT idx FROM channels WHERE channel_id = ? ORDER BY idx LIMIT 1",
                               (channel_id,)).fetchone()
            return row[0] if row else None
