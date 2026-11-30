"""Login attempts of a browser that logged in before have a counter of their
own: a stranger at the same address (proxy, tunnel) does not delay it."""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.auth import tokens  # noqa: E402
from tests.test_auth_web import PASSWORD, form_csrf, set_password  # noqa: E402


@pytest.fixture
def auth_app(make_app):
    app = make_app(auth='on')
    set_password(app)
    return app


def post_login(client, password):
    csrf = form_csrf(client.get('/login').get_data(as_text=True))
    resp = client.post('/login', data={'csrf': csrf, 'password': password})
    resp.get_data()             # read to the end: gives its place in the login pool back
    return resp


def login(client, password):
    return post_login(client, password).status_code


def known_client(app):
    c = app.test_client()
    assert login(c, PASSWORD) == 302
    c.post('/logout')
    return c


def cookie(app, client):
    return client.get_cookie(app.auth_guard.known_cookie_name, path='/login')


def strangers_wrong_passwords(app):
    c = app.test_client()
    codes = [login(c, 'wrong password') for _ in range(8)]
    assert codes[0] == 401 and codes[-1] == 429
    return c


def test_a_known_browser_logs_in_while_a_stranger_guesses(auth_app):
    known = known_client(auth_app)
    stranger = strangers_wrong_passwords(auth_app)
    assert login(auth_app.test_client(), PASSWORD) == 429       # a new device: may have to wait
    assert login(known, PASSWORD) == 302
    assert login(stranger, 'wrong password') == 429             # its success frees nobody else


def test_a_known_browser_is_limited_itself(auth_app):
    known = known_client(auth_app)
    codes = [login(known, 'wrong password') for _ in range(8)]
    assert codes[0] == 401 and codes[-1] == 429
    assert login(auth_app.test_client(), PASSWORD) == 302       # and delays nobody else


def test_the_cookie(auth_app):
    c = auth_app.test_client()
    resp = post_login(c, PASSWORD)
    line = next(h for h in resp.headers.getlist('Set-Cookie') if h.startswith('mc_known_'))
    for part in ('HttpOnly', 'SameSite=Strict', 'Path=/login', 'Max-Age=31536000'):
        assert part in line
    assert 'mc_known_' not in str(post_login(auth_app.test_client(), 'wrong').headers)
    first = cookie(auth_app, c).value
    c.post('/logout')
    assert login(c, PASSWORD) == 302
    assert cookie(auth_app, c).value.split('.')[0] == first.split('.')[0]    # one counter per browser


def test_the_cookie_is_no_credential(auth_app):
    value = cookie(auth_app, known_client(auth_app)).value
    c = auth_app.test_client()
    c.set_cookie(auth_app.auth_guard.known_cookie_name, value)
    c.set_cookie(auth_app.auth_guard.cookie_name, value)
    assert c.get('/api/status').status_code == 401
    assert c.get('/socket.io/?EIO=4&transport=polling').status_code == 401


@pytest.mark.parametrize('forge', [
    lambda v: 'x' + v, lambda v: v[:-1] + ('0' if v[-1] != '0' else '1'),
    lambda v: 'other.' + v.split('.', 1)[1],
    lambda v: '.'.join([v.split('.')[0], '9' * 12, v.split('.')[2]]),
    lambda v: '', lambda v: '..', lambda v: 'a.b.c', lambda v: 'x' * 5000, lambda v: 'ł.1.2',
    lambda v: 'a.' + '9' * 150 + '.b'])
def test_a_made_up_cookie_has_no_counter_of_its_own(auth_app, forge):
    value = cookie(auth_app, known_client(auth_app)).value
    assert auth_app.auth.known_browser_id(value)
    assert auth_app.auth.known_browser_id(forge(value)) == ''


def test_a_stranger_gains_no_attempts_from_made_up_cookies(auth_app):
    codes = []
    for i in range(12):
        c = auth_app.test_client()
        c.set_cookie(auth_app.auth_guard.known_cookie_name, f'id{i}.9999999999.{"0" * 64}',
                     path='/login')
        codes.append(login(c, 'wrong password'))
    assert codes[-1] == 429 and codes.count(401) <= 6


def test_it_expires(auth_app):
    value = cookie(auth_app, known_client(auth_app)).value
    owner = auth_app.auth.repo.get_owner()
    key, when = auth_app.auth.keys.known_browser_key, int(value.split('.')[1])
    assert tokens.known_browser_id(key, owner['password_hash'], value, when - 1)
    assert not tokens.known_browser_id(key, owner['password_hash'], value, when)


def test_a_new_password_ends_every_known_browser_but_the_changing_one(auth_app):
    other = known_client(auth_app)
    c = auth_app.test_client()
    assert login(c, PASSWORD) == 302
    sid = c.get_cookie(auth_app.auth_guard.cookie_name).value
    resp = c.put('/api/v1/auth/password', json={'current': PASSWORD, 'new': 'another password 2'},
                 headers={'X-CSRF-Token': auth_app.auth.csrf_token(sid)})
    assert resp.status_code == 200
    valid = auth_app.auth.known_browser_id
    assert not valid(cookie(auth_app, other).value)
    assert valid(cookie(auth_app, c).value)
    auth_app.auth.reset_password('third password 3')
    assert not valid(cookie(auth_app, c).value)


def test_setup_makes_the_browser_known(make_app):
    app = make_app(auth='on')
    c = app.test_client()
    csrf = form_csrf(c.get('/setup').get_data(as_text=True))
    code = app.auth.setup_code_path.read_text().strip()
    resp = c.post('/setup', data={'csrf': csrf, 'code': code, 'password': PASSWORD,
                                  'password2': PASSWORD})
    assert resp.status_code == 302
    assert app.auth.known_browser_id(cookie(app, c).value)


def test_pairing_is_counted_by_address_as_before(auth_app):
    known = known_client(auth_app)
    for _ in range(8):
        resp = known.post('/api/v1/auth/token', json={'password': 'wrong'})
        assert resp.get_json()['error']['code']
    assert resp.status_code == 429
