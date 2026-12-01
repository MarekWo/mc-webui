"""Search in messages (docs/v3/api-v1-gaps.md G3). Flask-free.

The words of the query are ANDed, the last one is a prefix; nothing in it is
an operator. Word rules are those of the FTS5 tokenizer (unicode61): letters
and digits, case and accents folded.

Newest first: matches of each id space come in the order they arrived
(app/storage/radio_db/search.py) and the two are merged on (timestamp, space,
id). ``next`` holds where each of them stands, so pages neither repeat nor
skip a message while new ones arrive.
"""

import re
import secrets
import unicodedata
from time import monotonic
from typing import Callable, Dict, List, Tuple

from app.services import message_meta
from app.services.conversations import ConversationService, parse_conversation, resolve_authors

MAX_QUERY = 200
DEFAULT_LIMIT = 50
MAX_LIMIT = 100
SNIPPET = 160
LEAD = 40               # of the snippet, before the first match
SEARCH_SECONDS = 1.0    # spent on looking at matches; a page may be short then
_FIRST = 2 ** 63 - 1
_TOKEN = re.compile(r'([0-9]{1,19})\.([0-9]{1,19})')


def match_expression(q) -> str:
    """The query as an FTS5 expression; ValueError without a word in it."""
    if not isinstance(q, str) or not q.strip() or len(q) > MAX_QUERY:
        raise ValueError(f'q must be 1 to {MAX_QUERY} characters')
    words, word = [], ''
    for c in q + ' ':
        kind = unicodedata.category(c)
        if kind[0] in 'LN' or kind == 'Co' or (kind[0] == 'M' and word):
            word += c
        elif word:
            words.append(word)
            word = ''
    if not words:
        raise ValueError('q must contain a letter or a digit')
    last = words.pop()
    terms = [f'"{w}"' for w in dict.fromkeys(words)]
    return ' AND '.join(terms + [f'"{last}" *'])


def snippet(text: str, marked: str, marks: Tuple[str, str]) -> Dict:
    """{'text', 'ranges'}: a part of ``text`` around its first match and the
    matches in it, as [start, end) in code points."""
    plain, *pieces = marked.split(marks[0])
    ranges = []
    for piece in pieces:
        inner, closed, rest = piece.partition(marks[1])
        if closed:
            ranges.append((len(plain), len(plain) + len(inner)))
        plain += inner + rest
    if not text.startswith(plain):
        ranges = []             # changed meanwhile
    start = 0
    if len(text) > SNIPPET and ranges:
        start = max(0, min(ranges[0][0] - LEAD, len(text) - SNIPPET))
    part = text[start:start + SNIPPET]
    return {'text': part, 'ranges': [[a - start, min(b - start, len(part))]
                                     for a, b in ranges if a - start < len(part)]}


def _position(value) -> Tuple[int, int]:
    """Where the search goes on in each id space: rows below these ids."""
    if value in (None, ''):
        return _FIRST, _FIRST
    found = _TOKEN.fullmatch(value)
    position = tuple(int(v) for v in found.groups()) if found else (_FIRST + 1,)
    if max(position) > _FIRST:
        raise ValueError('before must be the next of a page')
    return position


def _limit(value) -> int:
    if value in (None, ''):
        return DEFAULT_LIMIT
    try:
        n = int(value)
    except ValueError:
        n = 0
    if not 1 <= n <= MAX_LIMIT:
        raise ValueError(f'limit must be an integer from 1 to {MAX_LIMIT}')
    return n


class SearchService:
    def __init__(self, db: Callable, chat_only: bool = False):
        self._db = db           # callable -> Database
        self._chat_only = chat_only

    def page(self, q, conversation=None, before=None, limit=None) -> Dict:
        """{'results': [(space, row, snippet)], 'next': token or None}."""
        match = match_expression(q)
        limit = _limit(limit)
        position = dict(zip(('cm', 'dm'), _position(before)))
        key = None
        if conversation not in (None, ''):
            ConversationService(self._db, chat_only=self._chat_only).get(conversation)   # 404
            kind, key = parse_conversation(conversation)
            position['dm' if kind == 'c' else 'cm'] = 0
        # What no message holds, so it is told apart from the text
        nonce = secrets.token_hex(8)
        marks = (f'\x02{nonce}', f'\x03{nonce}')
        db = self._db()
        deadline = monotonic() + SEARCH_SECONDS
        found = {}
        for space, below in position.items():
            found[space] = db.search_page(space, match, below, limit + 1, marks, key=key,
                                          chat_only=self._chat_only, deadline=deadline) \
                if below > 0 else {'rows': [], 'reached': 0}
        taken, position = self._merge(found, position, limit)
        more = any(position.values())
        return {'results': self._results(db, taken, marks),
                'next': f"{position['cm']}.{position['dm']}" if more else None}

    @staticmethod
    def _merge(found: Dict, position: Dict, limit: int) -> Tuple[List, Dict]:
        """The newest of both, and where each space goes on. A space that was
        not looked through to its end may hold newer ones than the other has:
        the merge stops when its rows are used up."""
        position, taken = dict(position), []
        rows = {space: list(f['rows']) for space, f in found.items()}
        while len(taken) < limit:
            heads = [(r[0]['timestamp'], space, r[0]['id']) for space, r in rows.items() if r]
            if not heads or any(not rows[s] and found[s]['reached'] for s in rows):
                break
            _, space, row_id = max(heads)
            taken.append((space, rows[space].pop(0)))
            position[space] = row_id
        for space, f in found.items():
            if not rows[space]:
                position[space] = f['reached']      # 0: nothing is left
        return taken, position

    def _results(self, db, taken: List, marks: Tuple[str, str]) -> List:
        cms = db.channel_messages_by_ids([r['id'] for s, r in taken if s == 'cm'])
        dms = db.direct_messages_by_ids([r['id'] for s, r in taken if s == 'dm'],
                                        chat_only=self._chat_only)
        message_meta.attach(db, list(cms.values()))
        resolve_authors(db, list(dms.values()))
        out = []
        for space, hit in sorted(taken, key=lambda t: (t[1]['timestamp'], t[0], t[1]['id']),
                                 reverse=True):     # a clock may have jumped
            row = (cms if space == 'cm' else dms).get(hit['id'])
            if row is not None:         # deleted meanwhile
                out.append((space, row, snippet(row.get('content') or '', hit['marked'], marks)))
        return out
