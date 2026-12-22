"""R16: sending and read markers on /api/v1, and the shared text rule."""

import pytest

from app.domain.messages import MAX_TEXT_BYTES, check_text, too_long_error

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from tests.fakes import contact  # noqa: E402

PK = 'c1' * 32
TOO_LONG = 'ż' * 101          # 202 bytes, 101 characters


def test_check_text():
    assert check_text('  hi  ') == 'hi'
    assert check_text('x' * MAX_TEXT_BYTES) == 'x' * MAX_TEXT_BYTES
    for bad in ('', '   ', None, 5):
        with pytest.raises(ValueError):
            check_text(bad)
    with pytest.raises(ValueError, match='202 bytes'):
        check_text(TOO_LONG)
    assert too_long_error('ok') is None


@pytest.mark.parametrize('path, body', [
    ('/api/messages', {'text': TOO_LONG}),
    ('/api/dm/messages', {'recipient': 'Kosu', 'text': TOO_LONG}),
])
def test_2x_routes_use_the_same_rule(client, path, body):
    resp = client.post(path, json=body)
    assert resp.status_code == 400
    assert resp.get_json()['error'] == too_long_error(TOO_LONG)


@pytest.fixture
def v1(make_app, device, db):
    app = make_app(manager=device.dm, auth='off')
    db.upsert_contact(PK, 'Kosu', type=1)
    return app.test_client()


def test_dm_send_returns_the_stored_message(v1, device, db):
    device.mc.add(contact(PK))
    resp = v1.post(f'/api/v1/conversations/d:{PK}/messages', json={'text': 'psst'})
    assert resp.status_code == 201, resp.get_json()
    msg = resp.get_json()['message']
    assert msg['id'].startswith('dm:') and msg['own'] and msg['conversation'] == f'd:{PK}'
    assert msg['delivery']['status'] in ('pending', 'delivered')
    for task in list(device.dm.direct._retry_tasks.values()):
        task.cancel()


def test_dm_to_a_contact_not_on_the_radio(v1, device):
    """T27: 409 not_on_device, nothing sent; the same client_id goes out once
    the contact is there. An unknown contact stays a 404."""
    body = {'text': 'psst', 'client_id': 'aaaabbbb-1'}
    resp = v1.post(f'/api/v1/conversations/d:{PK}/messages', json=body)
    assert resp.status_code == 409
    assert resp.get_json()['error']['code'] == 'not_on_device'
    assert device.commands.calls == []
    resp = v1.post(f"/api/v1/conversations/d:{'9' * 64}/messages", json=body)
    assert resp.status_code == 404 and resp.get_json()['error']['code'] == 'not_found'
    device.mc.add(contact(PK))
    resp = v1.post(f'/api/v1/conversations/d:{PK}/messages', json=body)
    assert resp.status_code == 201, resp.get_json()
    for task in list(device.dm.direct._retry_tasks.values()):
        task.cancel()


def test_bad_bodies(v1):
    for body in (None, [], {'text': 5}, {}):
        resp = v1.post(f'/api/v1/conversations/d:{PK}/messages', json=body)
        assert resp.status_code == 400, body
    resp = v1.post(f'/api/v1/conversations/d:{PK}/read', json={'ts': 1, 'message_id': 'dm:1'})
    assert resp.status_code == 400


def test_read_marker_never_moves_back(v1, db):
    db.insert_direct_message(PK, 'in', 'a', 100)
    db.insert_direct_message(PK, 'in', 'b', 200)
    assert v1.post(f'/api/v1/conversations/d:{PK}/read', json={'ts': 200}).status_code == 200
    back = v1.post(f'/api/v1/conversations/d:{PK}/read', json={'ts': 50}).get_json()
    assert back['conversation']['read_ts'] == 200 and back['conversation']['unread_count'] == 0
