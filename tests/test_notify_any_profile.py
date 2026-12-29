"""B16: a channel that goes by any of the notification profiles ('*').

The rule must agree with mc-app (lib/features/notifications/notify_rules.dart);
MESSAGES and the counts below are those of its test/direct/library_search_test.dart.
"""

import time

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.api.v1.server import API_REVISION  # noqa: E402
from app.domain.ids import channel_id  # noqa: E402
from app.domain.notify_rules import (ANY_PROFILE, Decision, NotifyContext,  # noqa: E402
                                     channel_attention)
from app.services.notifications import NotificationDispatcher  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402

V1 = '/api/v1'
URL = f'{V1}/notification-profiles'
CID = channel_id('aa' * 16, '#test')
CHANNEL = f'{V1}/channels/{CID}'
OWN = 'Marek'
MENTIONS = {'name': 'Mentions', 'match': 'any', 'rules': [{'type': 'mention'}]}
BOTH = {'name': 'Both', 'match': 'all', 'rules': [{'type': 'sender', 'value': 'ola'},
                                                  {'type': 'text', 'value': 'storm'}]}
MESSAGES = [('Ola', 'no profile yet'), ('Ola', 'storm'), ('Ola', 'hello Marek'),
            ('Ewa', 'storm'), ('Ola', 'the storm')]


# -- the rule ---------------------------------------------------------------------

def decide(profiles, sender, text, muted=()):
    ctx = NotifyContext(profiles=profiles, channel_profiles={1: ANY_PROFILE},
                        muted=frozenset(muted))
    return channel_attention(ctx, 1, sender, text, OWN)


def test_one_that_passes_is_enough():
    both = {'m': MENTIONS, 'b': BOTH}
    assert [decide(both, *m).attention for m in MESSAGES] == [
        'quiet', 'profile', 'profile', 'quiet', 'profile']
    assert [decide({'m': MENTIONS}, *m).counts for m in MESSAGES] == [
        False, False, True, False, False]


def test_it_names_the_first_that_passed():
    assert decide({'m': MENTIONS, 'b': BOTH}, 'Ola', 'storm') == Decision('profile', 'b')
    assert decide({'m': MENTIONS, 'b': BOTH}, 'Ola', 'Marek: storm') == Decision('profile', 'm')


def test_without_any_profile_every_message_alerts():
    assert decide({}, 'Ola', 'x') == Decision('all')


def test_a_profile_without_rules_passes_nothing():
    assert decide({'e': {'match': 'all', 'rules': []}}, 'Ola', 'x').attention == 'quiet'


def test_a_mute_wins():
    assert decide({'m': MENTIONS}, 'Ola', 'Marek', muted=[1]).attention == 'muted'
    assert decide({}, 'Ola', 'x', muted=[1]).attention == 'muted'


# -- through the API --------------------------------------------------------------

@pytest.fixture
def app(make_app, db, monkeypatch):
    from app.config import runtime_config
    monkeypatch.setattr(runtime_config, 'get_device_name', lambda: OWN)
    db.upsert_channel(1, '#test', 'aa' * 16)
    app = make_app()
    monkeypatch.setattr(app.notifications, '_own_name', lambda: OWN)
    return app


@pytest.fixture
def api(app):
    return signed_in_client(app)


def choose(api, **body):
    r = api.patch(CHANNEL, json=body)
    assert r.status_code == 200, r.get_json()
    return r.get_json()['conversation']


def make(api, profile):
    r = api.post(URL, json=profile)
    assert r.status_code == 201, r.get_json()
    return r.get_json()['profile']['id']


def fill(db):
    now = int(time.time()) - 100
    for i, (sender, text) in enumerate(MESSAGES):
        db.insert_channel_message(1, sender, text, now + i)


def conversation(api):
    return api.get(f'{V1}/conversations/c:{CID}').get_json()['conversation']


def counts(api):
    """(attention of /api/v1, unread of the 2.x poll); they must agree."""
    old = api.get('/api/messages/updates').get_json()
    return (conversation(api)['attention_count'],
            next(c['unread_count'] for c in old['channels'] if c['index'] == 1))


def test_the_server_announces_it(api):
    body = api.get(f'{V1}/server').get_json()
    assert API_REVISION >= 15 and 'notify_any_profile' in body['features']


def test_the_unread_counts_follow_the_profiles(api, db):
    fill(db)
    assert choose(api, notify_profile='*')['notify_profile'] == '*'
    assert counts(api) == (5, 5)                    # none there: every message
    mentions = make(api, MENTIONS)
    assert counts(api) == (1, 1)
    both = make(api, BOTH)                          # made later, counts as well
    assert counts(api) == (3, 3)
    assert api.delete(f'{URL}/{both}').get_json() == {'deleted': both, 'channels': []}
    assert counts(api) == (1, 1)
    assert api.delete(f'/api/notification-profiles/{mentions}').get_json() == {
        'success': True, 'cleared_channels': []}
    assert counts(api) == (5, 5)
    assert conversation(api)['notify_profile'] == '*'
    assert db.get_channel_notify_profiles() == {1: '*'}


