"""R16 security review H1: viewers (and demo visitors) DM chat contacts only.

A plain text from an admin client is a CLI command on a repeater (MeshCore
simple_repeater, legacy CLI), and this radio is an admin after a login, so a
viewer DM to a repeater could reboot it. The reply would be a DM viewers read.
"""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from tests.fakes import contact  # noqa: E402

PASSWORD = 'owner password 1'
CHAT = 'c1' * 32
REPEATER = 'c3' * 32


@pytest.fixture
def app(make_app, device, db):
    app = make_app(manager=device.dm, auth='on')
    app.auth.reset_password(PASSWORD)
    app.auth.set_viewer_can_send(True)
    db.upsert_contact(CHAT, 'Kosu', type=1)
    db.upsert_contact(REPEATER, 'Rep', type=2)
    device.mc.add(contact(CHAT, 'Kosu', type=1))
    device.mc.add(contact(REPEATER, 'Rep', type=2))
    yield app
    for task in list(device.dm.direct._retry_tasks.values()):
        task.cancel()


def client(app, role):
    c = app.test_client()
    c.environ_base['HTTP_X_MC_TOKEN'] = app.auth.pair_with_password(
        PASSWORD, role, role=role)['token']
    return c


def test_v1_viewer_may_not_dm_a_repeater(app, device):
    viewer = client(app, 'viewer')
    resp = viewer.post(f'/api/v1/conversations/d:{REPEATER}/messages', json={'text': 'reboot'})
    assert resp.status_code == 403
    assert resp.get_json()['error']['code'] == 'forbidden'
    assert 'owner-only' in resp.get_json()['error']['message']
    assert device.commands.called('send_msg') == []
    ok = viewer.post(f'/api/v1/conversations/d:{CHAT}/messages', json={'text': 'hi'})
    assert ok.status_code == 201
    owner = client(app, 'owner')
    assert owner.post(f'/api/v1/conversations/d:{REPEATER}/messages',
                      json={'text': 'ver'}).status_code == 201


@pytest.mark.parametrize('recipient', ['Rep', REPEATER, REPEATER[:12]])
def test_2x_viewer_may_not_dm_a_repeater(app, device, recipient):
    viewer = client(app, 'viewer')
    resp = viewer.post('/api/dm/messages', json={'recipient': recipient, 'text': 'reboot'})
    assert resp.status_code == 403 and resp.get_json()['error'] == 'forbidden'
    assert device.commands.called('send_msg') == []
    assert viewer.post('/api/dm/messages',
                       json={'recipient': 'Kosu', 'text': 'hi'}).status_code == 200


def test_viewer_read_model_hides_admin_dms(app, db):
    db.insert_direct_message(REPEATER, 'in', 'uptime 3d', 100)
    db.insert_direct_message(CHAT, 'in', 'hello', 101)
    cli = db.insert_direct_message(CHAT, 'in', 'cli reply', 102, txt_type=1)
    viewer, owner = client(app, 'viewer'), client(app, 'owner')
    seen = {c['id'] for c in viewer.get('/api/v1/conversations').get_json()['conversations']
            if c['kind'] == 'direct'}
    assert seen == {f'd:{CHAT}'}
    assert viewer.get(f'/api/v1/conversations/d:{REPEATER}').status_code == 404
    texts = [m['text'] for m in viewer.get(f'/api/v1/conversations/d:{CHAT}/messages')
             .get_json()['messages']]
    assert texts == ['hello']
    assert viewer.get(f'/api/v1/messages/dm:{cli}').status_code == 404
    assert viewer.get(f'/api/v1/messages?ids=dm:{cli}').get_json()['messages'] == []
    owner_seen = {c['id'] for c in owner.get('/api/v1/conversations').get_json()['conversations']
                  if c['kind'] == 'direct'}
    assert owner_seen == {f'd:{CHAT}', f'd:{REPEATER}'}
    assert owner.get(f'/api/v1/messages/dm:{cli}').status_code == 200
