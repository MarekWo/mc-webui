"""R16: /api/v1 errors are {"error": {"code", "message"}} with a status from
app/api/v1/errors.py; 2.x /api answers keep their own shape."""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from werkzeug.exceptions import MethodNotAllowed, NotFound  # noqa: E402

from app.api.v1.errors import status_for  # noqa: E402
from app.auth.service import AuthError  # noqa: E402
from app.radio.commands import NotConnected, RadioError, RadioRejected, RadioTimeout, WrongThread  # noqa: E402
from app.services.base import RadioBusy  # noqa: E402
from app.services.operations import NotCancellable, OperationCancelled, TooManyOperations  # noqa: E402
from app.services.paths import NoAdvertPath  # noqa: E402
from app.services.regions import RegionExists, RegionNotFound  # noqa: E402
from app.services.repeaters import (ContactNotFound, RegionMoveRefused,  # noqa: E402
                                    RepeaterBusy, RepeaterRefused)

PASSWORD = 'owner password 1'


@pytest.mark.parametrize('exc, status, code', [
    (NotCancellable('done'), 409, 'not_cancellable'),          # before ValueError
    (OperationCancelled(), 409, 'cancelled'),
    (RepeaterBusy(), 429, 'radio_busy'),                       # a RadioBusy
    (RadioBusy('slot'), 429, 'radio_busy'),
    (TooManyOperations('many'), 429, 'too_many_operations'),
    (NotConnected('no radio'), 503, 'not_connected'),          # before RuntimeError
    (RadioTimeout('late'), 504, 'radio_timeout'),              # before TimeoutError
    (RadioRejected('ERR 2'), 502, 'radio_rejected'),
    (RepeaterRefused('Err - bad'), 502, 'radio_rejected'),
    (WrongThread('loop'), 500, 'internal_error'),
    (RadioError('x'), 500, 'radio_error'),
    (ContactNotFound('ab'), 404, 'not_found'),
    (RegionNotFound('#x'), 404, 'not_found'),
    (NoAdvertPath('ab'), 404, 'not_found'),
    (LookupError('gone'), 404, 'not_found'),
    (KeyError('bug'), 500, 'internal_error'),
    (IndexError('bug'), 500, 'internal_error'),
    (RegionExists('#x'), 409, 'conflict'),
    (RegionMoveRefused('loop'), 409, 'conflict'),
    (ValueError('bad text'), 400, 'invalid_request'),
    (AuthError('invalid_password'), 401, 'invalid_password'),
    (AuthError('too_many_attempts', 5), 429, 'too_many_attempts'),
    (AuthError('invalid_role'), 400, 'invalid_role'),
    (NotFound(), 404, 'not_found'),
    (MethodNotAllowed(['GET']), 405, 'method_not_allowed'),
    (RuntimeError('secret detail'), 500, 'internal_error'),
    (TimeoutError('x'), 500, 'internal_error'),
])
def test_status_table(exc, status, code):
    got = status_for(exc)
    assert got[:2] == (status, code)


def test_internal_errors_never_echo_the_exception():
    assert 'secret' not in status_for(RuntimeError('secret detail'))[2]
    assert 'bug' not in status_for(KeyError('bug'))[2]
    assert status_for(ValueError('bad text'))[2] == 'bad text'


def test_busy_carries_retry_after():
    assert status_for(RadioBusy())[3] == 2


# ---------------------------------------------------------------- over HTTP

@pytest.fixture
def auth_app(make_app):
    app = make_app(auth='on')
    app.auth.reset_password(PASSWORD)
    return app


def owner(app):
    c = app.test_client()
    sid = app.auth.create_session('127.0.0.1', 'pytest')
    c.set_cookie(app.auth_guard.cookie_name, sid)
    c.environ_base['HTTP_X_CSRF_TOKEN'] = app.auth.csrf_token(sid)
    return c


def viewer(app):
    paired = app.auth.pair_with_password(PASSWORD, 'viewer device', role='viewer')
    c = app.test_client()
    c.environ_base['HTTP_X_MC_TOKEN'] = paired['token']
    return c


def v1_error(resp):
    body = resp.get_json()
    assert set(body) == {'error'}, body
    assert isinstance(body['error']['code'], str) and isinstance(body['error']['message'], str)
    return body['error']


