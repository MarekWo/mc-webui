"""Full-text search for /api/v1 (G3): which messages match, newest first.

Matches come in row id order (the order they arrived here), which FTS5 walks
without collecting or sorting them: a word of every message costs no more than
a rare one. A row the caller may not see is skipped in SQL; since many of them
may lie in a row, one call looks at matches for a limited time and says how far
it got. Finding the next match may itself take long (a prefix of many words,
words that are each common and never together): that is cut off too.
"""

import sqlite3
import time
from typing import Dict, List, Optional

from app.storage.connection import ConnectionProvider, open_connection
from app.storage.radio_db.read_model import CM_VISIBLE, DM_VIEWER_ONLY, DM_VISIBLE, SENDER_PREFIX

# Matches looked at before the clock is asked, in every call
MIN_LOOKED_AT = 1000
# Steps of SQLite's machine between two looks at the clock
PROGRESS_STEPS = 500

# Only what a conversation of this server shows: a channel that is here, a
# contact's full key; for owners also a prefix conversation (revision 4)
_CM = f"m.channel_id IN (SELECT channel_id FROM channels) AND {CM_VISIBLE}"
_DM = f"length(d.contact_pubkey) = 64 AND {DM_VISIBLE}"
_DM_PREFIX = f"d.contact_pubkey IS NULL AND {SENDER_PREFIX} IS NOT NULL"

_SQL = """SELECT {t}.id AS id, {t}.timestamp AS timestamp,
    CASE WHEN {visible} THEN highlight({fts}, 0, ?, ?) END AS marked
    FROM {fts} CROSS JOIN {table} {t} ON {t}.id = {fts}.rowid
    WHERE {fts} MATCH ? AND {fts}.rowid < ?
    ORDER BY {fts}.rowid DESC"""


def tokens(text: str) -> List[str]:
    """The words of ``text`` as the index has them, in order: FTS5 says, with
    the tokenizer of the message tables (the default one), so a letter it does
    not know separates words here as it does there."""
    conn = open_connection(':memory:', isolation_level=None)
    try:
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(content)")
        conn.execute("CREATE VIRTUAL TABLE v USING fts5vocab(t, 'instance')")
        conn.execute("INSERT INTO t (content) VALUES (?)", (text,))
        return [r[0] for r in conn.execute("SELECT term FROM v ORDER BY offset")]
    finally:
        conn.close()


class SearchRepository:
    def __init__(self, provider: ConnectionProvider):
        self._provider = provider

    def search_page(self, space: str, match: str, before: int, limit: int, marks: tuple,
                    key: Optional[str] = None, chat_only: bool = False,
                    deadline: Optional[float] = None, stop: Optional[float] = None) -> Dict:
        """{'rows': at most ``limit`` of {id, timestamp, marked}, newest first;
        'reached': the lowest row id looked at, 0 when those were all}.

        ``match``: an FTS5 expression. ``marks``: put around what matched in
        ``marked`` (the whole text). ``key``: only this channel id or contact
        key. ``deadline``, of time.monotonic(): no more matches are looked at
        after it. ``stop``: as that, also in the middle of finding one;
        ``reached`` is ``before`` then when not one was found.
        """
        args = list(marks)
        if space == 'cm':
            fts, table, t, visible = 'channel_messages_fts', 'channel_messages', 'm', _CM
            column = 'm.channel_id'
        else:
            fts, table, t = 'direct_messages_fts', 'direct_messages', 'd'
            visible, column = _DM + (DM_VIEWER_ONLY if chat_only else ''), 'd.contact_pubkey'
            if key is not None and len(key) != 64:
                # A prefix conversation (owners only; the service checked)
                visible, column = _DM_PREFIX, SENDER_PREFIX
            elif key is None and not chat_only:
                visible = f"(({visible}) OR ({_DM_PREFIX}))"
        if key is not None:
            visible = f"{column} = ? AND {visible}"
            args.insert(0, key)
        sql = _SQL.format(t=t, fts=fts, table=table, visible=f"({visible})")
        rows, reached, looked = [], 0, 0
        with self._provider.transaction() as conn:
            stopped = []

            def late():
                if time.monotonic() > stop:
                    stopped.append(True)
                return bool(stopped)
            if stop is not None:
                conn.set_progress_handler(late, PROGRESS_STEPS)
            try:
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
            except sqlite3.OperationalError:
                if not stopped:
                    raise
                reached = reached or before
            finally:
                conn.set_progress_handler(None, 0)
        return {'rows': rows, 'reached': reached}
