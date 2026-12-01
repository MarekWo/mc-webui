"""G3: GET /api/v1/search and messages?at=."""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.domain.ids import channel_id  # noqa: E402
from app.services import search as rules  # noqa: E402
from app.storage.radio_db import search as storage  # noqa: E402
from tests.conftest import signed_in_client  # noqa: E402

V1 = '/api/v1'
CID = channel_id('aa' * 16, '#test')
CONV = f'c:{CID}'
CHAT, BLOCKED, REPEATER = 'c1' * 32, 'c2' * 32, 'c3' * 32
ROOM, HIDDEN = 'c4' * 32, 'c5' * 32


@pytest.fixture
def seeded(db):
    db.upsert_channel(1, '#test', 'aa' * 16)
    db.upsert_channel(2, '#other', 'bb' * 16)
    db.upsert_contact(CHAT, 'Kosu', type=1)
    return db


@pytest.fixture
def api(make_app, seeded):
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


def ids(body):
    return [r['message']['id'] for r in body['results']]


def texts(body):
    return [r['message']['text'] for r in body['results']]


def say(db, text, ts=1000, idx=1, sender='Kosu', **kw):
    return f"cm:{db.insert_channel_message(idx, sender, text, ts, **kw)}"


def test_words_are_anded_and_the_last_is_a_prefix(api, db):
    both = say(db, 'the Quick brown fox')
    say(db, 'the quicksand')
    assert ids(ask(api, 'quick')) != [] and len(ids(ask(api, 'quick'))) == 2
    assert ids(ask(api, 'fox quick')) == [both]
    assert ids(ask(api, 'quick fo')) == [both]
    assert ids(ask(api, 'fo quick')) == []
    assert ids(ask(api, 'quick quick quick')) != []
    assert ids(ask(api, 'the-FOX!')) == [both]


def test_accents_and_case_fold(api, db):
    m = say(db, 'Zażółć GĘŚLĄ jaźń')
    for q in ('gesla', 'GĘŚLĄ', 'gęsla', 'jazn'):
        assert ids(ask(api, q)) == [m], q


@pytest.mark.parametrize('q', [
    '"', '""', "'", '*', 'AND', 'NOT fox', 'fox OR', 'NEAR(a b)', 'content:fox', '-fox', '^fox',
    'a"b', '(', 'fox)', '{fox}', 'x\x00y', '\x00', 'fox*', '"fox" *', '+', 'a AND', ';--', '%',
    '😀'.encode('utf-16', 'surrogatepass').decode('utf-16'), '_', '__', '!!!', '²',
    '́', '', '\U0001e900', 'a ' * 100, '1.5', 'é', 'İ', '字 字'])
def test_nothing_in_the_query_is_syntax(api, db, q):
    say(db, 'fox and NOT or near a b c content')
    r = api.get(f'{V1}/search', query_string={'q': q})
    assert r.status_code in (200, 400), q
    assert r.status_code == 200 or r.get_json()['error']['code'] == 'invalid_request'


@pytest.mark.parametrize('q', ['', '   ', '!!!', '_', '"', '\x00', '\U0001f600', '́', 'x' * 201])
def test_a_query_without_a_word_is_refused(api, q):
    ask(api, q, status=400)


def test_no_q_at_all_and_bad_paging(api):
    assert api.get(f'{V1}/search').status_code == 400
    for bad in ({'limit': '0'}, {'limit': '101'}, {'limit': 'x'}, {'before': 'cm:1'},
                {'before': f'{2 ** 63}.1'}, {'before': '1'}, {'before': '-1.1'},
                {'before': '1.1\n'}, {'before': '9' * 19 + '.1'},
                {'before': f'{2 ** 63 - 1}.{2 ** 63 - 1}'}):
        ask(api, 'a', status=400, **bad)


def test_only_words_never_operators(api, db):
    m = say(db, 'cats not dogs')
    say(db, 'cats')
    assert ids(ask(api, 'cats NOT dogs')) == [m]
    assert texts(ask(api, 'cats OR zebras')) == []


def test_channel_and_direct_messages_newest_first_in_pages(api, db):
    made = []
    for i in range(9):
        if i % 3 == 2:
            made.append(f"dm:{db.insert_direct_message(CHAT, 'in', f'word {i}', 1000 + i)}")
        else:
            made.append(say(db, f'word {i}', 1000 + i))
    made.reverse()
    for limit in (1, 2, 4, 9, 100):
        got, before = [], None
        while True:
            body = ask(api, 'word', limit=limit, **({'before': before} if before else {}))
            assert len(body['results']) <= limit
            got += ids(body)
            before = body['next']
            if before is None:
                break
            assert body['results']
        assert got == made, limit


def test_pages_are_stable_while_messages_arrive(api, db):
    first = [say(db, f'word {i}', 1000 + i) for i in range(4)]
    page = ask(api, 'word', limit=2)
    say(db, 'word new', 2000)
    assert ids(page) == first[:1:-1]
    assert ids(ask(api, 'word', limit=2, before=page['next'])) == first[1::-1]


