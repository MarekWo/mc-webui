"""Observer token auth and broker presets (app/observer_auth.py, app/observer.py)."""

import base64
import json
import time
from types import SimpleNamespace

import pytest

from app import observer_auth
from app.observer import ObserverManager

pytest.importorskip('Crypto', reason='token verification needs pycryptodome')
from Crypto.PublicKey import ECC  # noqa: E402
from Crypto.Signature import eddsa  # noqa: E402

PRESET = 'meshcore-analyzer-eu'
AUD = observer_auth.PRESETS[PRESET]['audience']


def _b64d(part):
    return base64.urlsafe_b64decode(part + '=' * (-len(part) % 4))


@pytest.fixture
def node_key():
    key = ECC.generate(curve='Ed25519')
    return key, key.public_key().export_key(format='raw').hex().upper()


def _sign(key, data: bytes) -> bytes:
    return eddsa.new(key, 'rfc8032').sign(data)


# ---------------------------------------------------------------- token format

def test_token_matches_the_firmware_format_and_verifies(node_key):
    key, pub = node_key
    signing_input, exp = observer_auth.build_signing_input(pub.lower(), AUD, 1765500000)
    token = observer_auth.assemble_token(signing_input, _sign(key, signing_input.encode()))

    header_b64, payload_b64, sig_hex = token.split('.')
    assert '=' not in header_b64 + payload_b64
    assert _b64d(header_b64) == b'{"alg":"Ed25519","typ":"JWT"}'  # compact JSON
    raw_payload = _b64d(payload_b64)
    assert b' ' not in raw_payload
    payload = json.loads(raw_payload)
    assert payload == {'publicKey': pub, 'iat': 1765500000,
                       'exp': 1765500000 + 86400, 'aud': AUD}
    assert exp == payload['exp']
    assert len(sig_hex) == 128 and int(sig_hex, 16) >= 0

    verifier = eddsa.new(eddsa.import_public_key(bytes.fromhex(pub)), 'rfc8032')
    verifier.verify(f"{header_b64}.{payload_b64}".encode(), bytes.fromhex(sig_hex))


def test_username_is_v1_and_upper_key():
    assert observer_auth.token_username('ab' * 32) == 'v1_' + 'AB' * 32


@pytest.mark.parametrize('bad', [b'', b'x' * 63, b'x' * 65, None])
def test_assemble_refuses_a_wrong_signature(bad):
    with pytest.raises(ValueError):
        observer_auth.assemble_token('a.b', bad)


def test_public_presets_expose_what_the_ui_needs():
    entry = next(p for p in observer_auth.public_presets() if p['id'] == PRESET)
    assert entry['host'] == 'mqtt.meshcore-analyzer.eu' and entry['port'] == 443
    assert entry['auth'] == 'token' and entry['requires_iata'] is True


# ---------------------------------------------------------------- ObserverManager

class _FakeDB:
    def __init__(self, rows=(), iata='krk'):
        self.rows = {r['id']: r for r in rows}
        self.settings = {'enabled': True, 'iata': iata, 'advert_interval_hours': 0}

    def get_setting_json(self, key, default=None):
        return self.settings

    def list_observer_brokers(self):
        return list(self.rows.values())

    def get_observer_broker(self, broker_id):
        return self.rows.get(broker_id)


class _FakeDevice:
    """Signs like the radio: commands.sign(data) -> Event with 64 raw bytes."""

    def __init__(self, key, fail=None, fail_times=0):
        self.key = key
        self.fail = fail
        self.fail_times = fail_times
        self.signed = []
        self.is_connected = True
        self.mc = SimpleNamespace(commands=SimpleNamespace(sign=self._sign))

    def _sign(self, data):
        self.signed.append(data)
        if self.fail_times:
            self.fail_times -= 1
            return SimpleNamespace(payload={'error_code': 4, 'code_string': 'ERR_CODE_BAD_STATE'})
        if self.fail:
            return SimpleNamespace(payload={'reason': self.fail})
        return SimpleNamespace(payload={'signature': _sign(self.key, data)})

    def execute(self, result, timeout=30):
        return result  # _sign already returned the "awaited" event


