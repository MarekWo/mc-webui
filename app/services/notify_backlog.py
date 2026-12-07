"""The alerts a client missed (docs/v3/api-v1-gaps.md J2). Flask-free.

``notify`` frames are live-only: a phone that was asleep replays
``message.added`` events, which do not say whether the owner's rules want an
alert. ``page`` answers that for the events after a cursor, with the same
rules (app/domain/notify_rules.py) and the same reach as the live frames:
the viewer filter of the read model, no blocked senders, no own messages,
and nothing that has been read meanwhile. Evaluated when asked, nothing is
stored: a profile changed since counts as it is now.

A post a room re-sent as backlog after a login is quiet, as live. Live, the
session's login time decides; here the age of the post on arrival does, with
the room's clock offset measured at the last login.
"""

from typing import Dict, Optional

from app.domain.notify_rules import evaluate
from app.services.conversations import ROOM_TYPE, resolve_authors
from app.services.sync import make_cursor, parse_cursor, radio_of
from app.storage.radio_db.events import cursor_of

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
SCAN_PAGE = 500
LATE_POST_SEC = 900        # a post this old on arrival is backlog, not news
MAX_SCAN_PAGES = 4         # events looked at per request; ``more`` says go on
READ_MARKER_MOVED = 'read_marker.moved'


