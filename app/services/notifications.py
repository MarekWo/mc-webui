"""Notification dispatcher (R17, ADR-003 section 4).

One evaluation per incoming message, on the server. The dispatcher listens
to ``new_message`` on the event bus (published by the channel and DM
receive paths, after blocked senders are dropped), decides the attention
with app/domain/notify_rules.py, and

- lends that decision to the Socket.IO bridge, which adds it to the
  ``new_message`` payload as ``notify`` (the web UI alerts on it, it no
  longer evaluates profiles itself);
- publishes ``notify`` on the bus for a message that alerts; the
  /api/v1/ws hub fans it out as a live-only frame (app/web/ws_hub.py).
  A push sink (UnifiedPush / ntfy) would be another subscriber.

``notify`` frames are not in the event log: they are a view of
``message.added`` (logged) through each recipient's settings, and a client
that was away uses unread counts, not a backlog of alerts.

Shared state (audit section 13 answer 3: profiles, the profile per channel,
channel mute, the channels) is cached. R6: ``new_message`` is published on
the radio loop, which never waits on SQLite, so the cache is loaded off it:
prime() at create_app, and a reload right after each change that may make it
stale (a ``sync.event``, delivered on the writer thread, reloads there on the
writer's connection; a radio-database switch reloads on its own thread). On
the loop a cold or stale cache is never read from the database: the decision
uses the last context (or fails open, before the first load), is not
memoized, and a reload is queued on the writer.

No Flask here: create_app passes the database getter and the own-name getter.
"""
import asyncio
import logging
import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Dict, Optional

from app.domain.ids import conversation_for_channel, conversation_for_dm
from app.domain.notify_rules import ALL, Decision, NotifyContext, evaluate, validate_profile
from app.events.bus import OWNER_ONLY

logger = logging.getLogger(__name__)

SETTING_KEY = 'notification_profiles'
NOTIFY_TOPIC = 'notify'
PREVIEW_MAX = 120

# sync.event types after which the cached context may be stale
_STALE_TYPES = ('channel.', 'setting.changed')
# A failing context load is retried from the loop at most this often (seconds)
RELOAD_RETRY_SEC = 30


