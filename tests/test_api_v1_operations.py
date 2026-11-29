"""R16: operations on /api/v1 and who started them."""

import pytest

from app.auth.service import ANONYMOUS_VIEWER, AUTH_OFF, Principal, principal_key

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')


def test_principal_key():
    assert principal_key(Principal('viewer', 'token', device_id=7)) == 'device:7'
    assert principal_key(Principal('owner', 'session', session_hash='ab' * 32)) == \
        'session:' + 'ab' * 8
    assert principal_key(AUTH_OFF) == 'auth_off'
    assert principal_key(ANONYMOUS_VIEWER) == 'anonymous'
    assert principal_key(None) == 'anonymous'


@pytest.fixture
def owner(make_app, device):
    app = make_app(manager=device.dm, auth='off')
    return app, app.test_client()


def test_a_quick_kind_that_fails_answers_200_failed(owner, device):
    app, c = owner

    def boom():
        raise RuntimeError('no telemetry')
    device.dm.telemetry.self_telemetry = boom
    resp = c.post('/api/v1/operations', json={'kind': 'device.telemetry'})
    assert resp.status_code == 200
    op = resp.get_json()['operation']
    assert op['state'] == 'failed' and op['error'] == 'no telemetry' and op['result'] is None
    assert app.device_manager.operations.operation(op['id']).started_by == 'auth_off'


def test_a_slow_quick_kind_answers_202(owner, device, monkeypatch):
    import threading
    from app.api.v1 import operations
    monkeypatch.setattr(operations, 'QUICK_WAIT', 0.05)
    gate = threading.Event()
    device.dm.telemetry.self_telemetry = lambda: gate.wait(5)
    app, c = owner
    resp = c.post('/api/v1/operations', json={'kind': 'device.telemetry'})
    gate.set()
    assert resp.status_code == 202 and resp.get_json()['operation']['state'] == 'running'


def test_bad_params_are_400_even_without_a_radio(make_app):
    app = make_app(auth='off')
    resp = app.test_client().post('/api/v1/operations',
                                  json={'kind': 'path.trace', 'params': {'path': 'zz'}})
    assert resp.status_code == 400


def test_results_of_2x_operations_are_not_served(owner):
    app, c = owner
    ops = app.device_manager.operations
    ops.run('repeater.cli', 'Rep', lambda op: {'reply': 'password: hunter2'})
    op_id = ops.list()[0]['id']
    got = c.get(f'/api/v1/operations/{op_id}').get_json()['operation']
    assert got['state'] == 'succeeded' and got['result'] is None


@pytest.mark.parametrize('body', [None, [], {'kind': 5}, {'kind': 'path.trace', 'params': []}])
def test_bad_requests_start_nothing(owner, body):
    app, c = owner
    assert c.post('/api/v1/operations', json=body).status_code == 400
    assert app.device_manager.operations.list() == []


def test_errors_of_sensitive_operations_are_not_kept():
    """Review L3: a failed CLI command may echo its text in the error."""
    from app.services.operations import SENSITIVE_ERROR, OperationRegistry
    published = []
    ops = OperationRegistry(publish=lambda t, p: published.append(p))

    def fail(op):
        raise RuntimeError('password hunter2 rejected')
    op = ops.submit('device.cli', None, fail, sensitive=True)
    ops.wait(op.id, 5)
    assert ops.get(op.id)['error'] == SENSITIVE_ERROR
    assert ops.get(op.id)['error_type'] == 'RuntimeError'
    assert all('hunter2' not in str(p) for p in published)