class NotificationBacklog:
    def __init__(self, db, dispatcher, role: Optional[str] = 'owner'):
        self._db = db
        self._dispatcher = dispatcher
        self._owner = role == 'owner'

    # Per request: one read of the channels; per page of events: one read each
    # of the channel messages, the DMs, their peers and their authors.

    def page(self, since, limit: int = DEFAULT_LIMIT, enabled: bool = True,
             sound: bool = True, read_markers: bool = False) -> dict:
        """``read_markers`` (a notify-mode /ws that asked for them, API
        revision 5): the read markers that moved after ``since`` as well, in
        ``frames`` together with the alerts, in log order; they count
        toward ``limit``. Never part of GET /notifications."""
        if not 1 <= int(limit) <= MAX_LIMIT:
            raise ValueError(f'limit must be between 1 and {MAX_LIMIT}')
        db = self._db()
        cursor = parse_cursor(since)
        out, frames, more, channels = [], [], False, {}
        radio = radio_of(db)
        for scanned in range(MAX_SCAN_PAGES):
            page = db.read_events(cursor, SCAN_PAGE)
            if page.resync_required:
                return self._answer(radio, [], page.cursor, False, page.reason,
                                    [] if read_markers else None)
            added = [e for e in page.events if e['type'] == 'message.added']
            found = self._notifications(db, added, channels, radio) if enabled else {}
            if read_markers:
                found.update(self._reads(db, [e for e in page.events
                                              if e['type'] == READ_MARKER_MOVED]))
            for e in page.events:
                body = found.get(e['seq'])
                if body is None:
                    continue
                cursor = cursor_of(e)
                # Resume point right after this alert (since of a next call,
                # the cursor of a notify-mode /ws resume)
                if body.get('type') == 'read':
                    frames.append(dict(body, cursor=make_cursor(cursor)))
                else:
                    item = dict(body, sound=sound, cursor=make_cursor(cursor))
                    out.append(item)
                    frames.append({'type': 'notify', 'notify': item})
                if len(frames) >= limit:
                    return self._answer(radio, out, cursor, cursor != page.cursor or page.more,
                                        None, frames if read_markers else None)
            cursor, more = page.cursor, page.more
            if not more:
                break
        return self._answer(radio, out, cursor, more, None, frames if read_markers else None)

    @staticmethod
    def _answer(radio, items, cursor, more, reason, frames=None) -> dict:
        answer = {'notifications': items, 'cursor': make_cursor(cursor), 'more': more,
                  'resync_required': reason is not None, 'resync_reason': reason,
                  'radio': radio}
        if frames is not None:
            answer['frames'] = frames
        return answer

    # -- read markers (notify-mode /ws, API revision 5) --------------------------

    def _reads(self, db, events) -> Dict[int, dict]:
        """{event seq: read frame} of the read markers the caller may see.

        Read markers are the server's (one per conversation, shared by all
        clients). An owner gets every one that names a conversation; a
        viewer only those of conversations it may read: channels, and DMs
        with the contacts GET /conversations lists for it (chat contacts
        and shared rooms). Prefix conversations are owners' only."""
        out, wanted = {}, {}
        for e in events:
            conversation = e.get('conversation')
            ts = (e.get('data') or {}).get('ts')
            if not isinstance(conversation, str) or isinstance(ts, bool) or not isinstance(ts, int):
                continue
            out[e['seq']] = {'type': 'read', 'conversation': conversation, 'ts': ts}
            if not self._owner and conversation.startswith('d:'):
                wanted.setdefault(conversation[2:], []).append(e['seq'])
        if self._owner:
            return out
        for seq, frame in list(out.items()):
            if not frame['conversation'].startswith(('c:', 'd:')):
                out.pop(seq)
        keys = [k for k in wanted if len(k) == 64]
        visible = db.dm_peers(keys, chat_only=True) if keys else {}
        for key, seqs in wanted.items():
            if key not in visible:
                for seq in seqs:
                    out.pop(seq, None)
        return out

    # -- one page of events ------------------------------------------------------

    def _notifications(self, db, events, channels: Dict, radio=None) -> Dict[int, dict]:
        """{event seq: notify body} of the events that call for an alert."""
        cms = db.channel_messages_by_ids([int(e['id']) for e in events
                                          if e['kind'] == 'channel_message'])
        dms = db.direct_messages_by_ids([int(e['id']) for e in events
                                         if e['kind'] == 'direct_message'],
                                        chat_only=not self._owner)
        if not cms and not dms:
            return {}
        resolve_authors(db, list(dms.values()))
        ctx, own = self._dispatcher.context_and_name()
        if cms and not channels:
            channels.update((c['channel_id'], c) for c in db.channel_summaries())
        peers = db.dm_peers([r['contact_pubkey'] for r in dms.values()
                             if r['direction'] == 'in' and len(r['contact_pubkey'] or '') == 64],
                            chat_only=not self._owner)
        out = {}
        for e in events:
            if e['kind'] == 'channel_message':
                message = self._channel(cms.get(int(e['id'])), channels)
            else:
                message = self._direct(dms.get(int(e['id'])), peers)
            if message is None:
                continue
            decision = evaluate(message, ctx, own)
            if decision.alerts:
                body = self._dispatcher.notification(message, decision, radio=radio)
                body.pop('owner_only', None)       # the reads above filtered already
                out[e['seq']] = body
        return out

    @staticmethod
    def _channel(row, channels) -> Optional[dict]:
        channel = channels.get(row['channel_id']) if row else None
        if channel is None or row['is_own'] or row['timestamp'] <= (channel['read_ts'] or 0):
            return None
        return {'type': 'channel', 'id': row['id'], 'channel_idx': channel['idx'],
                'sender': row['sender'], 'content': row['content'],
                'timestamp': row['timestamp'], 'txt_type': row['txt_type'], 'is_own': False}

    @staticmethod
    def _direct(row, peers: Dict[str, dict]) -> Optional[dict]:
        pk = (row or {}).get('contact_pubkey') or ''
        peer = peers.get(pk)
        if peer is None or row['direction'] != 'in' or row['timestamp'] <= (peer['read_ts'] or 0):
            return None
        message = {'type': 'dm', 'id': row['id'], 'contact_pubkey': pk,
                   'sender': peer.get('name') or pk[:12], 'content': row['content'],
                   'timestamp': row['timestamp'], 'txt_type': row['txt_type'] or 0}
        if peer['peer_type'] == ROOM_TYPE:
            author = row.get('author') or {}
            message.update(room=True, room_muted=bool(peer.get('room_muted')),
                           author=author.get('name'), author_prefix=row.get('author_prefix'),
                           room_shared=True, backlog=_late_post(row, peer))
        return message


def _late_post(row, room) -> bool:
    """The post was already old when it arrived (on the room's clock)."""
    sent, at, server = (row.get('sender_timestamp'), room.get('last_login_at'),
                        room.get('last_login_server_ts'))
    if not all(isinstance(v, int) for v in (sent, at, server)):
        return False
    return row['timestamp'] - (sent + at - server) > LATE_POST_SEC
