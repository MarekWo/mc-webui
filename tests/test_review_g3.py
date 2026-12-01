"""Fixes from the review of search, profiles and settings of /api/v1 (G3, G7, G8)
and of the device parameter writes."""

import sqlite3
import threading
import time
import unicodedata
from types import SimpleNamespace

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from meshcore.events import Event, EventType  # noqa: E402

from app.domain.ids import channel_id  # noqa: E402
from app.radio.commands import RadioRejected, RadioTimeout  # noqa: E402
from app.services import device as device_rules  # noqa: E402
from app.services import search as rules  # noqa: E402
from app.storage.radio_db import search as storage  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402
from tests.fakes import LOST, OK, REFUSED, SELF_PUBKEY  # noqa: E402
from tests.v1_cases_device import fill  # noqa: E402

V1 = '/api/v1'
CID = channel_id('aa' * 16, '#test')
CHAT, REPEATER = 'c1' * 32, 'c3' * 32


@pytest.fixture
def radio(device, db):
    return fill(db, device)


@pytest.fixture
def api(make_app, device, radio):
    return signed_in_client(make_app(manager=device.dm))


@pytest.fixture
def downloading(device, monkeypatch):
    monkeypatch.setattr(device_rules, 'DOWNLOAD_WAIT', 0.1)
    device.dm.device.download.hold(True)
    yield
    device.dm.device.download.hold(False)


def operation(api, kind, **params):
    r = api.post(f'{V1}/operations', json={'kind': kind, 'params': params})
    assert r.status_code in (200, 202), r.get_json()
    return r.get_json()['operation']


# -- (1) what one write took is known to the next ----------------------------------------------

def test_two_parameter_writes_at_once_during_a_download(device, radio, downloading):
    """The second one comes after the lock of the first was given back."""
    admin = device.dm.device_admin
    real, other = admin._read_back, []

    def read_back(*a):
        if not other:
            other.append(threading.Thread(target=admin.configure, args=({'multi_acks': True},)))
            other[0].start()
            other[0].join(10)
        return real(*a)
    admin._read_back = read_back
    admin.configure({'telemetry': {'base': 'nobody'}, 'lat': 10})
    assert other and (radio.info['telemetry_mode_base'], radio.info['multi_acks']) == (0, 1)
    admin.configure({'lon': 5})
    assert (radio.info['adv_lat'], radio.info['adv_lon']) == (10.0, 5.0)


def test_2x_and_v1_writes_during_a_download(device, radio, downloading):
    dm = device.dm
    assert dm.set_param('lat', '10')['success'] and dm.set_param('lon', '5')['success']
    assert dm.set_param('multi_acks', 'on')['success']
    dm.device_admin.configure({'telemetry': {'base': 'nobody'}})
    assert dm.set_param('advert_loc_policy', '0')['success']
    assert {k: radio.info[k] for k in ('adv_lat', 'adv_lon', 'multi_acks', 'adv_loc_policy',
                                       'telemetry_mode_base', 'telemetry_mode_env')} == {
        'adv_lat': 10.0, 'adv_lon': 5.0, 'multi_acks': 1, 'adv_loc_policy': 0,
        'telemetry_mode_base': 0, 'telemetry_mode_env': 2}
    assert device.commands.called('send_appstart') == []


def test_an_answer_older_than_a_write_is_not_kept(device, radio):
    """Read, then written, and the answer of the read is handed over last."""
    dm = device.dm
    dm.device._store = lambda *a: None          # the answer is made on the radio loop

    def answer(call):
        old = Event(EventType.SELF_INFO, dict(radio.info))
        radio.info['multi_acks'] = 1
        dm.device.remember({'multi_acks': 1})
        return old
    device.commands.reply('send_appstart', answer)
    dm.device.refresh()
    assert dm._self_info['multi_acks'] == 1


# -- (2) no APP_START during a download ----------------------------------------------------------

@pytest.mark.parametrize('param, value, key, want', [
    ('telemetry_mode_base', '0', 'telemetry_mode_base', 0),
    ('telemetry_mode_loc', '1', 'telemetry_mode_loc', 1),
    ('telemetry_mode_env', '0', 'telemetry_mode_env', 0),
    ('advert_loc_policy', '0', 'adv_loc_policy', 0),
    ('manual_add_contacts', 'off', 'manual_add_contacts', False),
    ('multi_acks', 'on', 'multi_acks', 1),
    ('lat', '10', 'adv_lat', 10.0)])