def test_equal_timestamps_and_a_clock_that_jumped(api, db):
    made = {say(db, 'word', 1000) for _ in range(5)}
    made |= {f"dm:{db.insert_direct_message(CHAT, 'in', 'word', 1000)}" for _ in range(5)}
    made |= {say(db, 'word', ts) for ts in (5000, 10, 4000)}
    got, before = [], None
    while True:
        body = ask(api, 'word', limit=3, **({'before': before} if before else {}))
        ts = [r['message']['ts'] for r in body['results']]
        assert ts == sorted(ts, reverse=True)
        got += ids(body)
        before = body['next']
        if before is None:
            break
    assert sorted(got) == sorted(made)


def test_one_conversation(api, db):
    here = say(db, 'word')
    say(db, 'word', idx=2)
    dm = f"dm:{db.insert_direct_message(CHAT, 'in', 'word', 1)}"
    assert ids(ask(api, 'word', conversation=CONV)) == [here]
    assert ids(ask(api, 'word', conversation=f'd:{CHAT}')) == [dm]
    for unknown in ('nope', 'c:k' + '0' * 16, 'd:' + '0' * 64, "c:k' OR 1=1 --"):
        ask(api, 'word', status=404, conversation=unknown)
    page = ask(api, 'word', conversation=CONV, limit=1)
    assert page['next'] is None


def test_blocked_senders_are_left_out_before_the_limit(api, db):
    mine = say(db, 'word mine', sender='Spam', is_own=True)
    db.upsert_contact(BLOCKED, 'Bad', type=1)
    db.insert_direct_message(BLOCKED, 'in', 'word', 999)
    keep = say(db, 'word keep')
    for i in range(10):
        say(db, f'word {i}', sender='Spam')
        say(db, f'word {i}', sender='Bad')
    db.set_name_blocked('Spam', True)
    db.set_contact_blocked(BLOCKED, True)
    body = ask(api, 'word', limit=2)
    assert ids(body) == [keep, mine] and body['next'] is None
    ask(api, 'word', status=404, conversation=f'd:{BLOCKED}')


def test_a_channel_that_is_gone_is_not_found(api, db):
    say(db, 'word', idx=2)
    say(db, 'word', idx=7)              # a slot without a channel
    assert len(ids(ask(api, 'word'))) == 1
    db.delete_channel(2)
    assert ids(ask(api, 'word')) == []


def test_viewers_find_what_they_may_read(viewer, db):
    db.upsert_contact(REPEATER, 'Rep', type=2)
    db.upsert_contact(ROOM, 'Room', type=3)
    db.upsert_contact(HIDDEN, 'Hidden', type=3)
    db.save_room_settings(ROOM, viewers='read')
    say(db, 'word channel', 1000)
    dm = db.insert_direct_message
    dm(CHAT, 'in', 'word chat', 1001)
    dm(CHAT, 'in', 'word cli', 1002, txt_type=1)
    dm(REPEATER, 'out', 'word password secret', 1003)
    dm(ROOM, 'in', 'word post', 1004, txt_type=2, author_prefix=CHAT[:8])
    dm(ROOM, 'in', 'word room cli', 1005, txt_type=1)
    dm(HIDDEN, 'in', 'word hidden', 1006, txt_type=2)
    body = ask(viewer, 'word')
    assert texts(body) == ['word post', 'word chat', 'word channel']
    assert body['results'][0]['message']['author']['name'] == 'Kosu'
    assert 'secret' not in str(body) and body['next'] is None
    for key in (REPEATER, HIDDEN):
        ask(viewer, 'word', status=404, conversation=f'd:{key}')


def test_the_owner_finds_all_of_them(api, db):
    db.upsert_contact(REPEATER, 'Rep', type=2)
    db.insert_direct_message(REPEATER, 'out', 'word', 1)
    assert len(ids(ask(api, 'word'))) == 1


# -- snippets ----------------------------------------------------------------------------

def found(body, i=0):
    s = body['results'][i]['snippet']
    return s['text'], [s['text'][a:b] for a, b in s['ranges']]


def test_ranges_are_code_points_of_plain_text(api, db):
    say(db, '\U0001f600 <b>Łódź</b> & \U0001f680 łódź, ŁÓDŹ!')
    text, hits = found(ask(api, 'łódź'))
    assert text == '\U0001f600 <b>Łódź</b> & \U0001f680 łódź, ŁÓDŹ!'
    assert hits == ['Łódź', 'łódź', 'ŁÓDŹ']


def test_a_long_text_is_cut_around_the_first_match(api, db):
    say(db, 'x' * 300 + ' needle ' + 'y' * 300 + ' needle')
    text, hits = found(ask(api, 'needle'))
    assert len(text) == rules.SNIPPET and hits == ['needle']
    say(db, 'z' * 300 + ' lastword')
    assert found(ask(api, 'lastword'))[1] == ['lastword']
    say(db, 'q' * 500 + '1')
    assert found(ask(api, 'qqq'))[1] == ['q' * rules.SNIPPET]


