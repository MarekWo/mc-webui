"""G8: GET and PATCH /api/v1/settings."""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.services.settings import DM_RETRY_DEFAULTS, DM_RETRY_MAX  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402
from tests.fakes import LOST, REFUSED  # noqa: E402
from tests.v1_cases_device import fill  # noqa: E402

URL = '/api/v1/settings'
MANUAL = {'contacts': {'manual_approval': False}}


@pytest.fixture
def api(make_app, db):
    return signed_in_client(make_app())


@pytest.fixture
def radio(device, db):
    return fill(db, device)


@pytest.fixture
def live(make_app, device, radio):
    return signed_in_client(make_app(manager=device.dm))


def get(api):
    r = api.get(URL)
    assert r.status_code == 200
    return r.get_json()['settings']


def patch(api, body, status=200, **kw):
    r = api.patch(URL, json=body, **kw)
    assert r.status_code == status, r.get_json()
    return r.get_json()['settings'] if status == 200 else r.get_json()['error']


def events(db, since):
    return [(e['type'], e['id']) for e in db.read_events(since).events]


def test_the_defaults(api):
    assert get(api) == {'dm_retry': DM_RETRY_DEFAULTS,
                        'contacts': {'manual_approval': False, 'auto_ignore_new_adverts': False},
                        'channel_resend': {'enabled': True, 'delay': 10}}


def test_channel_resend(api, db):
    """Revision 13 (T25): the automatic resend of an unheard channel message."""
    start = db.event_cursor()
    got = patch(api, {'channel_resend': {'delay': 30}})
    assert got['channel_resend'] == {'enabled': True, 'delay': 30}
    assert patch(api, {'channel_resend': {'enabled': False}})['channel_resend'] == {
        'enabled': False, 'delay': 30}
    assert events(db, start) == [('setting.changed', 'channel_resend')]
    for bad in ({'delay': 0}, {'delay': 121}, {'delay': True}, {'delay': 5.5},
                {'enabled': 1}, {'often': True}):
        r = api.patch(URL, json={'channel_resend': bad})
        assert r.status_code == 400, bad
    assert get(api)['channel_resend'] == {'enabled': False, 'delay': 30}


def test_patch_merges_and_2x_sees_it(api, db):
    start = db.event_cursor()
    assert patch(api, {'dm_retry': {'direct_interval': 45}})['dm_retry']['direct_interval'] == 45
    got = patch(api, {'dm_retry': {'grace_period': 0, 'flood_max_retries': 10}})
    want = {**DM_RETRY_DEFAULTS, 'direct_interval': 45, 'grace_period': 0, 'flood_max_retries': 10}
    assert got['dm_retry'] == want == api.get('/api/dm/auto_retry').get_json()
    assert events(db, start) == [('setting.changed', 'dm_retry')]
    # 2.x still replaces all of them
    api.post('/api/dm/auto_retry', json={'direct_interval': 31})
    assert get(api)['dm_retry'] == {**DM_RETRY_DEFAULTS, 'direct_interval': 31}
    assert events(db, start) == [('setting.changed', 'dm_retry')]


def test_one_event_per_group(live, db):
    start = db.event_cursor()
    patch(live, {'contacts': {'manual_approval': False, 'auto_ignore_new_adverts': True},
                 'dm_retry': {'direct_interval': 45}})
    assert [e for e in events(db, start) if e[0] == 'setting.changed'] == [
        ('setting.changed', 'contacts'), ('setting.changed', 'dm_retry')]
    start = db.event_cursor()
    r = live.post('/api/contacts/settings', json={'auto_ignore_new_adverts': False})
    assert r.status_code == 200 and events(db, start) == [('setting.changed', 'contacts')]
    db.set_setting_json('suppress_advert_notifications', True)
    assert events(db, start)[-1] == ('setting.changed', 'suppress_advert_notifications')


def test_the_web_ui_and_the_app_change_the_same(api, db):
    api.post('/api/contacts/settings', json={'auto_ignore_new_adverts': True})
    assert get(api)['contacts']['auto_ignore_new_adverts'] is True
    patch(api, {'contacts': {'auto_ignore_new_adverts': False}})
    assert db.get_setting_json('auto_ignore_new_adverts') is False


@pytest.mark.parametrize('body', [
    None, [], 'x', {}, {'dm_retry': {}}, {'dm_retry': None}, {'dm_retry': []}, {'contacts': 1},
    {'other': {}}, {'dm_retry': {'nope': 1}}, {'contacts': {'suppress_advert_notifications': True}},
    {'contacts': {'manual_approval': 1}}, {'contacts': {'manual_approval': None}},
    {'contacts': {'auto_ignore_new_adverts': 'true'}},
] + [{'dm_retry': {k: v}} for k in DM_RETRY_DEFAULTS
     for v in (True, -1, DM_RETRY_MAX[k] + 1, 1.0, '1', None, float('nan'), float('inf'), 10 ** 30)])
def test_bad_bodies_change_nothing(live, db, device, body):
    before, start = get(live), db.event_cursor()
    calls = len(device.commands.calls)
    assert patch(live, body, 400)['code'] == 'invalid_request'
    if isinstance(body, dict) and body not in ({}, {'dm_retry': {}}):
        good = {'contacts': {'manual_approval': False}, 'dm_retry': {'direct_interval': 45}}
        for group, fields in body.items():          # bad next to good
            if isinstance(fields, dict):
                body = {**good, group: {**good.get(group, {}), **fields}}
            else:
                body = {**good, group: fields}
        assert patch(live, body, 400)['code'] == 'invalid_request'
    assert get(live) == before and events(db, start) == []
    assert len(device.commands.calls) == calls