@pytest.mark.parametrize('cached', [True, False])
def test_2x_setters_never_cut_a_download(device, radio, downloading, param, value, key, want,
                                         cached):
    before = dict(radio.info)
    if not cached:
        device.dm._self_info = None             # the stored row is enough
    assert device.dm.set_param(param, value)['success']
    assert device.commands.called('send_appstart') == []
    assert radio.info == {**before, key: want}


def test_2x_manual_approval_never_cuts_a_download(api, device, db, radio, downloading):
    r = api.post('/api/device/settings', json={'manual_add_contacts': False})
    assert r.status_code == 200 and db.get_setting_json('manual_add_contacts') is False
    assert device.commands.called('send_appstart') == []
    assert radio.info['manual_add_contacts'] is False and radio.info['telemetry_mode_env'] == 2
    device.commands.default('get_autoadd_config', Event(EventType.AUTOADD_CONFIG, {'config': 0}))
    op = operation(api, 'device.autoadd.set', manual=True)
    assert op['result']['manual'] is True and radio.info['manual_add_contacts'] is True
    assert device.commands.called('send_appstart') == []


def test_without_a_download_the_library_does_it(device, radio):
    assert device.dm.set_param('multi_acks', 'on')['success']
    assert device.commands.names()[:2] == ['set_multi_acks', 'send_appstart']
    assert device.commands.called('set_other_params_from_infos') == []


def test_a_block_nobody_knows_is_not_written(device, db, radio, downloading):
    device.dm._fw_ver_code = 14
    device.commands.default('run_cli_command', Event(EventType.CLI_REPLY, {'text': 'OK'}))
    assert device.dm.run_device_cli('set multi.acks 1')['success']
    assert not device.dm.set_param('telemetry_mode_base', '0')['success']
    assert not device.dm.set_param('lat', '1')['success']
    assert not device.dm.contacts.set_manual_add(False)['success']
    assert db.get_setting('manual_add_unknown') is None
    result = device.dm.device_admin.configure({'multi_acks': False})
    assert result['fields']['multi_acks'] == {'status': 'failed', 'error': 'radio_timeout'}
    assert device.commands.names() == ['run_cli_command']
    device.dm.device.download.hold(False)
    device.dm.device.refresh()
    device.dm.device.download.hold(True)
    assert device.dm.set_param('telemetry_mode_base', '0')['success']
    assert device.commands.called('set_other_params_from_infos')


@pytest.mark.parametrize('param', ['telemetry_mode_base', 'advert_loc_policy'])
def test_a_bad_value_writes_no_block(device, radio, downloading, param):
    assert not device.dm.set_param(param, 'x')['success']
    assert device.commands.calls == []


# -- (3) sends are not held up --------------------------------------------------------------------

@pytest.mark.parametrize('write', [
    lambda dm: dm.device_admin.configure({'name': 'New', 'lat': 1.0, 'multi_acks': True,
                                          'tx_power': 5, 'hash_size': 1}),
    lambda dm: dm.device_admin.set_manual_approval(False),
    lambda dm: dm.contacts.set_manual_add(False),
    lambda dm: dm.set_param('multi_acks', 'on'), lambda dm: dm.set_param('name', 'New'),
    lambda dm: dm.set_param('tx', '5'), lambda dm: dm.set_param('lat', '5'),
    lambda dm: dm.set_param('coords', '5,5')],
    ids=['configure', 'manual', '2x manual', '2x multi_acks', '2x name', '2x tx', '2x lat',
         '2x coords'])
def test_the_wait_is_before_the_lock_and_once(device, radio, downloading, monkeypatch, write):
    real, waits = device_rules.ContactDownload.over, []

    def over(self, wait=None):
        waits.append(device.dm._send_lock.locked())
        return real(self, wait)
    monkeypatch.setattr(device_rules.ContactDownload, 'over', over)
    write(device.dm)
    assert waits == [False]
    assert device.commands.called('send_appstart') == []


