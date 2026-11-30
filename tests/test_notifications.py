"""The notification dispatcher (R17, app/services/notifications.py) and its
Socket.IO side: the server's decision rides on ``new_message``."""
import ast
from pathlib import Path

import pytest

from app.database import Database
from app.events.bus import OWNER_ONLY, EventBus
from app.services import notifications as notifications_module
from app.services.notifications import NotificationDispatcher
from app.web.wiring import wire_event_subscribers
from tests.fakes import FakeSocketIO

PUB = 'ab' * 32
MENTIONS = {'id': 'p1', 'name': 'Mentions', 'match': 'any', 'rules': [{'type': 'mention'}]}


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / 'mc.db')
    d.upsert_channel(0, 'Public', '8b3387e9c5cdea6ac9e5edbaa115cd72')
    d.upsert_channel(1, '#mcwebui', None)
    d.set_setting_json('notification_profiles', [MENTIONS])
    d.set_channel_notify(1, False, 'p1')
    d.set_channel_notify(2, True, None)
    return d


@pytest.fixture
def wired(db):
    bus = EventBus()
    sio = FakeSocketIO()
    dispatcher = NotificationDispatcher(get_db=lambda: db, own_name=lambda: 'MarWoj')
    wire_event_subscribers(bus, sio, dispatcher)
    dispatcher.attach(bus)
    notes = []
    bus.subscribe(lambda t, p: notes.append(p), ['notify'])
    return bus, sio, dispatcher, notes


def chan(idx, content='hi', msg_id=1, **kw):
    return dict(type='channel', channel_idx=idx, sender='Bob', content=content,
                timestamp=1764400000, id=msg_id, **kw)


def emitted(sio):
    return [e.data for e in sio.emits if e.event == 'new_message']


def test_socketio_payload_carries_the_decision_and_bus_payload_is_untouched(wired):
    bus, sio, _, notes = wired
    payload = chan(0)
    bus.publish('new_message', payload)
    assert emitted(sio)[0]['notify'] == {'attention': 'all', 'profile': None}
    assert 'notify' not in payload
    assert len(notes) == 1


def test_profile_channel_alerts_on_a_mention_only(wired):
    bus, sio, _, notes = wired
    bus.publish('new_message', chan(1, 'nothing here', msg_id=1))
    bus.publish('new_message', chan(1, 'hey MARWOJ', msg_id=2))
    assert [m['notify']['attention'] for m in emitted(sio)] == ['quiet', 'profile']
    assert len(notes) == 1
    n = notes[0]
    assert n['reason'] == 'profile' and n['profile'] == {'id': 'p1', 'name': 'Mentions'}
    assert n['message'] == 'cm:2' and n['title'] == '#mcwebui'


def test_muted_and_own_messages_send_no_notify(wired):
    bus, sio, _, notes = wired
    bus.publish('new_message', chan(2))
    bus.publish('new_message', chan(0, is_own=True, msg_id=9))
    assert [m['notify']['attention'] for m in emitted(sio)] == ['muted', 'own']
    assert notes == []


def test_notify_frame_shape_for_a_channel(wired, db):
    bus, _, _, notes = wired
    bus.publish('new_message', chan(0, 'x' * 300))
    n = notes[0]
    cid = [c for c in db.get_channels() if c['idx'] == 0][0]['channel_id']
    assert n['conversation'] == f'c:{cid}'
    assert n['title'] == 'Public' and n['sender'] == 'Bob' and n['reason'] == 'channel'
    assert len(n['preview']) == notifications_module.PREVIEW_MAX
    assert n[OWNER_ONLY] is False


def test_dm_from_a_non_chat_sender_is_owner_only(wired):
    bus, sio, _, notes = wired
    bus.publish('new_message', {'type': 'dm', 'contact_pubkey': PUB, 'sender': 'Rep',
                                'content': 'ok', 'id': 5, 'txt_type': 1, OWNER_ONLY: True})
    assert notes[0][OWNER_ONLY] is True
    assert notes[0]['conversation'] == f'd:{PUB}' and notes[0]['message'] == 'dm:5'
    # the Socket.IO copy still goes to the owners' room, with the decision
    e = [e for e in sio.emits if e.event == 'new_message'][0]
    assert e.kwargs.get('to') == 'owners' and e.data['notify']['attention'] == 'dm'


