"""Full-text search for /api/v1 (G3): which messages match, newest first.

Matches come in row id order (the order they arrived here), which FTS5 walks
without collecting or sorting them: a word of every message costs no more than
a rare one. A row the caller may not see is skipped in SQL; since many of them
may lie in a row, one call looks at matches for a limited time and says how far
it got.
"""

import time
from typing import Dict, Optional

from app.storage.connection import ConnectionProvider
from app.storage.radio_db.read_model import CM_VISIBLE, DM_VIEWER_ONLY, DM_VISIBLE

# Matches looked at before the clock is asked, in every call
MIN_LOOKED_AT = 1000

# Only what a conversation of this server shows: a channel that is here, a
# contact's full key
_CM = f"m.channel_id IN (SELECT channel_id FROM channels) AND {CM_VISIBLE}"
_DM = f"length(d.contact_pubkey) = 64 AND {DM_VISIBLE}"

_SQL = """SELECT {t}.id AS id, {t}.timestamp AS timestamp,
    CASE WHEN {visible} THEN highlight({fts}, 0, ?, ?) END AS marked
    FROM {fts} CROSS JOIN {table} {t} ON {t}.id = {fts}.rowid
    WHERE {fts} MATCH ? AND {fts}.rowid < ?
    ORDER BY {fts}.rowid DESC"""


class SearchRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def search_page(self, space: str, match: str, before: int, limit: int, marks: tuple,
                    key: Optional[str] = None, chat_only: bool = False,
                    deadline: Optional[float] = None) -> Dict:
        """{'rows': at most ``limit`` of {id, timestamp, marked}, newest first;
        'reached': the lowest row id looked at, 0 when those were all}.

        ``match``: an FTS5 expression. ``marks``: put around what matched in
        ``marked`` (the whole text). ``key``: only this channel id or contact
        key. ``deadline``: of time.monotonic().
        """
        args = list(marks)
        if space == 'cm':
            fts, table, t, visible = 'channel_messages_fts', 'channel_messages', 'm', _CM
            column = 'm.channel_id'
        else:
            fts, table, t = 'direct_messages_fts', 'direct_messages', 'd'
            visible, column = _DM + (DM_VIEWER_ONLY if chat_only else ''), 'd.contact_pubkey'
        if key is not None:
            visible = f"{column} = ? AND {visible}"
            args.insert(0, key)
        sql = _SQL.format(t=t, fts=fts, table=table, visible=f"({visible})")
        rows, reached, looked = [], 0, 0
        with self._provider.transaction() as conn:
            cursor = conn.execute(sql, args + [match, before])
            for row in cursor:
                looked += 1
                reached = row['id']
                if row['marked'] is not None:
                    rows.append(dict(row))
                    if len(rows) >= limit:
                        break
                if looked >= MIN_LOOKED_AT and deadline is not None \
                        and time.monotonic() > deadline:
                    break
            else:
                reached = 0
            cursor.close()
        return {'rows': rows, 'reached': reached}