# -- (4) search: what it may cost -------------------------------------------------------------------

@pytest.fixture
def seeded(db):
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.upsert_contact(CHAT, 'Kosu', type=1)
    db.upsert_contact(REPEATER, 'Rep', type=2)
    return db


@pytest.fixture
def owner(make_app, seeded):
    return signed_in_client(make_app())


@pytest.fixture
def viewer(make_app, seeded):
    app = make_app(auth='on')
    app.auth.reset_password('owner password 1')
    client = app.test_client()
    client.environ_base['HTTP_X_MC_TOKEN'] = app.auth.pair_with_password(
        'owner password 1', 'phone', role='viewer')['token']
    return client


def ask(api, q, status=200, **query):
    r = api.get(f'{V1}/search', query_string={'q': q, **query})
    assert r.status_code == status, r.get_json()
    return r.get_json()


def texts(body):
    return [r['message']['text'] for r in body['results']]


def say(db, text, ts=1000, sender='Kosu'):
    return db.insert_channel_message(1, sender, text, ts)


def test_one_character_is_a_whole_word(owner, db):
    for text in ('a b', 'abc', 'bc a'):
        say(db, text)
    assert texts(ask(owner, 'a')) == ['bc a', 'a b']
    assert texts(ask(owner, 'b a')) == ['a b']
    assert texts(ask(owner, 'a a')) == ['bc a', 'a b']
    assert texts(ask(owner, 'ab')) == ['abc'] and texts(ask(owner, 'a bc')) == ['bc a']
    assert texts(ask(owner, 'b')) == ['a b']


def test_a_search_that_finds_nothing_in_time_is_given_up(owner, db, monkeypatch):
    say(db, 'word')
    db.insert_direct_message(CHAT, 'in', 'word', 1)
    assert ask(owner, 'word')['truncated'] is False
    monkeypatch.setattr(rules, 'STOP_SECONDS', -1)
    monkeypatch.setattr(storage, 'PROGRESS_STEPS', 1, raising=False)
    assert ask(owner, 'word') == {'results': [], 'next': None, 'truncated': True}


def test_a_stop_in_a_step_answers_a_short_page(owner, db, monkeypatch):
    made = [f'word {i}' for i in range(60)]
    for text in made:
        say(db, text)
    ticks = iter(range(10 ** 9))
    monkeypatch.setattr(storage, 'PROGRESS_STEPS', 20, raising=False)
    monkeypatch.setattr(rules, 'monotonic', lambda: next(ticks))
    monkeypatch.setattr(storage, 'time', SimpleNamespace(monotonic=lambda: next(ticks)))
    monkeypatch.setattr(rules, 'SEARCH_SECONDS', 10 ** 8)
    monkeypatch.setattr(rules, 'STOP_SECONDS', 100, raising=False)
    got, before, sizes = [], None, []
    while True:
        body = ask(owner, 'word', limit=50, **({'before': before} if before else {}))
        assert not body['truncated'] or body['next'] is None
        got += texts(body)
        sizes.append(len(body['results']))
        before = body['next']
        if before is None:
            break
        assert len(sizes) < 100
    assert got == made[::-1] and 0 < min(sizes) < max(sizes) < 50


def test_the_second_kind_of_messages_still_gets_its_time(owner, db, monkeypatch):
    say(db, 'word')
    for i in (1, 2):
        db.insert_direct_message(CHAT, 'in', 'word dm', i)
    real = db.search_page

    def slow(space, match, before, *a, **kw):
        return {'rows': [], 'reached': before} if space == 'cm' \
            else real(space, match, before, *a, **kw)
    monkeypatch.setattr(db, 'search_page', slow)
    body = ask(owner, 'word', limit=1)
    assert texts(body) == ['word dm'] and body['truncated'] and body['next']
    last = ask(owner, 'word', before=body['next'])      # still not all that was asked for
    assert texts(last) == ['word dm'] and last['truncated'] and last['next'] is None


def test_another_database_error_is_not_hidden(owner, db, monkeypatch):
    monkeypatch.setattr(storage, '_SQL', 'SELECT nope')
    with pytest.raises(sqlite3.OperationalError):
        db.search_page('cm', '"word"', 10, 5, ('a', 'b'), stop=time.monotonic() + 5)