def _row(preset=PRESET, **kw):
    row = {'id': 1, 'name': 'EU', 'host': 'mqtt.meshcore-analyzer.eu', 'port': 443,
           'username': '', 'password': '', 'use_tls': 1, 'tls_verify': 1,
           'is_disabled': 0, 'preset': preset}
    row.update(kw)
    return row


@pytest.fixture
def manager(node_key, monkeypatch):
    key, pub = node_key
    db = _FakeDB([_row()])
    obs = ObserverManager(db)
    obs._origin_id = pub
    obs._iata = 'krk'
    obs.device_manager = _FakeDevice(key)
    monkeypatch.setattr(ObserverManager, 'SIGN_RETRY_DELAY_SEC', 0)
    built = []

    def fake_build(row, preset=None, token=None, token_iat=0, token_exp=0):
        ci = obs._base_entry(row, preset)
        ci.update(client=object(), token=token, token_iat=token_iat, token_exp=token_exp)
        built.append(ci)
        return ci
    monkeypatch.setattr(obs, '_build_client', fake_build)
    obs.built = built
    return obs


def test_token_broker_gets_a_device_signed_token(manager, node_key):
    _, pub = node_key
    ci = manager._make_entry(_row())
    assert ci['client'] is not None and ci['token_auth']
    payload = json.loads(_b64d(ci['token'].split('.')[1]))
    assert payload['publicKey'] == pub and payload['aud'] == AUD
    assert ci['host'] == 'mqtt.meshcore-analyzer.eu' and ci['port'] == 443


def test_the_token_is_cached_across_reloads(manager):
    manager._make_entry(_row())
    manager._make_entry(_row())
    assert len(manager.device_manager.signed) == 1


def test_no_iata_means_no_client_and_a_visible_error(manager):
    manager._iata = ''
    ci = manager._make_entry(_row())
    assert ci['client'] is None and 'IATA' in ci['last_error']
    assert manager.device_manager.signed == []


def test_a_refused_signature_is_shown_and_retried_later(manager):
    manager.device_manager.fail = 'unsupported'
    ci = manager._make_entry(_row())
    assert ci['client'] is None
    assert 'token signing failed' in ci['last_error'] and 'unsupported' in ci['last_error']
    assert ci['next_retry'] > time.time()


def test_device_offline_does_not_call_sign(manager):
    manager.device_manager.is_connected = False
    ci = manager._make_entry(_row())
    assert ci['client'] is None and 'device not connected' in ci['last_error']
    assert manager.device_manager.signed == []


def test_password_broker_is_untouched(manager):
    ci = manager._make_entry(_row(preset=None, host='mqtt.example', port=1883))
    assert not ci['token_auth'] and ci['token'] is None
    assert manager.device_manager.signed == []


def test_unknown_preset_is_an_error_entry(manager):
    ci = manager._make_entry(_row(preset='gone'))
    assert ci['client'] is None and 'unknown preset' in ci['last_error']


def test_hot_path_and_teardown_skip_error_entries(manager):
    manager._iata = ''
    manager._clients = [manager._make_entry(_row())]
    manager._started = True
    manager.handle_raw_packet('1100' + 'ab' * 10)  # must not touch client None
    manager._stop_clients(manager._clients)


def test_renewal_rebuilds_before_exp(manager, monkeypatch):
    ci = manager._make_entry(_row())
    manager._clients = [ci]
    calls = []
    monkeypatch.setattr(manager, '_rebuild_broker', lambda bid: calls.append(bid))
    manager.check_tokens(now=ci['token_exp'] - 3600)
    assert calls == []
    manager.check_tokens(now=ci['token_exp'] - observer_auth.TOKEN_RENEW_BEFORE_SEC + 1)
    assert calls == [1]


def test_refused_login_resigns_at_most_every_ten_minutes(manager, monkeypatch):
    ci = manager._make_entry(_row())
    ci['auth_failed'] = True
    manager._clients = [ci]
    calls = []
    monkeypatch.setattr(manager, '_rebuild_broker', lambda bid: calls.append(bid))
    manager.check_tokens(now=ci['token_iat'] + 60)
    assert calls == []
    manager.check_tokens(now=ci['token_iat'] + manager.TOKEN_AUTH_RETRY_SEC)
    assert calls == [1]


