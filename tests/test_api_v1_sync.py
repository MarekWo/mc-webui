"""R16: GET /api/v1/sync and app/services/sync.py."""

import pytest

from app.services.sync import (HIDDEN_FROM_VIEWERS, SyncService, parse_cursor, public_event,
                               render, visible_to)

REPEATER = 'ab' * 32


@pytest.fixture
def sync(db):
    return SyncService(lambda: db)


def test_visible_to():
    for prefix in HIDDEN_FROM_VIEWERS:
        assert visible_to('owner', prefix + 'finished')
        assert not visible_to('viewer', prefix + 'finished')
        assert not visible_to(None, prefix + 'changed')
    assert visible_to('viewer', 'message.added')
    assert visible_to('viewer', 'read_marker.moved')


def test_parse_cursor():
    assert parse_cursor('0123abcd.42') == '0123abcd.42'
    assert parse_cursor('0123abcd.42~later-part') == '0123abcd.42'    # composite, radio first
    for bad in (None, '', 'garbage', '0123.x', 'a' * 300, '.5', 'a b.1', 42):
        assert parse_cursor(bad) is None, bad


def test_public_event_and_render():
    ev = {'log': 'abcd', 'seq': 7, 'ts': 1, 'type': 't', 'kind': 'k', 'id': '1',
          'conversation': None, 'data': None}
    pub = public_event(ev)
    assert pub == {'cursor': 'abcd.7', 'ts': 1, 'type': 't', 'kind': 'k', 'id': '1',
                   'conversation': None, 'data': None}
    assert render(ev) == ('abcd', 7, pub)


def test_without_a_cursor_resync_at_the_head(sync, db):
    db.mark_read('chan_0', 1)
    page = sync.page(None)
    assert page == {'events': [], 'cursor': db.event_cursor(), 'more': False,
                    'resync_required': True, 'resync_reason': 'no_cursor', 'radio': None}
    assert sync.page('x' * 257)['resync_required']


def test_pages_follow_the_cursor(sync, db):
    start = db.event_cursor()
    for i in range(3):
        db.mark_read(f'chan_{i}', 10)
    first = sync.page(start, limit=2)
    assert len(first['events']) == 2 and first['more'] and not first['resync_required']
    assert first['cursor'] == first['events'][-1]['cursor']
    rest = sync.page(first['cursor'], limit=2)
    assert len(rest['events']) == 1 and not rest['more']
    assert sync.page(rest['cursor'])['events'] == []
    assert sync.page(rest['cursor'] + '~future')['events'] == []


def test_viewers_skip_owner_events_but_the_cursor_moves(sync, db):
    start = db.event_cursor()
    db.add_repeater(REPEATER)
    db.mark_read('chan_0', 10)
    owner = sync.page(start, limit=1, role='owner')
    assert [e['type'] for e in owner['events']] == ['repeater.changed']
    viewer = sync.page(start, limit=1, role='viewer')
    assert viewer['events'] == [] and viewer['more']               # empty, yet more
    assert viewer['cursor'] == owner['cursor']
    after = sync.page(viewer['cursor'], role='viewer')
    assert [e['type'] for e in after['events']] == ['read_marker.moved']


def test_limit_bounds(sync):
    for bad in (0, 1001):
        with pytest.raises(ValueError):
            sync.page(None, limit=bad)


# ---------------------------------------------------------------- over HTTP

@pytest.fixture
def owner(client):
    return client


@pytest.mark.parametrize('query', ['limit=0', 'limit=1001', 'limit=abc', 'limit=-1'])
def test_bad_limit_is_a_400(owner, query):
    resp = owner.get('/api/v1/sync?' + query)
    assert resp.status_code == 400
    assert resp.get_json()['error']['code'] == 'invalid_request'


def test_default_limit_and_follow(owner, db):
    start = db.event_cursor()
    for i in range(3):
        db.mark_read(f'chan_{i}', 10)
    body = owner.get('/api/v1/sync', query_string={'since': start}).get_json()
    assert len(body['events']) == 3 and not body['more'] and body['cursor'] == db.event_cursor()
    again = owner.get('/api/v1/sync', query_string={'since': body['cursor'], 'limit': ''})
    assert again.get_json()['events'] == []


def test_server_advertises_sync(owner):
    assert 'sync' in owner.get('/api/v1/server').get_json()['features']


def test_a_viewer_token_reads_the_feed(make_app, db):
    pytest.importorskip('meshcore')
    app = make_app(auth='on')
    app.auth.reset_password('owner password 1')
    token = app.auth.pair_with_password('owner password 1', 'v', role='viewer')['token']
    start = db.event_cursor()
    db.add_repeater(REPEATER)
    db.mark_read('chan_0', 10)
    with app.test_client() as c:
        resp = c.get('/api/v1/sync', query_string={'since': start},
                     headers={'X-MC-Token': token})
        assert resp.status_code == 200
        assert [e['type'] for e in resp.get_json()['events']] == ['read_marker.moved']
        assert c.get('/api/v1/sync').status_code == 401
