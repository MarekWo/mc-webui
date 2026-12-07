"""R6 for the notification dispatcher (R17): its context is never loaded on
the radio loop.

``new_message`` is published on the asyncio radio loop, and the dispatcher
decides there. Its context (profiles, mute, channels) comes from SQLite, so
it is loaded off the loop: at create_app, and again after each change that
may make it stale (on the writer thread, right after the write). A cold
cache on the loop decides with the last context it had (or fails open) and
schedules a reload instead of reading the database.
"""

import asyncio
import threading

import pytest

from app.database import Database
from app.events.bus import EventBus
from app.services.notifications import NotificationDispatcher

KEY = 'b1' * 32


def chan(idx, content='hi', msg_id=1):
    return dict(type='channel', channel_idx=idx, sender='Bob', content=content,
                timestamp=1764400000, id=msg_id)


def on_loop(fn, *args):
    """Call ``fn`` on a thread running an asyncio loop, as the radio does."""
    async def run():
        return fn(*args)
    return asyncio.run(run())


def flush(db):
    """Wait until every job queued on the database's writer has run."""
    db.submit(lambda: None).result(5)


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / 'mc.db')
    d.upsert_channel(0, 'Public', '8b3387e9c5cdea6ac9e5edbaa115cd72')
    d.set_channel_notify(2, True, None)
    return d


# -- through the app and the fake radio --------------------------------------

def test_first_resolved_dm_after_start_reads_nothing_on_the_loop(make_app, device, db):
    """No warm-up: the R6 guard (strict in the suite) fails the test if the
    first new_message loads the context on the radio loop."""
    from meshcore.events import Event, EventType
    from tests.fakes import contact

    app = make_app(manager=device.dm)
    # In production the manager publishes on the app's bus, whose Socket.IO
    # bridge carries the dispatcher; the harness bus gets it here
    device.bus.socketio_bridge.notifications = app.notifications
    db.upsert_contact(KEY, 'Kosu', type=1)
    device.mc.add(contact(KEY))
    notes = []
    device.bus.subscribe(lambda t, p: notes.append(p), ['notify'])
    device.receive(Event(EventType.CONTACT_MSG_RECV, {
        'type': 'PRIV', 'SNR': 5.0, 'pubkey_prefix': KEY[:12], 'path_len': 1,
        'path_hash_mode': 0, 'txt_type': 0, 'sender_timestamp': 1764000000 - 10,
        'text': 'hello'}))
    assert [(n['reason'], n['title'], n['preview']) for n in notes] == [('dm', 'Kosu', 'hello')]
    emitted = [e.data for e in device.socketio.emits if e.event == 'new_message']
    assert [m['notify'] for m in emitted] == [{'attention': 'dm', 'profile': None}]


def test_a_change_is_loaded_before_the_next_message(make_app, device, db):
    """A sync.event reloads on the writer thread, so the next message on the
    loop finds a warm, current context."""
    app = make_app(manager=device.dm)
    assert on_loop(app.notifications.decide, chan(2, msg_id=1)).attention == 'muted'
    db.set_channel_notify(2, False, None)
    assert on_loop(app.notifications.decide, chan(2, msg_id=2)).attention == 'all'


# -- the dispatcher alone ----------------------------------------------------

def test_cold_cache_on_the_loop_fails_open_and_reloads_off_it(db):
    dispatcher = NotificationDispatcher(get_db=lambda: db)
    decision = on_loop(dispatcher.decide, chan(2, msg_id=1))
    assert decision.attention == 'all'          # nothing loaded yet: fail open
    flush(db)                                   # the reload it scheduled
    assert on_loop(dispatcher.decide, chan(2, msg_id=1)).attention == 'muted'   # not memoized


def test_invalidated_cache_on_the_loop_uses_the_last_context(db, monkeypatch):
    dispatcher = NotificationDispatcher(get_db=lambda: db)
    dispatcher.prime()
    gate = threading.Event()
    db.submit(gate.wait, 5)                     # hold the writer: the reload waits
    try:
        on_loop(dispatcher.invalidate)          # queued on the writer, not loaded here
        assert dispatcher._stale
        loads = []
        real = dispatcher._load
        monkeypatch.setattr(dispatcher, '_load', lambda d: (loads.append(1), real(d))[1])
        assert on_loop(dispatcher.decide, chan(2, msg_id=1)).attention == 'muted'
        assert loads == [] and dispatcher._memo == {}       # the stale one, not kept
    finally:
        gate.set()
    flush(db)
    assert not dispatcher._stale and loads == [1]           # reloaded on the writer