def test_rebuild_swaps_in_a_fresh_token(manager, monkeypatch):
    old = manager._make_entry(_row())
    manager._clients = [old]
    monkeypatch.setattr(manager, '_stop_clients', lambda clients, publish_offline=True: None)
    manager._rebuild_broker(1)
    new = manager._clients[0]
    assert new is not old and new['client'] is not None
    assert len(manager.device_manager.signed) == 2  # renew=True bypasses the cache


def test_failed_renewal_keeps_the_working_client(manager, monkeypatch):
    old = manager._make_entry(_row())
    manager._clients = [old]
    manager.device_manager.fail = 'busy'
    manager._rebuild_broker(1)
    assert manager._clients[0] is old and old['next_retry'] > time.time()


def test_auth_refusal_marks_the_entry():
    obs = ObserverManager(_FakeDB())
    ci = {'name': 'EU', 'connected': True, 'last_error': None}
    obs._on_connect_cb(None, ci, {}, SimpleNamespace(value=134, is_failure=True))
    assert ci['auth_failed'] is True and ci['connected'] is False


# ---------------------------------------------------------------- API

# dev has no shared conftest: a bare Flask app with the real /api blueprint,
# a real Database on a temp file and a real ObserverManager (reload stubbed)

@pytest.fixture
def db(tmp_path):
    from app.database import Database
    return Database(tmp_path / 'test.db')


@pytest.fixture
def api(db, monkeypatch):
    from flask import Flask
    from app.routes import api as api_module
    monkeypatch.setattr(ObserverManager, 'reload', lambda self: None)
    app = Flask(__name__)
    app.register_blueprint(api_module.api_bp)
    app.db = db
    app.observer_manager = ObserverManager(db)
    with app.test_client() as test_client:
        yield test_client


def test_preset_column_is_added_to_an_existing_database(tmp_path):
    import sqlite3
    from app.database import Database
    path = tmp_path / 'old.db'
    with sqlite3.connect(path) as conn:  # observer_brokers as dev created it before presets
        conn.execute("""CREATE TABLE observer_brokers (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
            host TEXT NOT NULL, port INTEGER NOT NULL DEFAULT 1883,
            username TEXT NOT NULL DEFAULT '', password TEXT NOT NULL DEFAULT '',
            use_tls INTEGER NOT NULL DEFAULT 0, tls_verify INTEGER NOT NULL DEFAULT 1,
            is_disabled INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now')))""")
        conn.execute("INSERT INTO observer_brokers (name, host) VALUES ('old', 'mqtt.example')")
    conn.close()
    db = Database(path)
    [row] = db.list_observer_brokers()
    assert row['name'] == 'old' and row['preset'] is None
    db.update_observer_broker(row['id'], preset=PRESET)
    assert db.get_observer_broker(row['id'])['preset'] == PRESET
    db.update_observer_broker(row['id'], preset='')
    assert db.get_observer_broker(row['id'])['preset'] is None


def test_api_creates_a_preset_broker(api):
    resp = api.post('/api/observer/brokers', json={'preset': PRESET})
    assert resp.status_code == 201, resp.get_json()
    broker = resp.get_json()['broker']
    assert broker['name'] == 'MeshCore Analyzer EU'
    assert broker['preset'] == PRESET and broker['token_auth'] is True
    assert broker['host'] == 'mqtt.meshcore-analyzer.eu' and broker['port'] == 443
    assert broker['use_tls'] is True and broker['has_password'] is False

    status = api.get('/api/observer/status').get_json()['status']
    assert any(p['id'] == PRESET for p in status['presets'])
    assert status['brokers'][0]['token_auth'] is True


def test_api_turns_a_preset_broker_back_into_a_typed_in_one(api):
    bid = api.post('/api/observer/brokers', json={'preset': PRESET}).get_json()['broker']['id']
    resp = api.put(f'/api/observer/brokers/{bid}',
                   json={'preset': '', 'host': 'mqtt.example', 'port': 1883})
    broker = resp.get_json()['broker']
    assert broker['preset'] == '' and broker['token_auth'] is False
    assert broker['host'] == 'mqtt.example'


