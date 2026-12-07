"""/api/v1 revision 5 without sockets: read markers in the notification
backlog, the hub's notify-mode markers, GET /contacts?changed_since and the
contact policy resource. The sockets are in test_ws_live.py."""

import sqlite3

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.services.notify_backlog import NotificationBacklog  # noqa: E402
from app.web.ws_hub import SCAN, SETTINGS, WsClient, WsHub  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402
from tests.fakes import OK, SELF_PUBKEY  # noqa: E402
from tests.v1_cases_contacts import fill  # noqa: E402

V1 = '/api/v1'
PASSWORD = 'owner password 1'
CHAT, REPEATER, PREFIX = 'c1' * 32, 'c2' * 32, 'ab' * 6


class _Dispatcher:
    """What NotificationBacklog needs when no message calls for an alert."""

    @staticmethod
    def context_and_name():
        raise AssertionError('no alerts expected here')


# -- the backlog ------------------------------------------------------------------------

def _read_events(db):
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.upsert_contact(CHAT, 'Anna', type=1)
    db.upsert_contact(REPEATER, 'Rpt', type=2)
    start = db.event_cursor()
    db.mark_read('chan_1', 5)
    db.mark_read(f'dm_pk_{CHAT}', 6)
    db.mark_read(f'dm_pk_{REPEATER}', 7)
    db.mark_read('legacy name key', 8)          # names no conversation
    return start


def test_backlog_reads_follow_the_role(db):
    start = _read_events(db)
    owner = NotificationBacklog(lambda: db, _Dispatcher(), 'owner').page(
        start, enabled=False, read_markers=True)
    viewer = NotificationBacklog(lambda: db, _Dispatcher(), 'viewer').page(
        start, enabled=False, read_markers=True)
    assert [(f['type'], f['ts']) for f in owner['frames']] == [('read', 5), ('read', 6),
                                                               ('read', 7)]
    assert owner['frames'][1]['conversation'] == f'd:{CHAT}'
    assert [f['ts'] for f in viewer['frames']] == [5, 6]
    assert owner['notifications'] == viewer['notifications'] == []
    assert all(f['cursor'] for f in owner['frames'])
    # Without asking: no frames key at all (GET /notifications stays as it was)
    plain = NotificationBacklog(lambda: db, _Dispatcher(), 'owner').page(start, enabled=False)
    assert 'frames' not in plain


def test_backlog_reads_count_toward_the_limit(db):
    start = _read_events(db)
    page = NotificationBacklog(lambda: db, _Dispatcher(), 'owner').page(
        start, limit=2, enabled=False, read_markers=True)
    assert [f['ts'] for f in page['frames']] == [5, 6] and page['more'] is True
    assert page['cursor'] == page['frames'][-1]['cursor']
    rest = NotificationBacklog(lambda: db, _Dispatcher(), 'owner').page(
        page['cursor'], limit=2, enabled=False, read_markers=True)
    assert [f['ts'] for f in rest['frames']] == [7]


def test_prefix_and_unnamed_conversations_never_reach_viewers(db):
    events = [
        {'seq': 1, 'conversation': f'd:{PREFIX}', 'data': {'ts': 1}},
        {'seq': 2, 'conversation': None, 'data': {'ts': 2}},
        {'seq': 3, 'conversation': 'c:abc', 'data': {'ts': 3}},
        {'seq': 4, 'conversation': 'x:odd', 'data': {'ts': 4}},
        {'seq': 5, 'conversation': 'c:abc', 'data': {'ts': True}},
        {'seq': 6, 'conversation': 'c:abc', 'data': None},
    ]
    owner = NotificationBacklog(lambda: db, _Dispatcher(), 'owner')._reads(db, events)
    viewer = NotificationBacklog(lambda: db, _Dispatcher(), 'viewer')._reads(db, events)
    assert sorted(owner) == [1, 3, 4]
    assert sorted(viewer) == [3]