def test_markers_in_the_text_change_nothing(api, db):
    evil = '\x02\x03 \x02abc word \x03 <mark>'
    say(db, evil)
    assert found(ask(api, 'word')) == (evil, ['word'])


def test_a_nul_in_the_text(api, db):
    say(db, 'word\x00 word')
    text, hits = found(ask(api, 'word'))
    assert text == 'word\x00 word' and set(hits) <= {'word'}


# -- cost --------------------------------------------------------------------------------

def test_a_slow_search_answers_what_it_has_and_goes_on(api, db, monkeypatch):
    """Nothing but skipped matches for a long time: short pages, then the end."""
    old = say(db, 'word old')
    dm = f"dm:{db.insert_direct_message(CHAT, 'in', 'word', 500)}"
    for _ in range(30):
        say(db, 'word', sender='Spam')
    db.set_name_blocked('Spam', True)
    monkeypatch.setattr(storage, 'MIN_LOOKED_AT', 10)
    monkeypatch.setattr(rules, 'SEARCH_SECONDS', -1)
    got, before, pages = [], None, 0
    while True:
        body = ask(api, 'word', limit=5, **({'before': before} if before else {}))
        got += ids(body)
        before, pages = body['next'], pages + 1
        if before is None:
            break
        assert pages < 20
    assert got == [old, dm] and pages > 2


def test_the_plan_walks_the_index_and_sorts_nothing(db):
    for space, fts, table in (('cm', 'channel_messages_fts', 'channel_messages m'),
                              ('dm', 'direct_messages_fts', 'direct_messages d')):
        sql = storage._SQL.format(t=table[-1], fts=fts, table=table[:-2],
                                  visible=storage._CM if space == 'cm' else storage._DM)
        with db._provider.transaction() as conn:
            plan = [r[3] for r in conn.execute('EXPLAIN QUERY PLAN ' + sql,
                                               ('a', 'b', '"x" *', 10))]
        assert plan[0].startswith(f'SCAN {fts} VIRTUAL TABLE'), plan
        assert not any('ORDER BY' in p for p in plan), plan


def test_it_costs_a_fixed_number_of_statements(api, db, monkeypatch):
    for i in range(40):
        say(db, f'word {i}')
    count = []
    real = db.channel_messages_by_ids
    monkeypatch.setattr(db, 'channel_messages_by_ids', lambda *a: count.append(1) or real(*a))
    ask(api, 'word', limit=40)
    assert len(count) == 1


# -- jump to a date ----------------------------------------------------------------------

def page(api, conv=CONV, status=200, **q):
    r = api.get(f'{V1}/conversations/{conv}/messages', query_string=q)
    assert r.status_code == status, r.get_json()
    return r.get_json()


def got(body):
    return [m['id'] for m in body['messages']], body['has_older'], body['has_more']


def test_at_opens_the_page_that_starts_there(api, db):
    made = [say(db, f'm{i}', 1000 + 10 * (i // 2)) for i in range(6)]     # 1000 1000 1010 1010 ...
    assert got(page(api, at=1010, limit=2)) == (made[2:4], True, True)
    assert got(page(api, at=1001, limit=2)) == (made[2:4], True, True)
    assert got(page(api, at=0, limit=6)) == (made, False, False)
    assert got(page(api, at=1000, limit=2)) == (made[:2], False, True)
    assert got(page(api, at=1020)) == (made[4:], True, False)
    assert got(page(api, at=1021)) == ([], True, False)
    assert got(page(api, after=made[3], limit=1)) == (made[4:5], True, True)
    assert got(page(api, before=made[2], limit=1)) == (made[1:2], True, True)
    assert got(page(api, before=made[0])) == ([], False, False)
    assert got(page(api, limit=6)) == (made, False, False)
    assert got(page(api, limit=5)) == (made[1:], True, True)
    assert got(page(api, after=made[5])) == ([], True, False)


def test_at_with_direct_messages_and_blocked_ones(api, viewer, db):
    db.insert_direct_message(CHAT, 'in', 'cli', 1000, txt_type=1)
    plain = f"dm:{db.insert_direct_message(CHAT, 'in', 'hi', 1001)}"
    assert got(page(viewer, f'd:{CHAT}', at=1001)) == ([plain], False, False)
    assert got(page(viewer, f'd:{CHAT}', at=1002)) == ([], True, False)
    say(db, 'spam', 1000, sender='Spam')
    keep = say(db, 'x', 1001)
    db.set_name_blocked('Spam', True)
    assert got(page(viewer, at=1001)) == ([keep], False, False)


def test_at_empty_conversation_and_bad_values(api, db):
    assert got(page(api, at=5)) == ([], False, False)
    m = say(db, 'x')
    for bad in ('-1', 'x', '1.5', '1e3', '9' * 16, ' 1', '１'):
        page(api, at=bad, status=400)
    page(api, at='9' * 15)
    page(api, at=1, before=m, status=400)
    page(api, at=1, after=m, status=400)
    page(api, 'c:k' + '0' * 16, at=1, status=404)
    assert got(page(api, at='')) == ([m], False, False)
