"""The conversation read model of /api/v1 (R16). Flask-free.

Ids a client sees (never device slots):

- conversation ``c:<channel id>`` (a channel) or ``d:<public key>`` (DMs
  with a contact, the full 64-hex key), or ``d:<12-hex prefix>`` (revision 4,
  owners only: incoming DMs stored without a contact, by sender key prefix);
- message ``cm:<n>`` (channel message) or ``dm:<n>`` (direct message): two
  id spaces in two tables, so the prefix is part of the id.

Rows come from app/storage/radio_db/read_model.py; app/api/v1/dto.py turns
them into the wire shape. Unknown or malformed ids are LookupError (404);
bad query values are ValueError (400).
"""

import re
import time
from typing import Callable, Dict, List, Optional, Tuple

from app.domain.notify_rules import channel_attention, profiles_for
from app.domain.rooms import pick_author
from app.services import message_meta

DEFAULT_PAGE = 50
MAX_PAGE = 200
MAX_IDS = 200

_CHANNEL_ID = re.compile(r'^[kn][0-9a-f]{16}$')
_PUBLIC_KEY = re.compile(r'^[0-9a-f]{64}$')
_SENDER_PREFIX = re.compile(r'^[0-9a-f]{12}$')
_MESSAGE_ID = re.compile(r'^(cm|dm):([1-9][0-9]{0,18})$')


def parse_conversation(value) -> Tuple[str, str]:
    """('c', channel id) | ('d', public key or 12-hex sender prefix);
    LookupError when malformed. A prefix conversation (d:<12 hex>) holds the
    incoming DMs stored without a contact (owners only)."""
    if isinstance(value, str):
        kind, _, key = value.partition(':')
        if kind == 'c' and _CHANNEL_ID.match(key):
            return 'c', key
        if kind == 'd' and (_PUBLIC_KEY.match(key) or _SENDER_PREFIX.match(key)):
            return 'd', key
    raise LookupError(f'No conversation {str(value)[:80]!r}')


def parse_message_id(value) -> Tuple[str, int]:
    """('cm' | 'dm', row id); ValueError when malformed."""
    m = _MESSAGE_ID.match(value) if isinstance(value, str) else None
    if not m:
        raise ValueError(f'Bad message id {str(value)[:80]!r} (cm:<n> or dm:<n>)')
    return m.group(1), int(m.group(2))


def is_channel_id(value) -> bool:
    return isinstance(value, str) and bool(_CHANNEL_ID.match(value))


def is_public_key(value) -> bool:
    return isinstance(value, str) and bool(_PUBLIC_KEY.match(value))


def is_prefix(value) -> bool:
    """The key of a prefix conversation (d:<12 hex>)."""
    return isinstance(value, str) and bool(_SENDER_PREFIX.match(value))


def recipient_type(db, manager, key) -> Optional[int]:
    """Node type of a DM recipient (1 chat, 2 repeater, 3 room, 4 sensor):
    the radio's own contact when the key or prefix names exactly one, else
    the stored contact; None when unknown."""
    key = (key or '').strip().lower()
    match = getattr(manager, '_match_contact_key', None)
    if match is not None:
        try:
            found = match(key)
        except Exception:
            found = []
        if len(found) == 1:
            if found[0].get('type') is not None:
                return int(found[0].get('type') or 0)
            # A radio contact without a type: the stored one fills in
            key = (found[0].get('public_key') or key).lower()
    row = None
    if key:
        row = db.get_contact(key) if len(key) == 64 else db.get_contact_by_prefix(key)
    return int(row.get('type') or 0) if row else None


ROOM_TYPE = 3