def test_one_evaluation_per_message(wired, monkeypatch):
    bus, _, dispatcher, _ = wired
    calls = []
    real = notifications_module.evaluate
    monkeypatch.setattr(notifications_module, 'evaluate',
                        lambda *a: (calls.append(1), real(*a))[1])
    bus.publish('new_message', chan(0, msg_id=42))
    assert len(calls) == 1          # bridge + dispatcher share it


def test_profile_change_via_the_database_is_seen(db):
    """2.x routes change mute/profile through the facade, which logs a
    sync.event; the dispatcher drops its cache on it."""
    bus = EventBus()
    db.attach_event_sink(lambda event: bus.publish('sync.event', event))   # as create_app
    dispatcher = NotificationDispatcher(get_db=lambda: db, own_name=lambda: 'MarWoj')
    dispatcher.attach(bus)
    assert dispatcher.decide(chan(1, 'plain', msg_id=1)).attention == 'quiet'
    db.set_channel_notify(1, True, None)
    assert dispatcher.decide(chan(1, 'plain', msg_id=2)).attention == 'muted'


def test_settings_change_drops_the_cache(db):
    dispatcher = NotificationDispatcher(get_db=lambda: db, own_name=lambda: 'MarWoj')
    bus = EventBus()
    dispatcher.attach(bus)
    assert dispatcher.decide(chan(1, 'marwoj', msg_id=1)).attention == 'profile'
    db.attach_event_sink(lambda event: bus.publish('sync.event', event))
    db.set_setting_json('notification_profiles', [])
    assert dispatcher.decide(chan(1, 'marwoj', msg_id=2)).attention == 'all'   # fail open


def test_own_name_is_read_per_message(db):
    name = {'v': 'MarWoj'}
    dispatcher = NotificationDispatcher(get_db=lambda: db, own_name=lambda: name['v'])
    assert dispatcher.decide(chan(1, 'hi renamed', msg_id=1)).attention == 'quiet'
    name['v'] = 'renamed'
    assert dispatcher.decide(chan(1, 'hi renamed', msg_id=2)).attention == 'profile'


def test_radio_database_swap_reloads(db, tmp_path):
    other = Database(tmp_path / 'other.db')
    current = {'db': db}
    dispatcher = NotificationDispatcher(get_db=lambda: current['db'], own_name=lambda: '')
    assert dispatcher.decide(chan(2, msg_id=1)).attention == 'muted'
    current['db'] = other
    assert dispatcher.decide(chan(2, msg_id=1)).attention == 'all'


def test_no_database_fails_open():
    dispatcher = NotificationDispatcher(get_db=lambda: None)
    assert dispatcher.decide(chan(0)).attention == 'all'


def test_a_broken_database_does_not_stop_the_message():
    class Broken:
        def __getattr__(self, name):
            raise RuntimeError('disk gone')
    bus, sio = EventBus(), FakeSocketIO()
    dispatcher = NotificationDispatcher(get_db=lambda: Broken())
    wire_event_subscribers(bus, sio, dispatcher)
    dispatcher.attach(bus)
    bus.publish('new_message', chan(0))
    assert emitted(sio)[0]['notify']['attention'] == 'all'


def test_create_app_wires_the_dispatcher(make_app):
    app = make_app()
    assert app.notifications is not None
    assert app.events.socketio_bridge.notifications is app.notifications