@pytest.mark.parametrize('body', [{'preset': PRESET},
                                  {'name': 'Mine', 'host': 'mqtt.example'}])
def test_api_creates_a_broker_switched_off(api, db, body):
    resp = api.post('/api/observer/brokers', json={**body, 'is_disabled': True})
    broker = resp.get_json()['broker']
    assert resp.status_code == 201 and broker['is_disabled'] is True
    assert db.get_observer_broker(broker['id'])['is_disabled']


def test_api_refuses_an_unknown_preset(api):
    resp = api.post('/api/observer/brokers', json={'preset': 'nope'})
    assert resp.status_code == 400


def test_verify_token_accepts_the_right_key_only(node_key):
    key, pub = node_key
    signing_input, _ = observer_auth.build_signing_input(pub, AUD, 1765500000)
    token = observer_auth.assemble_token(signing_input, _sign(key, signing_input.encode()))
    assert observer_auth.verify_token(token, pub)
    other = ECC.generate(curve='Ed25519').public_key().export_key(format='raw').hex()
    assert not observer_auth.verify_token(token, other)
    assert not observer_auth.verify_token(token[:-2] + '00', pub)


def test_a_signature_from_another_key_is_refused(manager):
    manager.device_manager.key = ECC.generate(curve='Ed25519')
    ci = manager._make_entry(_row())
    assert ci['client'] is None and 'other than its public key' in ci['last_error']


def test_marwoj_preset_is_tcp_tls_with_its_own_audience(manager):
    preset = observer_auth.get_preset('marwoj-analyzer')
    assert (preset['host'], preset['port'], preset['transport']) == ('mqtt.marwoj.net', 8883, 'tcp')
    assert preset['tls'] and preset['audience'] == 'mqtt.marwoj.net'
    entry = next(p for p in observer_auth.public_presets() if p['id'] == 'marwoj-analyzer')
    assert entry['approval_contact'] == ''  # the broker accepts new keys at once
    ci = manager._make_entry(_row(preset='marwoj-analyzer', id=2, name='MarWoj'))
    assert json.loads(_b64d(ci['token'].split('.')[1]))['aud'] == 'mqtt.marwoj.net'
    assert (ci['host'], ci['port']) == ('mqtt.marwoj.net', 8883)


def test_token_refusal_says_bad_token_or_key_not_accepted():
    obs = ObserverManager(_FakeDB())
    ci = {'name': 'MarWoj', 'connected': False, 'last_error': None, 'token_auth': True}
    obs._on_connect_cb(None, ci, {}, SimpleNamespace(value=135, is_failure=True))
    assert 'not accepted' in ci['last_error'] and ci['auth_failed']


def test_a_failed_signing_attempt_is_retried(manager):
    manager.device_manager.fail_times = 2
    ci = manager._make_entry(_row())
    assert ci['client'] is not None and len(manager.device_manager.signed) == 3


def test_signing_gives_up_after_three_attempts(manager):
    manager.device_manager.fail_times = 3
    ci = manager._make_entry(_row())
    assert ci['client'] is None and 'ERR_CODE_BAD_STATE' in ci['last_error']


def test_disconnect_after_a_refusal_keeps_the_refusal_message():
    obs = ObserverManager(_FakeDB())
    ci = {'name': 'MarWoj', 'connected': False, 'last_error': None, 'token_auth': True}
    obs._on_connect_cb(None, ci, {}, SimpleNamespace(value=135, is_failure=True))
    obs._on_disconnect_cb(None, ci, {}, 'Unspecified error')
    assert 'not accepted' in ci['last_error']


@pytest.mark.parametrize('demo, target', [(False, {}), (True, {'to': 'demo_owner'})])
def test_status_event_goes_to_unlocked_clients_only_in_demo(db, monkeypatch, demo, target):
    from app import demo_guard
    monkeypatch.setattr(demo_guard, 'is_demo', lambda: demo)
    emits = []
    sio = SimpleNamespace(emit=lambda event, data, **kw: emits.append((event, kw)))
    manager = ObserverManager(db, sio)
    manager._emit_status(force=True)
    assert emits == [('observer_status', {'namespace': '/chat', **target})]