def resolve_authors(db, rows: List[Dict]) -> None:
    """Attach ``author`` {prefix, public_key, name} to room posts (R18): one
    query for all the rows. The 8-hex prefix names the room itself (its
    system posts: name 'system') or one unblocked contact (the only one, else
    the only chat contact among several: pick_author); otherwise both stay
    None. Rows of other peers are left alone.

    Every DM row of the read model passes here, so the facts of an incoming
    DM's heard packet (T23, message_meta.attach_dm) are put on them too."""
    message_meta.attach_dm(db, rows)
    posts = [r for r in rows if r is not None and r.get('peer_type') == ROOM_TYPE
             and r.get('author_prefix')]
    if not posts:
        return
    lookup = getattr(db, 'contacts_by_prefixes', None)
    found = lookup([r['author_prefix'] for r in posts]) if lookup else {}
    for r in posts:
        prefix = r['author_prefix']
        room = (r.get('contact_pubkey') or '').lower()
        if room and room[:8] == prefix:
            r['author'] = {'prefix': prefix, 'public_key': room, 'name': 'system'}
            continue
        match = pick_author(found.get(prefix))
        if match is not None:
            r['author'] = {'prefix': prefix, 'public_key': match['public_key'],
                           'name': match['name'] or None}
        else:
            r['author'] = {'prefix': prefix, 'public_key': None, 'name': None}


class RecipientUnknown(LookupError):
    """A prefix conversation's sender is not a contact of the radio: the
    radio cannot address a DM to a key prefix (404 recipient_unknown)."""


def resolve_prefix_recipient(db, manager, prefix: str) -> str:
    """The full key of a prefix conversation's sender, for a reply. Only the
    radio's own contacts count (a DM goes out to a contact the radio holds):
    one match is stored as a contact and the conversation's DMs are moved to
    it (conversation.relinked), so the reply and the earlier DMs share
    d:<public key>. RecipientUnknown when the radio has no such contact,
    ValueError when several of its contacts share the prefix."""
    match = getattr(manager, '_match_contact_key', None)
    found = match(prefix) if match is not None else []
    found = [c for c in found if len((c.get('public_key') or '')) == 64]
    if not found:
        raise RecipientUnknown(
            f'The radio does not know the full key of {prefix}, so it cannot address a DM '
            f'to it; a reply is possible once the sender is a contact of the radio')
    if len(found) > 1:
        raise ValueError(f'Key prefix {prefix} matches {len(found)} contacts of the radio')
    contact = found[0]
    key = contact['public_key'].lower()
    db.upsert_contact(public_key=key, name=contact.get('adv_name') or '',
                      type=contact.get('type'), flags=contact.get('flags'), source='device',
                      heard=False)
    db.relink_orphaned_incoming_dms([key])
    return key


def may_dm(role: Optional[str], contact_type: Optional[int]) -> bool:
    """Owners DM anyone; others only chat contacts. A plain text from an
    admin client is a CLI command on a repeater (MyMesh.cpp, legacy CLI), and
    this radio is an admin after a login."""
    return role in (None, 'owner') or contact_type == 1


DM_OWNER_ONLY = 'DMs to repeaters, rooms and sensors are owner-only'