def test_a_reload_is_queued_once(db):
    dispatcher = NotificationDispatcher(get_db=lambda: db)
    gate = threading.Event()
    db.submit(gate.wait, 5)
    queued = []
    real_submit = db.submit
    try:
        db.submit = lambda fn, *a: (queued.append(fn), real_submit(fn, *a))[1]
        for i in range(3):
            on_loop(dispatcher.decide, chan(0, msg_id=i))
    finally:
        del db.submit
        gate.set()
    assert len(queued) == 1
    flush(db)
    assert dispatcher._ctx is not None


def test_a_repointed_radio_database_is_not_read_on_the_loop(db, tmp_path):
    """main.py switches the radio's file in place (same object, new path)."""
    other = Database(tmp_path / 'other.db')

    class Repointed:
        current = db

        @property
        def db_path(self):
            return self.current.db_path

        def __getattr__(self, name):
            return getattr(self.current, name)
    radio_db = Repointed()
    dispatcher = NotificationDispatcher(get_db=lambda: radio_db)
    dispatcher.prime()
    Repointed.current = other
    assert on_loop(dispatcher.decide, chan(2, msg_id=1)).attention == 'all'   # not the old file's mute
    flush(other)
    dispatcher.invalidate()
    Repointed.current = db
    assert dispatcher.decide(chan(2, msg_id=2)).attention == 'muted'          # off the loop: reloaded


def test_off_the_loop_a_cold_cache_still_loads_in_place(db):
    dispatcher = NotificationDispatcher(get_db=lambda: db)
    assert dispatcher.decide(chan(2, msg_id=1)).attention == 'muted'


def test_prime_loads_the_context(db):
    dispatcher = NotificationDispatcher(get_db=lambda: db)
    dispatcher.attach(EventBus())
    dispatcher.prime()
    assert dispatcher._ctx is not None and 2 in dispatcher._ctx.muted


def test_create_app_primes_the_dispatcher(make_app):
    app = make_app()
    assert app.notifications._ctx is not None


def test_memo_of_another_file_is_not_used_on_the_loop(db, tmp_path):
    """Message ids are per file: a decision memoized for the old file must
    not answer for the same id in the new one (review of 330ee34)."""
    other = Database(tmp_path / 'other.db')

    class Repointed:
        current = db

        @property
        def db_path(self):
            return self.current.db_path

        def __getattr__(self, name):
            return getattr(self.current, name)
    radio_db = Repointed()
    dispatcher = NotificationDispatcher(get_db=lambda: radio_db)
    dispatcher.prime()
    assert on_loop(dispatcher.decide, chan(2, msg_id=7)).attention == 'muted'   # memoized
    Repointed.current = other
    assert on_loop(dispatcher.decide, chan(2, msg_id=7)).attention == 'all'     # not the memo
    flush(other)


def test_a_failing_load_is_not_retried_per_message(db, monkeypatch):
    dispatcher = NotificationDispatcher(get_db=lambda: db)
    calls = []
    from app.domain.notify_rules import NotifyContext
    monkeypatch.setattr(dispatcher, '_load', lambda d: (calls.append(1), (NotifyContext(), {}, False))[1])
    for i in range(5):
        assert on_loop(dispatcher.decide, chan(2, msg_id=i)).attention == 'all'   # fail open
        flush(db)
    assert calls == [1]          # one reload, then RELOAD_RETRY_SEC before the next
    dispatcher._failed_at -= 3600
    on_loop(dispatcher.decide, chan(2, msg_id=9))
    flush(db)
    assert calls == [1, 1]


def test_identity_switch_invalidates_even_when_it_fails(make_app, monkeypatch):
    """create_app wires on_device_identity only outside testing; check the
    hook's shape directly: invalidate() runs in a finally."""
    import inspect
    from app import main
    src = inspect.getsource(main.create_app)
    hook = src[src.index('def _on_device_identity'):src.index('device_manager.on_device_identity =')]
    assert 'finally:' in hook and 'notifications.invalidate()' in hook.split('finally:')[1]