def test_unknown_v1_path_is_a_json_404(auth_app):
    resp = owner(auth_app).get('/api/v1/no/such/thing')
    assert resp.status_code == 404 and v1_error(resp)['code'] == 'not_found'


def test_wrong_method_is_a_json_405(auth_app):
    resp = owner(auth_app).delete('/api/v1/auth/me')
    assert resp.status_code == 405 and v1_error(resp)['code'] == 'method_not_allowed'
    assert 'GET' in resp.headers['Allow']


def test_unknown_v1_path_with_auth_off(make_app):
    with make_app(auth='off').test_client() as c:
        resp = c.get('/api/v1/nope')
        assert resp.status_code == 404 and v1_error(resp)['code'] == 'not_found'


def test_other_paths_keep_flasks_404(auth_app):
    c = owner(auth_app)
    for path in ('/api/no-such-route', '/no-such-page'):
        resp = c.get(path)
        assert resp.status_code == 404
        assert not resp.is_json


def test_guard_refusals_on_v1_use_the_v1_shape(auth_app):
    anon = auth_app.test_client()
    resp = anon.get('/api/v1/auth/devices')
    assert resp.status_code == 401 and v1_error(resp)['code'] == 'auth_required'
    resp = anon.get('/api/v1/no/such/thing')          # unknown paths cannot be probed
    assert resp.status_code == 401 and v1_error(resp)['code'] == 'auth_required'
    resp = anon.get('/api/v1/auth/devices', headers={'X-MC-Token': 'junk'})
    assert resp.status_code == 401 and v1_error(resp)['code'] == 'invalid_token'
    resp = viewer(auth_app).get('/api/v1/auth/devices')
    err = v1_error(resp)
    assert resp.status_code == 403 and err['code'] == 'forbidden'
    assert err['required_role'] == 'owner'


def test_csrf_refusal_on_v1(auth_app):
    c = owner(auth_app)
    del c.environ_base['HTTP_X_CSRF_TOKEN']
    resp = c.post('/api/v1/auth/devices/revoke-all')
    assert resp.status_code == 403 and v1_error(resp)['code'] == 'csrf_failed'


def test_setup_required_on_v1(make_app):
    app = make_app(auth='on')
    resp = app.test_client().get('/api/v1/auth/devices')
    assert resp.status_code == 401 and v1_error(resp)['code'] == 'setup_required'


def test_2x_refusals_keep_their_shape(auth_app):
    resp = auth_app.test_client().get('/api/status')
    assert resp.status_code == 401
    assert resp.get_json() == {'success': False, 'error': 'auth_required'}
    resp = viewer(auth_app).get('/api/backup/list')
    assert resp.get_json() == {'success': False, 'error': 'forbidden', 'required_role': 'owner'}


@pytest.mark.parametrize('exc, status, code', [
    (NotConnected('x'), 503, 'not_connected'),
    (RadioBusy('x'), 429, 'radio_busy'),
    (RuntimeError('secret detail'), 500, 'internal_error'),
])
def test_a_raising_route_is_mapped(auth_app, monkeypatch, exc, status, code):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(auth_app.auth, 'list_devices', boom)
    resp = owner(auth_app).get('/api/v1/auth/devices')
    assert resp.status_code == status and v1_error(resp)['code'] == code
    assert 'secret' not in resp.get_data(as_text=True)
    if status == 429:
        assert resp.headers['Retry-After'] == '2'


def test_auth_errors_keep_their_codes(auth_app):
    resp = auth_app.test_client().post('/api/v1/auth/token', json={'password': 'wrong'})
    assert resp.status_code == 401 and v1_error(resp)['code'] == 'invalid_password'


def _caught(fn):
    try:
        fn()
    except Exception as e:
        return e
    raise AssertionError('did not raise')


def test_only_the_apps_own_messages_are_echoed():
    """Review L2: a library's ValueError text is not passed on."""
    import json
    from app.domain.messages import check_text
    lib = _caught(lambda: json.loads('{"secret": '))
    assert status_for(lib)[:3] == (400, 'invalid_request', 'invalid request')
    own = _caught(lambda: check_text(''))
    assert status_for(own)[2] == 'Message text cannot be empty'
    assert status_for(ValueError('built by the app'))[2] == 'built by the app'