@pytest.fixture
def slots(monkeypatch):
    monkeypatch.setattr(rules, 'SLOT_WAIT', 0.1)
    monkeypatch.setattr(rules, 'slots', rules.SearchSlots())
    return rules.slots


def test_few_searches_at_a_time(viewer, seeded, slots, monkeypatch):
    say(seeded, 'word')
    for _ in range(2):
        slots.take(False)
    r = viewer.get(f'{V1}/search?q=word')
    assert (r.status_code, r.get_json()['error']['code']) == (429, 'busy')
    assert int(r.headers['Retry-After']) >= 1
    slots.take(True)                            # owners have places left
    slots.give_back(False)
    assert texts(ask(viewer, 'word')) == ['word']
    slots.take(False)
    slots.take(True)
    with pytest.raises(rules.SearchBusy):
        slots.take(True)                        # four in all
    monkeypatch.setattr(rules, 'SLOT_WAIT', 5)
    threading.Timer(0.02, slots.give_back, (False,)).start()
    assert texts(ask(viewer, 'word', status=200)) == ['word']


def test_a_place_is_always_given_back(owner, seeded, slots, monkeypatch):
    say(seeded, 'word')
    for _ in range(6):
        ask(owner, '!!', status=400)
        ask(owner, 'word', status=404, conversation='c:nope')
        ask(owner, 'word')
    with monkeypatch.context() as m:
        m.setattr(seeded, 'search_page', lambda *a, **k: 1 / 0)
        for _ in range(6):
            ask(owner, 'word', status=500)
    assert (slots._all, slots._others) == (0, 0)


# -- (5) next tells nothing ----------------------------------------------------------------------------

@pytest.fixture
def slow(monkeypatch):
    monkeypatch.setattr(storage, 'MIN_LOOKED_AT', 5)
    monkeypatch.setattr(rules, 'SEARCH_SECONDS', -1)


def test_next_of_a_viewer_says_nothing_of_hidden_rows(viewer, seeded, slow):
    old = say(seeded, 'word old')
    hidden = [seeded.insert_direct_message(REPEATER, 'out', f'word {i}', 1) for i in range(30)]
    spam = [say(seeded, 'word', sender='Spam') for _ in range(30)]
    seeded.set_name_blocked('Spam', True)
    got, before, tokens = [], None, []
    while True:
        body = ask(viewer, 'word', limit=5, **({'before': before} if before else {}))
        got += body['results']
        before = body['next']
        if before is None:
            break
        tokens.append(before)
        assert len(tokens) < 50
    assert [r['message']['id'] for r in got] == [f'cm:{old}']
    assert len(tokens) > 2 and len({len(t) for t in tokens}) == 1 and len(tokens[0]) <= 64
    for token in tokens:
        plain = token.split('.')
        assert not {str(i) for i in hidden + spam} & set(plain)
    again = ask(viewer, 'word', limit=5)['next']
    assert again and again != tokens[0]


def test_next_is_good_for_its_own_search_only(viewer, seeded, slow):
    for i in range(30):
        say(seeded, f'word other {i}')
    token = ask(viewer, 'word', limit=2)['next']
    ask(viewer, 'word', limit=3, before=token)
    ask(viewer, ' WORD ', before=token)         # the same search
    ask(viewer, 'other', status=400, before=token)
    ask(viewer, 'word other', status=400, before=token)
    ask(viewer, 'word', status=400, before=token, conversation=f'c:{CID}')
    for bad in (token[:-1], token + 'A', 'A' * 59, 'cm:1', '1.1', f'{2 ** 63 - 1}.{2 ** 63 - 1}',
                'ż', '=', 'A' * 1000, token[:-2] + '!!', f'{token[:20]}AAAA{token[24:]}'):
        ask(viewer, 'word', status=400, before=bad)
    key = viewer.application.instance_keys.search_key

    def service(chat_only):
        return rules.SearchService(lambda: seeded, chat_only, rules.PageTokens(key))
    assert service(True).page('word', before=token)['results']
    with pytest.raises(ValueError):
        service(False).page('word', before=token)


# -- (9) letters the index does not know ---------------------------------------------------------------