def test_service_has_no_flask_import():
    tree = ast.parse(Path(notifications_module.__file__).read_text(encoding='utf-8'))
    mods = [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
    mods += [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert not [m for m in mods if m.startswith('flask') or m.startswith('app.web')
                or m.startswith('app.routes')]


def test_a_failed_load_is_not_cached(db):
    """Review M1: one SQLite error must not leave muted channels alerting."""
    state = {'fail': True}

    class Flaky:
        def __getattr__(self, name):
            if state['fail']:
                raise RuntimeError('database is locked')
            return getattr(db, name)
    flaky = Flaky()
    dispatcher = NotificationDispatcher(get_db=lambda: flaky)
    assert dispatcher.decide(chan(2, msg_id=1)).attention == 'all'      # fail open, once
    state['fail'] = False
    assert dispatcher.decide(chan(2, msg_id=1)).attention == 'muted'    # not memoized either


def test_a_malformed_profile_is_ignored(db):
    """Review L4: a hand-edited setting must not break matching."""
    db.set_setting_json('notification_profiles', [
        {'id': 'p1', 'name': 'Bad', 'match': 'any', 'rules': [{'type': 'text', 'value': 5}, 'x']},
        {'id': 'p2', 'name': 'Good', 'match': 'any', 'rules': [{'type': 'text', 'value': 'go'}]}])
    db.set_channel_notify(3, False, 'p2')
    dispatcher = NotificationDispatcher(get_db=lambda: db)
    assert dispatcher.decide(chan(1, msg_id=1)).attention == 'all'      # p1 dropped: fail open
    assert dispatcher.decide(chan(3, 'go now', msg_id=2)).attention == 'profile'


# -- room servers (R18) ----------------------------------------------------------

def room_post(msg_id=7, **kw):
    base = {'type': 'dm', 'contact_pubkey': PUB, 'sender': 'Room', 'content': 'a post',
            'id': msg_id, 'txt_type': 2, 'room': True, 'author_prefix': 'a1b2c3d4',
            'author': 'Alice', 'room_muted': False, 'backlog': False, 'room_shared': True,
            OWNER_ONLY: True}
    base.update(kw)
    return base


def test_room_post_notifies_with_reason_room(wired):
    bus, sio, _, notes = wired
    bus.publish('new_message', room_post())
    assert notes[0]['reason'] == 'room' and notes[0][OWNER_ONLY] is False
    # ... while the Socket.IO copy (2.x) still goes to the owners only
    e = [e for e in sio.emits if e.event == 'new_message'][0]
    assert e.kwargs.get('to') == 'owners'
    assert (notes[0]['title'], notes[0]['sender']) == ('Room', 'Alice')
    assert notes[0]['conversation'] == f'd:{PUB}' and notes[0]['message'] == 'dm:7'
    # the web UI keeps alerting on 'dm' (app.js messageWantsAttention)
    assert emitted(sio)[0]['notify']['attention'] == 'dm'


def test_an_unknown_room_author_is_named_by_its_key_prefix(wired):
    bus, _, _, notes = wired
    bus.publish('new_message', room_post(author=None))
    assert (notes[0]['title'], notes[0]['sender']) == ('Room', 'a1b2c3d4')


def test_a_plain_text_from_a_room_names_the_room(wired):
    bus, _, _, notes = wired
    bus.publish('new_message', room_post(txt_type=0, author=None, author_prefix=None))
    assert notes[0]['sender'] == 'Room'


def test_hidden_room_post_stays_owner_only(wired):
    bus, _, _, notes = wired
    bus.publish('new_message', room_post(room_shared=False))
    assert notes[0][OWNER_ONLY] is True


def test_plain_text_from_a_room_is_a_dm(wired):
    bus, _, _, notes = wired
    bus.publish('new_message', room_post(txt_type=0))
    assert notes[0]['reason'] == 'dm'


def test_muted_room_does_not_notify(wired):
    bus, sio, _, notes = wired
    bus.publish('new_message', room_post(room_muted=True))
    assert notes == [] and emitted(sio)[0]['notify']['attention'] == 'muted'


def test_backlog_after_a_login_is_quiet(wired):
    bus, sio, _, notes = wired
    bus.publish('new_message', room_post(backlog=True))
    assert notes == [] and emitted(sio)[0]['notify']['attention'] == 'quiet'


def test_room_flags_only_count_for_rooms(wired):
    bus, _, _, notes = wired
    bus.publish('new_message', {'type': 'dm', 'contact_pubkey': PUB, 'sender': 'Kosu',
                                'content': 'x', 'id': 9, 'txt_type': 0, 'backlog': True,
                                'room_muted': True})
    assert notes[0]['reason'] == 'dm'