def test_deleting_one_resets_only_the_channels_of_that_one(api, db):
    db.upsert_channel(2, '#other', 'bb' * 16)
    pid = make(api, MENTIONS)
    choose(api, notify_profile='*')
    db.set_channel_notify(2, False, pid)
    assert api.delete(f'{URL}/{pid}').get_json()['channels'] == [channel_id('bb' * 16, '#other')]
    assert db.get_channel_notify_profiles() == {1: '*'}


def test_no_profile_can_be_reached_by_that_name(api):
    make(api, MENTIONS)
    choose(api, notify_profile='*')
    assert api.delete(f'{URL}/*').status_code == 404
    assert api.put(f'{URL}/*', json=BOTH).status_code == 404
    assert conversation(api)['notify_profile'] == '*'


def test_with_mute_and_favourite(api, db):
    fill(db)
    make(api, MENTIONS)
    choose(api, muted=True)
    c = choose(api, notify_profile='*')             # choosing it unmutes, as with a profile
    assert (c['muted'], c['notify_profile'], c['attention_count']) == (False, '*', 1)
    c = choose(api, muted=False, favorite=True)     # and it stays
    assert (c['favorite'], c['notify_profile']) == (True, '*')
    c = choose(api, muted=True)
    assert (c['muted'], c['notify_profile'], c['attention_count']) == (True, None, 0)
    assert choose(api, muted=False)['notify_profile'] is None
    choose(api, notify_profile='*')
    assert choose(api, notify_profile='')['notify_profile'] is None


@pytest.mark.parametrize('value', ['**', ' *', '* ', 'any', 5, ['*']])
def test_nothing_else_stands_for_it(api, value):
    assert api.patch(CHANNEL, json={'notify_profile': value}).status_code == 400


def test_2x_routes(api, db):
    url = '/api/channels/1/notifications'
    r = api.put(url, json={'mode': 'profile', 'profile_id': '*'})
    assert (r.status_code, r.get_json()) == (
        200, {'success': True, 'mode': 'profile', 'profile_id': '*'})
    assert db.get_channel_notify_profiles() == {1: '*'}
    for old in ('/api/read_status', '/api/messages/updates'):
        assert api.get(old).get_json()['channel_notify_profiles'] == {'1': '*'}
    assert api.put(url, json={'mode': 'all'}).status_code == 200
    assert db.get_channel_notify_profiles() == {}


# -- alerts, live and missed ------------------------------------------------------

def test_live_alerts_follow_each_change(app, api, db):
    def attention(text, id_, sender='Ola'):
        return app.notifications.annotate({'type': 'channel', 'id': id_, 'channel_idx': 1,
                                           'sender': sender, 'content': text})
    choose(api, notify_profile='*')
    assert attention('storm', 1) == {'attention': 'all', 'profile': None}
    mentions = make(api, MENTIONS)
    assert attention('storm', 1) == {'attention': 'quiet', 'profile': None}
    both = make(api, BOTH)
    assert attention('storm', 1) == {'attention': 'profile', 'profile': both}
    assert attention('hello marek', 2, 'Ewa') == {'attention': 'profile', 'profile': mentions}
    api.delete(f'{URL}/{both}')
    assert attention('storm', 1) == {'attention': 'quiet', 'profile': None}


def test_the_missed_alerts(api, db):
    make(api, MENTIONS)
    both = make(api, BOTH)
    choose(api, notify_profile='*')
    start = db.event_cursor()
    fill(db)

    def missed():
        return api.get(f'{V1}/notifications?since={start}').get_json()['notifications']
    assert [n['preview'] for n in missed()] == ['storm', 'hello Marek', 'the storm']
    assert {n['reason'] for n in missed()} == {'profile'}
    assert missed()[0]['profile'] == {'id': both, 'name': 'Both'}
    choose(api, muted=True)
    assert missed() == []


def test_a_damaged_profile_is_left_out(db):
    db.set_channel_notify(1, False, '*')
    db.set_setting_json('notification_profiles', [{'id': 'bad', 'name': 'x', 'rules': 'y'},
                                                  dict(MENTIONS, id='m')])
    d = NotificationDispatcher(lambda: db, lambda: OWN)
    ctx, _own = d.context_and_name()
    assert list(ctx.profiles) == ['m']
    assert channel_attention(ctx, 1, 'Ola', 'Marek', OWN) == Decision('profile', 'm')