def test_the_limits_themselves_are_fine(api):
    for value in (0, DM_RETRY_MAX):
        fields = {k: value if value == 0 else DM_RETRY_MAX[k] for k in DM_RETRY_DEFAULTS}
        assert patch(api, {'dm_retry': fields})['dm_retry'] == fields


def test_what_is_stored_need_not_be_what_we_would_take(api, db):
    db.set_setting_json('dm_retry_settings', {
        'direct_interval': 9999, 'grace_period': 'x', 'flood_interval': -1, 'other': 1,
        'direct_max_retries': True})
    got = get(api)['dm_retry']
    assert got == {**DM_RETRY_DEFAULTS, 'direct_interval': 9999}
    for junk in ('[1]', 'null', 'not json', '"x"'):
        db.set_setting('dm_retry_settings', junk)
        assert get(api)['dm_retry'] == DM_RETRY_DEFAULTS
        assert patch(api, {'dm_retry': {'direct_interval': 5}})['dm_retry']['direct_interval'] == 5


# -- manual approval: the radio first -----------------------------------------------------

BOTH = {'contacts': {'manual_approval': False, 'auto_ignore_new_adverts': True},
        'dm_retry': {'direct_interval': 45}}


def untouched(api, db):
    return (get(api)['dm_retry'] == DM_RETRY_DEFAULTS
            and db.get_setting('manual_add_contacts') is None
            and db.get_setting('auto_ignore_new_adverts') is None)


def test_manual_approval_goes_to_the_radio_and_is_stored(live, db, device, radio):
    assert patch(live, BOTH)['contacts'] == {'manual_approval': False,
                                             'auto_ignore_new_adverts': True}
    assert radio.info['manual_add_contacts'] is False
    sent = device.commands.called('set_other_params_from_infos')[0].args[0]
    assert (sent['telemetry_mode_env'], sent['adv_loc_policy']) == (2, 1)     # the rest is kept
    assert live.get('/api/contacts/settings').get_json()['settings']['manual_add_contacts'] is False
    assert live.get('/api/v1/device').get_json()['device']['manual_add'] is False


@pytest.mark.parametrize('reply, status, code', [
    (REFUSED, 502, 'radio_rejected'), (LOST, 502, 'radio_rejected'),
    (KeyError('multi_acks'), 502, 'radio_rejected')])
def test_a_radio_that_did_not_take_it(live, db, device, radio, reply, status, code):
    device.commands.default('set_other_params_from_infos', reply)
    expected = (504, 'radio_timeout') if reply is LOST else (status, code)
    e = patch(live, BOTH, expected[0])
    assert e['code'] == expected[1] and untouched(live, db)


def test_a_lost_reply_is_no_failure_when_the_radio_has_it(live, db, device, radio):
    def took(call):
        radio.info['manual_add_contacts'] = call.args[0]['manual_add_contacts']
        return LOST
    device.commands.default('set_other_params_from_infos', took)
    assert patch(live, MANUAL)['contacts']['manual_approval'] is False
    assert db.get_setting_json('manual_add_contacts') is False


def test_an_ok_that_was_another_commands(live, db, device, radio):
    from tests.fakes import OK
    device.commands.default('set_other_params_from_infos', OK)       # nothing changes
    assert patch(live, MANUAL, 502)['code'] == 'radio_rejected' and untouched(live, db)


def test_a_radio_that_does_not_answer_at_all(live, db, device, radio):
    device.commands.default('send_appstart', LOST)
    assert patch(live, BOTH, 504)['code'] == 'radio_timeout' and untouched(live, db)
    assert device.commands.called('set_other_params_from_infos') == []


def test_taken_but_not_read_back(live, db, device, radio):
    device.commands.reply('send_appstart', Event(EventType.SELF_INFO, dict(radio.info)))
    device.commands.default('send_appstart', LOST)
    assert patch(live, MANUAL)['contacts']['manual_approval'] is False
    assert live.get('/api/v1/device').get_json()['device']['manual_add'] is False


def test_no_radio_stores_the_rest_only_without_manual_approval(api, db):
    assert patch(api, BOTH, 503)['code'] == 'not_connected' and untouched(api, db)
    patch(api, {'contacts': {'auto_ignore_new_adverts': True}})


def test_another_radio(live, db, device, radio):
    assert patch(live, BOTH, 409, headers={'X-MC-Radio': 'cd' * 32})['code'] == 'radio_changed'
    device.commands.default('send_appstart', Event(EventType.SELF_INFO, {
        **radio.info, 'public_key': 'cd' * 32}))
    assert patch(live, BOTH, 409)['code'] == 'radio_changed'
    assert untouched(live, db) and device.commands.called('set_other_params_from_infos') == []


def test_only_owners(make_app, db):
    app = make_app(auth='on')
    app.auth.reset_password('owner password 1')
    app.auth.set_viewer_can_send(True)
    client = app.test_client()
    client.environ_base['HTTP_X_MC_TOKEN'] = app.auth.pair_with_password(
        'owner password 1', 'phone', role='viewer')['token']
    assert client.get(URL).status_code == 403
    assert client.patch(URL, json={'dm_retry': {'direct_interval': 5}}).status_code == 403
    for method in ('post', 'put', 'delete'):
        path = '/api/v1/notification-profiles' + ('' if method == 'post' else '/p1')
        assert getattr(client, method)(path, json={}).status_code == 403