def test_get_notifications_has_no_read_markers(make_app, db):
    app = make_app()
    start = _read_events(db)
    with signed_in_client(app) as c:
        body = c.get(f'{V1}/notifications?since={start}').get_json()
    assert 'frames' not in body and body['notifications'] == []


# -- the hub ------------------------------------------------------------------------------

def _event(type_, seq):
    return {'log': 'L', 'seq': seq, 'type': type_, 'kind': 'x', 'id': '1', 'ts': 0,
            'conversation': None, 'data': None}


def test_hub_scans_read_markers_only_for_clients_that_asked():
    hub = WsHub()
    asked, plain, full = (WsClient(None, f'k{i}', 'owner') for i in range(3))
    asked.notify_only = plain.notify_only = True
    asked.read_markers = True
    for c in (asked, plain, full):
        hub.register(c)
    hub.on_bus('sync.event', _event('read_marker.moved', 1))
    assert asked.get(0)[0] == [('L', 1, SCAN)]
    assert plain.get(0)[0] == [('L', 1, None)]
    assert full.get(0)[0][0][2] is not None             # the event frame


def test_hub_tells_notify_sockets_of_a_switch_change_once():
    hub = WsHub()
    quiet, full, other = (WsClient(None, key, 'owner') for key in
                          ('device:1', 'device:1', 'device:2'))
    quiet.notify_only = other.notify_only = True
    for c in (quiet, full, other):
        hub.register(c)
    assert hub.set_notify_prefs('device:1', enabled=False) == 2
    assert quiet.get(0)[0] == [(None, None, SETTINGS)]
    assert full.get(0)[0] == [] and other.get(0)[0] == []
    hub.set_notify_prefs('device:1', enabled=False, sound=True)     # no change
    assert quiet.get(0)[0] == []
    assert (quiet.notify_enabled, full.notify_enabled) == (False, False)


# -- GET /contacts?changed_since -------------------------------------------------------

def _age(db, key, seconds):
    with sqlite3.connect(db.db_path) as conn:
        conn.execute("UPDATE contacts SET lastmod = datetime('now', ?) WHERE public_key = ?",
                     (f'-{seconds} seconds', key))


def test_changed_since_returns_the_changed_rows_and_the_next_since(make_app, db):
    app = make_app()
    for i in range(5):
        db.upsert_contact(f'{i:02x}' * 32, f'N{i}', type=1)
    for i in range(5):
        _age(db, f'{i:02x}' * 32, 3600 * (i + 1))
    with signed_in_client(app) as c:
        everything = c.get(f'{V1}/contacts').get_json()
        assert 'as_of' not in everything and len(everything['contacts']) == 5
        now = c.get(f'{V1}/contacts?changed_since=0').get_json()
        assert len(now['contacts']) == 5
        as_of = now['as_of']
        recent = c.get(f'{V1}/contacts?changed_since={as_of - 2 * 3600}').get_json()
        assert sorted(x['name'] for x in recent['contacts']) == ['N0', 'N1']
        assert c.get(f'{V1}/contacts?changed_since={as_of}').get_json()['contacts'] == []
        db.upsert_contact('01' * 32, 'N1', type=1)             # heard again
        heard = c.get(f'{V1}/contacts?changed_since={as_of}').get_json()
        assert [x['name'] for x in heard['contacts']] == ['N1']
        assert heard['as_of'] >= as_of
        paged = c.get(f'{V1}/contacts?changed_since=0&limit=2').get_json()
        assert len(paged['contacts']) == 2 and paged['has_more'] is True
        for bad in ('-1', 'x', '1.5', '9' * 12):
            r = c.get(f'{V1}/contacts?changed_since={bad}')
            assert r.status_code == 400, bad


def test_changed_since_overlaps_instead_of_missing(db):
    db.upsert_contact(CHAT, 'Anna', type=1)
    rows, as_of = db.get_contacts_changed_since(0)
    rows_again, _ = db.get_contacts_changed_since(as_of)
    # written within the margin before the read: comes again rather than never
    assert [r['public_key'] for r in rows] == [r['public_key'] for r in rows_again] == [CHAT]