def test_the_index_itself_says_what_the_words_are():
    assert storage.tokens('The-FOX! Zażółć x\x00y 1.5 字字') == [
        'the', 'fox', 'zazołc', 'x', 'y', '1', '5', '字字']


def test_a_letter_the_index_does_not_know_separates(owner, db):
    c = chr(0x19b0)             # a letter since Unicode 8, not one to SQLite's tables
    assert unicodedata.category(c) == 'Lo' and storage.tokens(c) == []
    say(db, f'alpha{c}beta gamma')
    for q in (f'alpha{c}beta', f'alpha {c} gamma', f'{c}gamma', f'gamma {c}', f'alpha{c}'):
        assert len(texts(ask(owner, q))) == 1, q
    ask(owner, c, status=400)
    ask(owner, f'{c} {c}!', status=400)


def test_a_word_of_the_index_is_one_word_again():
    """What tokens() gives is put into an FTS5 expression: the same words."""
    chars = [chr(i) for i in range(1, 0x3000) if not 0xD800 <= i < 0xE000]
    words = storage.tokens(' '.join(f'x{c}z' for c in chars))
    assert storage.tokens(' '.join(words)) == words


# -- (7) a deleted profile does not come back -------------------------------------------------------------

@pytest.fixture
def profiles(make_app, db):
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.set_setting_json('notification_profiles', [
        {'id': p, 'name': p, 'match': 'any', 'rules': [{'type': 'mention'}]}
        for p in ('p1', 'p2')])
    db.set_channel_notify(1, False, 'p1')
    return signed_in_client(make_app())


def drop(db, profile_id):
    """As a delete does, between what a request reads and what it writes."""
    db.edit_notification_profiles(lambda all_: [p for p in all_ if p['id'] != profile_id])


def stale(db, monkeypatch, then):
    """``then()`` right after the channel was read on the request's thread."""
    real, done = db.channel_summaries, []

    def summaries(*a):
        rows = real(*a)
        if not done:
            done.append(1)
            then()
        return rows
    monkeypatch.setattr(db, 'channel_summaries', summaries)


def test_unmuting_does_not_bring_a_deleted_profile_back(profiles, db, monkeypatch):
    stale(db, monkeypatch, lambda: drop(db, 'p1'))
    r = profiles.patch(f'{V1}/channels/{CID}', json={'muted': False})
    assert r.status_code == 200 and db.get_channel_notify_profiles() == {}


def test_a_profile_deleted_meanwhile_is_refused(profiles, db, monkeypatch):
    profiles.get(f'{V1}/conversations')         # the profiles are cached
    stale(db, monkeypatch, lambda: drop(db, 'p2'))
    db.create_region('wro', 'ab' * 16)
    r = profiles.patch(f'{V1}/channels/{CID}', json={'notify_profile': 'p2', 'favorite': True,
                                                     'region': 'wro'})
    assert (r.status_code, r.get_json()['error']['code']) == (400, 'invalid_request')
    assert db.get_channel_notify_profiles() == {1: 'p1'}
    assert db.get_favorite_channels() == [] and db.get_channel_scope(1) is None


def test_a_mute_at_the_same_time_is_not_undone(profiles, db, monkeypatch):
    stale(db, monkeypatch, lambda: db.set_channel_notify(1, True, None))
    r = profiles.patch(f'{V1}/channels/{CID}', json={'favorite': True})
    assert r.status_code == 200 and db.get_muted_channels() == [1]


def test_2x_does_not_bring_it_back_either(profiles, db, monkeypatch):
    from app import notify_profiles
    real = notify_profiles.get_profile
    monkeypatch.setattr(notify_profiles, 'get_profile',
                        lambda i: (real(i), drop(db, 'p2'))[0])
    r = profiles.put('/api/channels/1/notifications', json={'mode': 'profile',
                                                            'profile_id': 'p2'})
    assert r.get_json()['success'] is False
    assert db.get_channel_notify_profiles() == {1: 'p1'}


# -- (8) manual approval the radio may have or not -----------------------------------------------------------

def stored(db):
    return db.get_setting_json('manual_add_contacts')