class ConversationService:
    def __init__(self, db: Callable, chat_only: bool = False,
                 notify_context: Optional[Callable] = None,
                 room_view: Optional[Callable] = None):
        self._db = db          # callable -> Database
        self._chat_only = chat_only     # viewers: chat DMs and shared rooms only
        # R17: callable -> (NotifyContext, own_name), for attention_count
        self._notify_context = notify_context
        # R18: callable(dm summary row) -> the ``room`` block of a room
        # conversation (the caller's session view: role, can_post...)
        self._room_view = room_view

    # -- conversations -------------------------------------------------------

    def _with_last(self, channels: List[Dict], dms: List[Dict]) -> List[Dict]:
        """Attach ``last_message`` rows (two batch reads for the whole list)."""
        db = self._db()
        cms = db.channel_messages_by_ids([c['last_id'] for c in channels if c['last_id']])
        dms_rows = db.direct_messages_by_ids([d['last_id'] for d in dms if d['last_id']],
                                             chat_only=self._chat_only)
        message_meta.attach(db, list(cms.values()))
        resolve_authors(db, list(dms_rows.values()))
        out = []
        ctx = own = None
        if self._notify_context is not None and channels:
            ctx, own = self._notify_context()
        for c in channels:
            out.append({'kind': 'c', **c, 'last': cms.get(c['last_id']),
                        'attention_count': self._channel_attention(db, c, ctx, own)})
        for d in dms:
            room = None
            if d.get('peer_type') == ROOM_TYPE and self._room_view is not None:
                room = self._room_view(d)
            # A muted room (R18) calls for no attention, like a muted channel
            attention = 0 if d.get('room_muted') else (d.get('unread_count') or 0)
            out.append({'kind': 'd', **d, 'last': dms_rows.get(d['last_id']),
                        'attention_count': attention, 'room': room})
        return out

    @staticmethod
    def _channel_attention(db, c: Dict, ctx, own) -> int:
        """Unread messages that call for attention (R17): none on a muted
        channel, only those passing the profile (or any of them) on a profile
        channel."""
        unread = c.get('unread_count') or 0
        if ctx is None or not unread:
            return 0 if c.get('muted') else unread
        if c.get('muted'):
            return 0
        if not profiles_for(ctx.profiles, c.get('notify_profile')):
            return unread
        n = 0
        for m in db.unread_channel_texts(c['channel_id'], c.get('read_ts') or 0):
            if channel_attention(ctx, c.get('idx'), m.get('sender'), m.get('content'), own).alerts:
                n += 1
        return n

    def _prefix_summaries(self, db, prefix: Optional[str] = None) -> List[Dict]:
        """Prefix conversations: owners only (a sender of unknown type may
        be a repeater; viewers see chat contacts only)."""
        if self._chat_only:
            return []
        return db.dm_prefix_summaries(prefix)

    def list(self) -> List[Dict]:
        db = self._db()
        return self._with_last(db.channel_summaries(),
                               db.dm_summaries(chat_only=self._chat_only)
                               + self._prefix_summaries(db))

    def get(self, conversation_id: str) -> Dict:
        kind, key = parse_conversation(conversation_id)
        db = self._db()
        if kind == 'c':
            rows = self._with_last(db.channel_summaries(key), [])
        elif is_prefix(key):
            rows = self._with_last([], self._prefix_summaries(db, key))
        else:
            rows = self._with_last([], db.dm_summaries(key, chat_only=self._chat_only))
        if not rows:
            raise LookupError(f'No conversation {conversation_id}')
        return rows[0]

    # -- messages ------------------------------------------------------------

    def _anchor(self, kind: str, key: str, value) -> Optional[Tuple[int, int]]:
        """(timestamp, id) of a before/after message, which must be in this
        conversation."""
        if value in (None, ''):
            return None
        space, row_id = parse_message_id(value)
        row = self._row(space, row_id)
        if row is None or self._conversation_of(space, row) != (kind, key):
            raise ValueError(f'{value} is not a message of this conversation')
        return int(row['timestamp']), int(row['id'])

    def messages(self, conversation_id: str, before=None, after=None,
                 limit=None, at=None) -> Dict:
        """{'kind', 'rows', 'has_more', 'has_older'}: oldest first. ``at``:
        unix seconds, the first messages from then on."""
        conv = self.get(conversation_id)       # 404 first
        kind, key = parse_conversation(conversation_id)
        if before not in (None, '') and after not in (None, ''):
            raise ValueError('Give before or after, not both')
        start = page_time(at)
        if start is not None and (before not in (None, '') or after not in (None, '')):
            raise ValueError('Give at without before and after')
        limit = page_limit(limit)
        b = self._anchor(kind, key, before)
        a = self._anchor(kind, key, after)
        if start is not None:
            a = (start, 0)          # ids start at 1: every message of that second
        db = self._db()
        if kind == 'c':
            rows, more = db.channel_page(key, before=b, after=a, limit=limit)
            message_meta.attach(db, rows)
        else:
            rows, more = db.dm_page(key, before=b, after=a, limit=limit,
                                    chat_only=self._chat_only)
            resolve_authors(db, rows)
        older = more if a is None else True         # the anchor itself is older
        if start is not None:
            one = {'before': a, 'limit': 1}
            older = bool((db.channel_page(key, **one) if kind == 'c' else
                          db.dm_page(key, chat_only=self._chat_only, **one))[0])
        return {'kind': conv['kind'], 'rows': rows, 'has_more': more, 'has_older': older}

    def _row(self, space: str, row_id: int) -> Optional[Dict]:
        db = self._db()
        if space == 'cm':
            return db.channel_messages_by_ids([row_id]).get(row_id)
        return db.direct_messages_by_ids([row_id], chat_only=self._chat_only).get(row_id)

    @staticmethod
    def _conversation_of(space: str, row: Dict) -> Optional[Tuple[str, str]]:
        if space == 'cm':
            return ('c', row['channel_id']) if row.get('channel_id') else None
        pk = row.get('contact_pubkey')
        if pk and len(pk) == 64:
            return 'd', pk
        prefix = row.get('sender_prefix')
        return ('d', prefix) if not pk and is_prefix(prefix) else None

    def message(self, message_id: str) -> Tuple[str, Dict]:
        try:
            space, row_id = parse_message_id(message_id)
        except ValueError:
            raise LookupError(f'No message {str(message_id)[:80]!r}') from None
        row = self._row(space, row_id)
        if row is None:
            raise LookupError(f'No message {message_id}')
        if space == 'dm':
            resolve_authors(self._db(), [row])
        else:
            message_meta.attach(self._db(), [row])
        return space, row

    def echoes(self, message_id: str) -> Tuple[List[Dict], bool]:
        """(echo rows in the order heard, whether more exist); an incoming DM's
        heard copies (T23), none for a sent one. LookupError for a message the
        caller may not see."""
        try:
            space, row_id = parse_message_id(message_id)
        except ValueError:
            raise LookupError(f'No message {str(message_id)[:80]!r}') from None
        row = self._row(space, row_id)
        if row is None:
            raise LookupError(f'No message {message_id}')
        if space != 'cm':
            if row.get('direction') != 'in':
                return [], False
            return message_meta.dm_echoes_of(self._db(), row['id'])
        return message_meta.echoes_of(self._db(), row['id'])

    def messages_by_ids(self, ids) -> List[Tuple[str, Dict]]:
        """[(space, row)] in the order asked; unknown ids are left out."""
        ids = list(ids)
        if len(ids) > MAX_IDS:
            raise ValueError(f'At most {MAX_IDS} ids')
        refs = [parse_message_id(i) for i in ids]
        db = self._db()
        cms = db.channel_messages_by_ids(sorted({i for s, i in refs if s == 'cm'}))
        dms = db.direct_messages_by_ids(sorted({i for s, i in refs if s == 'dm'}),
                                        chat_only=self._chat_only)
        message_meta.attach(db, list(cms.values()))
        resolve_authors(db, list(dms.values()))
        out, seen = [], set()
        for space, row_id in refs:
            row = (cms if space == 'cm' else dms).get(row_id)
            if row is not None and (space, row_id) not in seen:
                seen.add((space, row_id))
                out.append((space, row))
        return out

    # -- read markers ----------------------------------------------------------

    def read_marker_target(self, conversation_id: str, ts=None, message_id=None) -> Tuple[str, int]:
        """(read_status key, timestamp) for marking a conversation read up to
        ``ts`` (unix seconds) or up to the message ``message_id``. The
        timestamp is clamped to the newest message (and now): a marker never
        moves back, so one too far ahead would hide every later message."""
        self.get(conversation_id)
        kind, key = parse_conversation(conversation_id)
        if (ts is None) == (message_id is None):
            raise ValueError('Give ts or message_id')
        if message_id is not None:
            anchor = self._anchor(kind, key, message_id)
            if anchor is None:
                raise ValueError('message_id is required')
            value = anchor[0]
        else:
            if isinstance(ts, bool) or not isinstance(ts, int) or ts < 0:
                raise ValueError('ts must be a non-negative integer (unix seconds)')
            value = ts
        db = self._db()
        value = min(value, max(db.newest_message_ts(kind, key), 0), int(time.time()) + 60)
        if kind == 'c':
            slot = db.slot_of_channel(key)
            if slot is None:
                raise LookupError(f'No conversation {conversation_id}')
            return f'chan_{slot}', value
        return f'dm_pk_{key}', value


def page_time(value) -> Optional[int]:
    if value in (None, ''):
        return None
    if not isinstance(value, str) or not re.fullmatch('[0-9]{1,15}', value):
        raise ValueError('at must be unix seconds')
    return int(value)


def page_limit(value) -> int:
    if value in (None, ''):
        return DEFAULT_PAGE
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = 0
    if not 1 <= n <= MAX_PAGE:
        raise ValueError(f'limit must be an integer from 1 to {MAX_PAGE}')
    return n