# -- the contact policy ----------------------------------------------------------------

@pytest.fixture
def policy_api(make_app, device, db):
    db.set_device_info(SELF_PUBKEY, 'Me')
    fill(db, device)
    device.commands.default('get_autoadd_config',
                            Event(EventType.AUTOADD_CONFIG, {'config': 0x04, 'max_hops': 0}))
    app = make_app(manager=device.dm)
    client = signed_in_client(app)
    client.mc_app = app
    return client


def test_policy_and_the_old_paths_agree(policy_api, db, device):
    r = policy_api.patch(f'{V1}/contacts/policy', json={'auto_ignore_new_adverts': True})
    assert r.status_code == 200, r.get_json()
    assert policy_api.get(f'{V1}/settings').get_json()['settings']['contacts'][
        'auto_ignore_new_adverts'] is True
    start = db.event_cursor()
    r = policy_api.patch(f'{V1}/settings', json={'contacts': {'auto_ignore_new_adverts': False}})
    assert r.status_code == 200
    assert policy_api.get(f'{V1}/contacts/policy').get_json()['policy'][
        'auto_ignore_new_adverts'] is False
    assert [e['type'] for e in db.read_events(start).events] == ['setting.changed']


def test_policy_checks_everything_before_the_radio(policy_api, device):
    device.commands.reply('send', OK)
    r = policy_api.patch(f'{V1}/contacts/policy',
                         json={'auto_add': {'hop_limit': 1}, 'manual_approval': 'yes'})
    assert r.status_code == 400
    assert device.commands.called('send') == []


def test_policy_unsupported_firmware(policy_api, device):
    device.commands.default('get_autoadd_config', Event(EventType.ERROR, {
        'error_code': 1, 'code_string': 'ERR_CODE_UNSUPPORTED_CMD'}))
    body = policy_api.get(f'{V1}/contacts/policy').get_json()['policy']
    assert body['auto_add'] == {'supported': False, 'types': None, 'overwrite_oldest': None,
                                'hop_limit': None}


def test_server_says_revision_5(make_app):
    with make_app().test_client() as c:
        body = c.get(f'{V1}/server').get_json()
    assert body['api_revision'] >= 5
    assert {'ws.notify_settings', 'ws.notify_read_markers', 'contacts.changed_since',
            'contacts.policy'} <= set(body['features'])


def _slow_read(*a, **kw):
    from concurrent.futures import TimeoutError as FuturesTimeoutError
    raise FuturesTimeoutError()


def test_policy_read_that_times_out_is_null_not_an_error(policy_api, device, monkeypatch):
    monkeypatch.setattr(device.dm.contacts, 'auto_add_policy', _slow_read)
    r = policy_api.get(f'{V1}/contacts/policy')
    assert r.status_code == 200 and r.get_json()['policy']['auto_add'] is None


def test_policy_write_done_then_a_slow_read_still_stores_the_rest(policy_api, device, db,
                                                                monkeypatch):
    device.commands.reply('send', OK)
    monkeypatch.setattr(device.dm.contacts, 'auto_add_policy', _slow_read)
    r = policy_api.patch(f'{V1}/contacts/policy',
                         json={'auto_add': {'hop_limit': 2}, 'auto_ignore_new_adverts': True})
    assert r.status_code == 200, r.get_json()
    assert device.commands.called('send')[-1].args[0] == bytes([0x3A, 0x04, 3])
    assert db.get_setting_json('auto_ignore_new_adverts') is True
    assert r.get_json()['policy']['auto_add'] is None


def test_policy_is_owner_only(make_app, db):
    app = make_app(auth='on')
    app.auth.reset_password(PASSWORD)
    viewer = app.auth.pair_with_password(PASSWORD, 'v', role='viewer')['token']
    c = app.test_client()
    h = {'X-MC-Token': viewer}
    assert c.get(f'{V1}/contacts/policy', headers=h).status_code == 403
    assert c.patch(f'{V1}/contacts/policy', headers=h,
                   json={'auto_ignore_new_adverts': True}).status_code == 403
