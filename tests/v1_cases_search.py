"""Contract cases of search (G3), notification profiles (G7) and settings (G8)."""

from meshcore.events import Event, EventType

from app.domain.ids import channel_id
from tests.fakes import LOST, REFUSED
from tests.v1_cases_device import fill

V1 = '/api/v1'
PK = 'c1' * 32
RULES = [{'type': 'text', 'value': 'ping'}]


def _messages(ctx):
    db = ctx.db
    db.upsert_channel(1, '#test', 'aa' * 16)
    first = db.insert_channel_message(1, 'Kosu', 'hello world', 1000)
    db.insert_channel_message(1, 'Kosu', 'other', 1001)
    db.upsert_contact(PK, 'Kosu', type=1)
    db.insert_direct_message(PK, 'in', 'Hello you', 1002)
    ctx.vars.update(conv=f"c:{channel_id('aa' * 16, '#test')}", dconv=f'd:{PK}', cm=f'cm:{first}')


def _profile(ctx):
    ctx.db.upsert_channel(1, '#test', 'aa' * 16)
    ctx.db.set_setting_json('notification_profiles', [
        {'id': p, 'name': n, 'match': 'any', 'rules': RULES}
        for p, n in (('p1', 'Pings'), ('p2', 'Other'))])
    ctx.db.set_channel_notify(1, False, 'p1')


def _full(ctx):
    ctx.db.set_setting_json('notification_profiles', [
        {'id': f'p{i}', 'name': f'n{i}', 'match': 'any', 'rules': RULES} for i in range(50)])


def _radio(*replies):
    def setup(ctx):
        fill(ctx.db, ctx.device)
        for command, reply in replies:
            ctx.device.commands.default(command, reply)
    return setup


def _no_answer(ctx):
    """The command is lost, and so is every read after the first."""
    settings = fill(ctx.db, ctx.device)
    ctx.device.commands.reply('send_appstart', Event(EventType.SELF_INFO, dict(settings.info)))
    ctx.device.commands.default('send_appstart', LOST)
    ctx.device.commands.default('set_other_params_from_infos', LOST)


def cases(Case):
    search, at = f'{V1}/search', f'{V1}/conversations/{{conversation_id}}/messages'
    profiles, one = f'{V1}/notification-profiles', f'{V1}/notification-profiles/{{profile_id}}'
    settings = f'{V1}/settings'
    write = {'name': 'New', 'rules': [{'type': 'mention'}]}
    manual = {'contacts': {'manual_approval': False}}
    untouched = lambda ctx, b: ctx.db.get_setting('manual_add_contacts') is None  # noqa: E731
    return [
        Case('GET', search, 200, 'viewer', setup=_messages, url=f'{search}?q=HELL',
             check=lambda ctx, b: [r['snippet'] for r in b['results']] == [
                 {'text': 'Hello you', 'ranges': [[0, 5]]},
                 {'text': 'hello world', 'ranges': [[0, 5]]}] and b['next'] is None and b['truncated'] is False),
        Case('GET', search, 200, 'viewer', setup=_messages, name='page',
             url=f'{search}?q=hello&limit=1&conversation={{conv}}',
             check=lambda ctx, b: [r['message']['id'] for r in b['results']] == [ctx.vars['cm']]),
        Case('GET', search, 400, 'viewer', url=f'{search}?q=!!'),
        Case('GET', search, 404, 'viewer', url=f'{search}?q=a&conversation=c:nope'),
        Case('GET', at, 200, 'viewer', setup=_messages, name='at',
             url=f'{V1}/conversations/{{conv}}/messages?at=1001',
             check=lambda ctx, b: [m['text'] for m in b['messages']] == ['other']
             and b['has_older'] and not b['has_more']),
        Case('GET', at, 400, 'viewer', setup=_messages, name='at',
             url=f'{V1}/conversations/{{conv}}/messages?at=-1'),
        Case('POST', profiles, 201, 'owner', json=write,
             check=lambda ctx, b: b['profile']['rules'] == [{'type': 'mention'}]
             and b['profile']['match'] == 'any'),
        Case('POST', profiles, 400, 'owner', json={'name': 'x', 'rules': []}),
        Case('POST', profiles, 409, 'owner', setup=_profile, name='name',
             json={'name': 'PINGS', 'rules': RULES},
             check=lambda ctx, b: b['error']['code'] == 'profile_exists'),
        Case('POST', profiles, 409, 'owner', setup=_full, name='full', json=write,
             check=lambda ctx, b: b['error']['code'] == 'too_many_profiles'),
        Case('PUT', one, 200, 'owner', setup=_profile, url=f'{profiles}/p1',
             json={'name': 'pings', 'match': 'all', 'rules': RULES},
             check=lambda ctx, b: b['profile'] == {'id': 'p1', 'name': 'pings', 'match': 'all',
                                                   'rules': RULES}),
        Case('PUT', one, 400, 'owner', setup=_profile, url=f'{profiles}/p1', json={'name': 5}),
        Case('PUT', one, 404, 'owner', json=write),
        Case('PUT', one, 409, 'owner', setup=_profile, url=f'{profiles}/p1',
             json={'name': 'Other', 'rules': RULES}),
        Case('DELETE', one, 200, 'owner', setup=_profile, url=f'{profiles}/p1',
             check=lambda ctx, b: b == {'deleted': 'p1', 'channels': [
                 channel_id('aa' * 16, '#test')]}),
        Case('DELETE', one, 404, 'owner'),
        Case('GET', settings, 200, 'owner',
             check=lambda ctx, b: b['settings']['dm_retry']['direct_interval'] == 30
             and b['settings']['contacts'] == {'manual_approval': False,
                                               'auto_ignore_new_adverts': False}),
        Case('PATCH', settings, 200, 'owner', name='no radio needed',
             json={'dm_retry': {'direct_interval': 45},
                   'contacts': {'auto_ignore_new_adverts': True}},
             check=lambda ctx, b: b['settings']['dm_retry']['direct_interval'] == 45
             and b['settings']['dm_retry']['grace_period'] == 60
             and b['settings']['contacts']['auto_ignore_new_adverts']),
        Case('PATCH', settings, 200, 'owner', radio=True, setup=_radio(), json=manual,
             name='manual approval', check=lambda ctx, b: ctx.db.get_setting_json('manual_add_contacts') is False),
        Case('PATCH', settings, 400, 'owner', json={'dm_retry': {'direct_interval': True}}),
        Case('PATCH', settings, 502, 'owner', radio=True, json=manual, check=untouched,
             setup=_radio(('set_other_params_from_infos', REFUSED))),
        Case('PATCH', settings, 503, 'owner', json=manual, check=untouched),
        # revision 7
        Case('GET', f'{settings}/chat', 200, 'viewer',
             check=lambda ctx, b: b['chat'] == {'quote_max_bytes': 20, 'path_popup_timeout_sec': 8,
                                                'path_popup_no_autoclose': False}),
        Case('PATCH', f'{settings}/chat', 200, 'owner', json={'path_popup_no_autoclose': True},
             check=lambda ctx, b: b['chat']['path_popup_no_autoclose'] is True
             and b['chat']['quote_max_bytes'] == 20),
        Case('PATCH', f'{settings}/chat', 400, 'owner', json={'quote_max_bytes': 0}),
        Case('PATCH', settings, 504, 'owner', radio=True, json=manual, setup=_no_answer,
             check=untouched),
    ]
