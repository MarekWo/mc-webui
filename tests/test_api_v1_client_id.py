"""J1: repeating a send with the same client_id never transmits twice."""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.services import sends  # noqa: E402
from tests.fakes import LOST, REFUSED, SELF_PUBKEY, contact  # noqa: E402

PK = 'c1' * 32


@pytest.fixture
def ctx(make_app, device, db):
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.upsert_contact(PK, 'Kosu', type=1)
    db.set_device_info(SELF_PUBKEY, 'Me')
    device.mc.add(contact(PK, 'Kosu'))
    app = make_app(manager=device.dm, auth='off')
    client = app.test_client()
    conv = client.get('/api/v1/conversations').get_json()['conversations'][0]['id']

    def post(client_id='x1', text='hi', conversation=conv):
        r = client.post(f'/api/v1/conversations/{conversation}/messages',
                        json={'text': text, 'client_id': client_id})
        return r.status_code, r.get_json()
    post.conv = conv
    return post


def sent(device):
    return len(device.commands.called('send_chan_msg'))


def test_a_repeat_returns_the_first_message(ctx, device):
    status, first = ctx()
    assert status == 201
    status, again = ctx(text='  hi ')                    # the trimmed text counts
    assert (status, again) == (200, first) and sent(device) == 1
    assert ctx('x2')[0] == 201 and sent(device) == 2


def test_dm_repeat(ctx, device):
    status, first = ctx(conversation=f'd:{PK}')
    assert status == 201
    n = len(device.commands.called('send_msg'))
    status, again = ctx(conversation=f'd:{PK}')
    assert status == 200 and again['message']['id'] == first['message']['id']
    device.settle()
    assert len(device.commands.called('send_msg')) >= n     # only the retries of the first


def test_without_a_client_id_every_post_is_a_send(ctx, device):
    for empty in (None, ''):
        assert ctx(empty)[0] == 201
    assert sent(device) == 2


def test_lost_reply_is_not_sent_again(ctx, device):
    device.commands.reply('send_chan_msg', LOST)
    assert ctx()[0] == 504
    status, body = ctx()
    assert status == 504 and body['error']['code'] == 'radio_timeout' and sent(device) == 1
    assert ctx('x2')[0] == 201                      # the user said "again": a new id


def test_a_refusal_uses_the_id_up_a_missing_radio_frees_it(ctx, device):
    device.commands.reply('send_chan_msg', REFUSED)
    assert ctx()[0] == 502
    assert ctx()[0] == 502 and sent(device) == 1        # the reply may be another command's
    device.dm._connected = False
    assert ctx('x2')[0] == 503
    device.dm._connected = True
    assert ctx('x2')[0] == 201


def test_a_scope_that_could_not_be_set_frees_the_id(ctx, device, monkeypatch):
    with monkeypatch.context() as m:
        m.setattr(device.dm, 'set_flood_scope_key',
                  lambda key: {'success': False, 'error': 'x', 'timed_out': True})
        m.setattr(device.dm, 'force_reconnect', lambda: False)
        assert ctx()[0] == 504
    assert ctx()[0] == 201 and sent(device) == 1


def test_another_text_or_conversation_is_a_conflict(ctx):
    assert ctx()[0] == 201
    for status, body in (ctx(text='other'), ctx(conversation=f'd:{PK}')):
        assert status == 409 and body['error']['code'] == 'client_id_reused'


def test_in_progress_and_interrupted(ctx, db, device):
    import hashlib
    digest = hashlib.sha256(b'hi').hexdigest()
    me, now = 'auth_off@127.0.0.1', int(sends.time.time())
    db.begin_send(me, 'x1', ctx.conv, digest, sends.BOOT_ID, now)
    status, body = ctx()
    assert status == 409 and body['error']['code'] == 'send_in_progress'
    db.begin_send(me, 'x2', ctx.conv, digest, 'an earlier boot', now)
    assert ctx('x2')[0] == 504 and sent(device) == 0


def test_a_crash_after_the_radio_took_it_counts_as_unknown(ctx, device, db, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError('disk full')
    with monkeypatch.context() as m:
        m.setattr(db, 'insert_channel_message', broken)
        assert ctx()[0] == 500
    assert ctx()[0] == 504 and sent(device) == 1


def test_ids_are_per_caller(db):
    begin = db.begin_send
    assert begin('device:1', 'a', 'c:x', 'h', 'b', 1000) == (True, None)
    assert begin('device:2', 'a', 'c:x', 'h', 'b', 1000) == (True, None)
    mine, row = begin('device:1', 'a', 'c:x', 'h', 'b', 1001)
    assert not mine and row['state'] == 'sending'
    db.finish_send('device:1', 'a', 'sent', 'cm:1')
    assert begin('device:1', 'a', 'c:x', 'h', 'b', 1002)[1]['message'] == 'cm:1'


@pytest.mark.parametrize('bad', [5, 'a b', 'ą', 'x' * 65, 'a\n', ['x'], True])
def test_bad_client_ids(ctx, device, bad):
    assert ctx(bad)[0] == 400 and sent(device) == 0


