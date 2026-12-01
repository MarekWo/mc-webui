"""Search in messages (docs/v3/api-v1-gaps.md G3). Flask-free.

The words of the query are ANDed, the last one is a prefix (one character
alone is not); nothing in it is an operator. The words are what the FTS5
tokenizer makes of it (unicode61): letters and digits, case and accents folded;
a letter it does not know separates words.

Newest first: matches of each id space come in the order they arrived
(app/storage/radio_db/search.py) and the two are merged on (timestamp, space,
id). ``next`` holds where each of them stands, so pages neither repeat nor
skip a message while new ones arrive. It is encrypted, and good for the same
search of the same role only: where a search stands may be the id of a message
the caller may not see.

A search takes a thread and a processor for up to SEARCH_SECONDS, so only a
few run at a time (SearchSlots).
"""

import base64
import binascii
import secrets
import struct
import threading
from time import monotonic
from typing import Callable, Dict, List, Optional, Tuple

from Crypto.Cipher import AES

from app.services import message_meta
from app.storage.radio_db.search import tokens
from app.services.conversations import ConversationService, parse_conversation, resolve_authors

MAX_QUERY = 200
DEFAULT_LIMIT = 50
MAX_LIMIT = 100
SNIPPET = 160
LEAD = 40               # of the snippet, before the first match
SEARCH_SECONDS = 1.0    # spent on looking at matches; a page may be short then
STOP_SECONDS = 1.0      # ... and on finding the next one, before it is given up
MIN_PREFIX = 2          # characters; a shorter last word is a whole word
MAX_SEARCHES = 4        # at a time ...
MAX_NOT_OWNERS = 2      # ... and of viewers among them
SLOT_WAIT = 2.0
_FIRST = 2 ** 63 - 1
_NONCE, _TAG = 12, 16


class SearchBusy(Exception):
    """As many searches are running as may."""


class SearchSlots:
    """How many searches run at a time; viewers never take all of them."""

    def __init__(self):
        self._free = threading.Condition()
        self._all = self._others = 0

    def _room(self, owner: bool) -> bool:
        return self._all < MAX_SEARCHES and (owner or self._others < MAX_NOT_OWNERS)

    def take(self, owner: bool) -> None:
        with self._free:
            if not self._free.wait_for(lambda: self._room(owner), SLOT_WAIT):
                raise SearchBusy('too many searches at a time: try again')
            self._all += 1
            self._others += not owner

    def give_back(self, owner: bool) -> None:
        with self._free:
            self._all -= 1
            self._others -= not owner
            self._free.notify_all()


slots = SearchSlots()


class PageTokens:
    """``next``: two row ids of one search and whether part of it was given
    up, encrypted."""

    def __init__(self, key: bytes):
        self._key = key

    def _cipher(self, nonce: bytes, search: str):
        cipher = AES.new(self._key, AES.MODE_GCM, nonce=nonce, mac_len=_TAG)
        cipher.update(search.encode('utf-8'))
        return cipher

    def seal(self, position: Tuple[int, int, bool], search: str) -> str:
        nonce = secrets.token_bytes(_NONCE)
        body, tag = self._cipher(nonce, search).encrypt_and_digest(struct.pack('>QQ?', *position))
        return base64.urlsafe_b64encode(nonce + body + tag).decode('ascii').rstrip('=')

    def open(self, token: str, search: str) -> Optional[Tuple[int, int, bool]]:
        try:
            blob = base64.b64decode(token + '=' * (-len(token) % 4), altchars=b'-_', validate=True)
            cipher = self._cipher(blob[:_NONCE], search)
            return struct.unpack('>QQ?', cipher.decrypt_and_verify(blob[_NONCE:-_TAG],
                                                                   blob[-_TAG:]))
        except (binascii.Error, ValueError, struct.error):
            return None


# For a service made without the instance's key
_LOCAL_TOKENS = PageTokens(secrets.token_bytes(32))


def match_expression(q) -> str:
    """The query as an FTS5 expression; ValueError without a word in it."""
    if not isinstance(q, str) or not q.strip() or len(q) > MAX_QUERY:
        raise ValueError(f'q must be 1 to {MAX_QUERY} characters')
    words = tokens(''.join(' ' if '\ud800' <= c <= '\udfff' else c for c in q))
    if not words:
        raise ValueError('q must contain a letter or a digit')
    last = words.pop()
    terms = [f'"{w}"' for w in dict.fromkeys(words)]
    if len(last) < MIN_PREFIX:
        terms += [f'"{last}"'] if last not in words else []
    else:
        terms.append(f'"{last}" *')
    return ' AND '.join(terms)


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
    def __init__(self, db: Callable, chat_only: bool = False,
                 page_tokens: Optional[PageTokens] = None):
        self._db = db           # callable -> Database
        self._chat_only = chat_only
        self._tokens = page_tokens or _LOCAL_TOKENS

    def _position(self, value, search: str) -> Tuple[int, int, bool]:
        """Where the search goes on in each id space: rows below these ids; and
        whether part of it was given up."""
        if value in (None, ''):
            return _FIRST, _FIRST, False
        position = self._tokens.open(value, search) if len(value) <= 64 else None
        if position is None:
            raise ValueError('before must be the next of a page of this search')
        return position

    def page(self, q, conversation=None, before=None, limit=None) -> Dict:
        """{'results': [(space, row, snippet)], 'next': token or None,
        'truncated': part of it was given up}."""
        match = match_expression(q)
        limit = _limit(limit)
        search = '\0'.join(('viewer' if self._chat_only else 'owner', conversation or '', match))
        cm, dm, truncated = self._position(before, search)
        position = {'cm': cm, 'dm': dm}
        key = None
        if conversation not in (None, ''):
            ConversationService(self._db, chat_only=self._chat_only).get(conversation)   # 404
            kind, key = parse_conversation(conversation)
            position['dm' if kind == 'c' else 'cm'] = 0
        slots.take(not self._chat_only)
        try:
            return self._page(match, search, key, position, limit, truncated)
        finally:
            slots.give_back(not self._chat_only)

    def _page(self, match: str, search: str, key, position: Dict, limit: int,
              truncated: bool) -> Dict:
        # What no message holds, so it is told apart from the text
        nonce = secrets.token_hex(8)
        marks = (f'\x02{nonce}', f'\x03{nonce}')
        db = self._db()
        found, start = {}, monotonic()
        open_spaces = sum(below > 0 for below in position.values())
        share = 0
        for space, below in position.items():
            found[space] = {'rows': [], 'reached': 0}
            if below <= 0:
                continue
            share += 1 / open_spaces        # the second one gets its time, too
            page = db.search_page(space, match, below, limit + 1, marks, key=key,
                                  chat_only=self._chat_only,
                                  deadline=start + SEARCH_SECONDS * share,
                                  stop=start + STOP_SECONDS * share)
            if page['reached'] >= below:
                truncated = True            # not one match in that time: asking again is no use
            else:
                found[space] = page
        taken, position = self._merge(found, position, limit)
        more = any(position.values())
        return {'results': self._results(db, taken, marks), 'truncated': truncated,
                'next': self._tokens.seal((position['cm'], position['dm'], truncated), search)
                if more else None}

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