def events(db, since):
    return [(e['type'], e['id']) for e in db.read_events(since).events
            if e['type'] == 'setting.changed']


def lose(device, radio, took):
    """The answer of the write is lost, and every read after it."""
    def write(call):
        if took:
            radio.info['manual_add_contacts'] = call.args[0]['manual_add_contacts']
        device.commands.default('send_appstart', LOST)
        return LOST
    device.commands.default('set_other_params_from_infos', write)


@pytest.mark.parametrize('took', [True, False])
@pytest.mark.parametrize('how', ['refresh', 'connect'])
def test_what_is_stored_follows_the_radio_when_nobody_knows(api, device, db, radio, took, how):
    db.set_setting_json('manual_add_contacts', True)
    start = db.event_cursor()
    lose(device, radio, took)
    r = api.patch(f'{V1}/settings', json={'contacts': {'manual_approval': False}})
    assert (r.status_code, r.get_json()['error']['code']) == (504, 'radio_timeout')
    assert stored(db) is True and events(db, start) == []
    if how == 'refresh':
        device.commands.default('send_appstart',
                                lambda c: Event(EventType.SELF_INFO, dict(radio.info)))
        device.dm.device.refresh()
    else:
        device.dm._self_info = dict(radio.info)
        db.submit(device.dm._store_device_identity).result()
    assert stored(db) is not took
    assert events(db, start) == ([('setting.changed', 'contacts')] if took else [])
    # Settled: from here on the stored value is its own again
    db.set_setting_json('manual_add_contacts', took)
    device.dm.device.adopt(dict(radio.info))
    assert stored(db) is took


def test_the_next_write_settles_it_too(api, device, db, radio):
    lose(device, radio, True)
    assert api.patch(f'{V1}/settings', json={
        'contacts': {'manual_approval': False}}).status_code == 504
    device.commands.default('set_other_params_from_infos', radio._set_other_params_from_infos)
    device.commands.default('send_appstart', lambda c: Event(EventType.SELF_INFO, dict(radio.info)))
    assert api.patch(f'{V1}/settings', json={
        'contacts': {'manual_approval': True}}).status_code == 200
    db.set_setting_json('manual_add_contacts', False)
    device.dm.device.adopt(dict(radio.info))
    assert stored(db) is False


def test_another_radios_answer_settles_nothing(api, device, db, radio):
    lose(device, radio, True)
    api.patch(f'{V1}/settings', json={'contacts': {'manual_approval': False}})
    device.dm.device.adopt({**radio.info, 'public_key': 'cd' * 32, 'manual_add_contacts': True})
    assert stored(db) is None
    device.dm.device.adopt(dict(radio.info, public_key=SELF_PUBKEY, manual_add_contacts=True))
    assert stored(db) is True


@pytest.mark.parametrize('reply, error', [(REFUSED, RadioRejected), (LOST, RadioTimeout)])
def test_a_refused_2x_write_is_not_stored(api, device, db, radio, reply, error):
    device.commands.default('set_manual_add_contacts', reply)
    r = api.post('/api/device/settings', json={'manual_add_contacts': False})
    assert r.status_code == 500 and set(r.get_json()) == {'success', 'error'}
    assert r.get_json()['success'] is False and stored(db) is None
    r = api.post('/api/contacts/settings', json={'manual_add_contacts': False})
    assert r.status_code == 500 and stored(db) is None
    device.commands.default('get_autoadd_config', Event(EventType.AUTOADD_CONFIG, {'config': 0}))
    assert operation(api, 'device.autoadd.set', manual=False)['state'] == 'failed'
    with pytest.raises(error):
        device.dm.contacts.set_auto_add_policy(manual=False)
    assert stored(db) is None


def test_a_lost_2x_answer_follows_the_radio(api, device, db, radio):
    db.set_setting_json('manual_add_contacts', True)

    def took(call):
        radio.info['manual_add_contacts'] = call.args[0]
        return LOST
    device.commands.default('set_manual_add_contacts', took)
    assert device.dm.contacts.set_manual_add(False)['success'] is False
    device.dm.device.refresh()
    assert stored(db) is False
    device.commands.default('set_manual_add_contacts', OK)
    assert device.dm.contacts.set_manual_add(True)['success'] and stored(db) is True