class NotificationDispatcher:
    def __init__(self, get_db: Callable[[], Any], own_name: Callable[[], str] = lambda: '',
                 memo_size: int = 256, radio: Callable[[], Optional[str]] = lambda: None):
        self._get_db = get_db
        self._own_name = own_name
        # The key of the radio on the line, from memory: notification() runs
        # on the radio loop, which never reads SQLite
        self._live_radio = radio
        self._lock = threading.Lock()
        self._ctx: Optional[NotifyContext] = None
        self._channels: Dict[int, dict] = {}
        self._ctx_db = None              # (database, its file) the cache was read from
        self._stale = False              # set by invalidate(); the context is kept
                                         # for the loop until a reload replaces it
        self._gen = 0                    # bumped by invalidate(): a load that
                                         # raced with it is not kept
        self._reload_pending = False     # a reload is queued for the loop's sake
        self._failed_at: Optional[float] = None   # monotonic time of the last failed load
        self._memo: 'OrderedDict[tuple, Decision]' = OrderedDict()
        self._memo_size = memo_size
        self._subs = []

    # -- wiring ------------------------------------------------------------

    def attach(self, *buses) -> None:
        """Listen on each distinct bus (create_app's and, in tests, the fake
        radio's own). ``notify`` goes out on the bus the message came from."""
        seen = set()
        for bus in buses:
            if bus is None or id(bus) in seen:
                continue
            seen.add(id(bus))
            self._subs.append(bus.subscribe(self._on_message_for(bus), ['new_message']))
            self._subs.append(bus.subscribe(self._on_sync_event, ['sync.event']))

    def detach(self) -> None:
        for sub in self._subs:
            sub.unsubscribe()
        self._subs = []

    def _on_message_for(self, bus):
        def on_message(topic, payload):
            if not isinstance(payload, dict):
                return
            decision = self.decide(payload)
            if decision.alerts:
                bus.publish(NOTIFY_TOPIC, self.notification(payload, decision))
        return on_message

    def _on_sync_event(self, topic, event):
        type_ = (event or {}).get('type', '') if isinstance(event, dict) else ''
        if str(type_).startswith(_STALE_TYPES):
            self.invalidate()

    # -- context -----------------------------------------------------------

    def invalidate(self) -> None:
        """The cached context may be stale. Reloaded here unless this thread
        runs an asyncio loop (then queued on the writer): a ``sync.event`` is
        delivered on the writer thread, so the next message finds it current."""
        with self._lock:
            self._stale = True
            self._gen += 1
            self._memo.clear()
        if _on_loop():
            self._schedule_reload()
        else:
            self._context_gen()

    def prime(self) -> None:
        """Load the context now (create_app; a radio-database switch)."""
        if _on_loop():
            self._schedule_reload()
        else:
            self._context_gen()

    def _schedule_reload(self) -> None:
        """Reload off the loop: a job on the database's writer, or a thread
        of its own when there is none. One at a time."""
        db = self._get_db()
        if db is None:
            return                      # nothing to load from yet
        with self._lock:
            if self._reload_pending:
                return
            # A load that keeps failing is retried at most every RELOAD_RETRY_SEC,
            # not once per message from the loop
            if self._failed_at is not None and \
                    time.monotonic() - self._failed_at < RELOAD_RETRY_SEC:
                return
            self._reload_pending = True
        try:
            submit = getattr(db, 'submit', None)
            if callable(submit):
                submit(self._reload)
                return
        except Exception:
            pass
        threading.Thread(target=self._reload, name='notify-context', daemon=True).start()

    def _reload(self) -> None:
        with self._lock:
            self._reload_pending = False
        try:
            self._context_gen()
        except Exception as e:
            logger.warning(f"Notification context reload failed: {e}")

    def _context(self):
        ctx, channels, _gen = self._context_gen()
        return ctx, channels

    def _context_gen(self):
        """(ctx, channels, generation); generation None: do not memoize.

        A load that failed is used once and not cached: the next message tries
        again (review M1). On the loop nothing is loaded (R6): the last
        context, or an empty one, and a reload is queued."""
        db = self._get_db()
        source = (db, _db_file(db))
        with self._lock:
            current = self._ctx is not None and source == self._ctx_db
            if current and not self._stale:
                return self._ctx, self._channels, self._gen
            gen = self._gen
            if _on_loop():
                # Another radio's context would mute the wrong channels:
                # only this database's, else fail open
                ctx, channels = ((self._ctx, self._channels) if current
                                 else (NotifyContext(), {}))
                if not current:
                    # Decisions memoized for another file: its message ids
                    # (per-file autoincrement) would hit them
                    self._memo.clear()
                loop_fallback = True
            else:
                loop_fallback = False
        if loop_fallback:
            self._schedule_reload()
            return ctx, channels, None
        ctx, channels, ok = self._load(db)
        with self._lock:
            self._failed_at = None if ok else time.monotonic()
            if ok and gen == self._gen:
                if source != self._ctx_db:
                    self._memo.clear()
                self._ctx, self._channels, self._ctx_db = ctx, channels, source
                self._stale = False
        return ctx, channels, (gen if ok else None)

    @staticmethod
    def _load(db):
        # (ctx, channels, ok). Profiles that do not validate are left out: a
        # hand-edited setting must not break matching (review L4).
        if db is None:
            return NotifyContext(), {}, False
        try:
            raw = db.get_setting_json(SETTING_KEY, []) or []
            profiles = {}
            for p in raw if isinstance(raw, list) else []:
                if not isinstance(p, dict) or not isinstance(p.get('id'), str):
                    continue
                clean, err = validate_profile(p)
                if clean is None:
                    logger.warning(f"Notification profile {p.get('id')!r} ignored: {err}")
                    continue
                profiles[p['id']] = dict(clean, id=p['id'])
            ctx = NotifyContext(profiles=profiles,
                                channel_profiles=dict(db.get_channel_notify_profiles() or {}),
                                muted=frozenset(db.get_muted_channels() or ()))
            channels = {int(c['idx']): c for c in (db.get_channels() or []) if c.get('idx') is not None}
            return ctx, channels, True
        except Exception as e:      # never let notifications break message delivery
            logger.warning(f"Notification context could not be loaded: {e}")
            return NotifyContext(), {}, False

    def context_and_name(self):
        """(NotifyContext, own name): the shared state, for counts."""
        ctx, _channels = self._context()
        try:
            own = self._own_name() or ''
        except Exception:
            own = ''
        return ctx, own

    def profiles(self):
        """The profile definitions, in creation order."""
        ctx, _channels = self._context()
        return list(ctx.profiles.values())

    def radio(self) -> Optional[str]:
        """The key of the radio on the line, or None while unknown."""
        try:
            return (self._live_radio() or '').lower() or None
        except Exception:
            return None

    # -- decisions ---------------------------------------------------------

    def decide(self, message: dict) -> Decision:
        """The attention for one ``new_message`` payload. Memoized by
        (type, id), so the Socket.IO path and the WS path evaluate once."""
        ctx, _channels, gen = self._context_gen()   # first: a radio-DB swap clears the memo
        key = (message.get('type'), message.get('id'), bool(message.get('is_own')))
        if key[1] is not None:
            with self._lock:
                hit = self._memo.get(key)
            if hit is not None:
                return hit
        try:
            own = self._own_name() or ''
        except Exception:
            own = ''
        try:
            decision = evaluate(message, ctx, own)
        except Exception as e:
            logger.warning(f"Notification decision failed: {e}")
            decision = Decision(ALL)
        if key[1] is not None:
            with self._lock:
                if gen is None or gen != self._gen:
                    return decision      # an invalidate raced us: do not keep it (review L3)
                self._memo[key] = decision
                while len(self._memo) > self._memo_size:
                    self._memo.popitem(last=False)
        return decision

    def annotate(self, message: dict) -> dict:
        """What the Socket.IO ``new_message`` payload carries as ``notify``."""
        d = self.decide(message)
        return {'attention': d.attention, 'profile': d.profile_id}

    def notification(self, message: dict, decision: Decision, radio: Any = False) -> dict:
        """The ``notify`` bus payload (the WS frame body, plus OWNER_ONLY).

        Self-contained: a client may get it before or after the matching
        ``message.added`` event. ``radio``: the key of the radio the message
        belongs to when the caller knows it (the backlog: its database's);
        else the radio on the line.
        """
        is_dm = message.get('type') == 'dm'
        content = str(message.get('content') or '')
        preview = content if len(content) <= PREVIEW_MAX else content[:PREVIEW_MAX - 1] + '…'
        if is_dm:
            conversation = conversation_for_dm(message.get('contact_pubkey'))
            title = message.get('sender') or ''
            mid = f"dm:{message.get('id')}"
        else:
            _ctx, channels = self._context()
            ch = channels.get(_int(message.get('channel_idx'))) or {}
            conversation = conversation_for_channel(ch.get('channel_id'))
            title = ch.get('name') or f"#{message.get('channel_idx')}"
            mid = f"cm:{message.get('id')}"
        profile = None
        if decision.profile_id:
            ctx, _ = self._context()
            p = ctx.profiles.get(decision.profile_id) or {}
            profile = {'id': decision.profile_id, 'name': p.get('name')}
        if is_dm:
            # A post in a room server (R18) has its own reason; a plain text
            # from a room stays a 'dm'
            reason = 'room' if message.get('room') and message.get('txt_type') == 2 else 'dm'
        else:
            reason = 'profile' if decision.attention == 'profile' else 'channel'
        out = {
            'reason': reason,
            'profile': profile,
            'conversation': conversation,
            'message': mid,
            'title': title,
            # A room post's sender is its author (the title is the room), or
            # the author's key prefix when no contact matches
            'sender': (((message.get('author') or message.get('author_prefix'))
                        if reason == 'room' else None)
                       or message.get('sender') or ''),
            'preview': preview,
            'txt_type': message.get('txt_type', 0) or 0,
            'ts': _int(message.get('timestamp')),
            # The radio this alert belongs to (one app cache per radio, J3)
            'radio': self.radio() if radio is False else radio,
        }
        # Same reach as the message itself: a DM from a repeater, room server
        # or sensor, or a CLI text from anyone, reaches owners only.
        out[OWNER_ONLY] = bool(message.get(OWNER_ONLY))
        if is_dm and message.get('room'):
            # R18: a room DM is owner-only on Socket.IO (2.x), but its notify
            # reaches viewers when the room is shared with them
            out[OWNER_ONLY] = not message.get('room_shared')
        return out


def _on_loop() -> bool:
    """True on a thread running an asyncio loop (the test guard_loop uses)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _db_file(db):
    # The radio database is re-pointed in place at device connect (main.py
    # _choose_radio_db): the same object, another file
    try:
        return str(db.db_path) if db is not None else None
    except Exception:
        return None


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None
