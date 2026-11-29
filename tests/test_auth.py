"""app/auth without Flask: passwords, tokens, the instance secret, backoff,
the policy tables, the repository and AuthService, and the CLI (R13)."""

import io
import os
import threading

import pytest

from app.auth import instance, passwords, roles, tokens
from app.auth.ratelimit import Backoff
from app.auth.service import AuthError, AuthService
from app.storage.server_db import ServerDatabase


# ---------------------------------------------------------------- passwords

def test_hash_and_verify():
    h = passwords.hash_password('correct horse')
    assert h.startswith('$argon2id$')
    assert passwords.verify(h, 'correct horse')
    assert not passwords.verify(h, 'correct horsE')
    assert not passwords.verify(h, '')
    assert not passwords.verify(h, None)
    assert not passwords.verify('not a hash', 'correct horse')


@pytest.mark.parametrize('pw,problem', [
    ('', 'password_required'), (None, 'password_required'), ('short', 'password_too_short'),
    ('x' * 1025, 'password_too_long'), ('long enough', '')])
def test_validate(pw, problem):
    assert passwords.validate(pw) == problem


def test_huge_input_is_refused_without_hashing():
    h = passwords.hash_password('correct horse')
    assert not passwords.verify(h, 'x' * 5000)


# ---------------------------------------------------------------- tokens

def test_device_token_is_256_bit_and_random():
    a, b = tokens.new_device_token(), tokens.new_device_token()
    assert a != b and len(a) >= 43


def test_codes_normalize_look_alikes():
    code = tokens.new_code()
    assert len(code) == 11 and code[5] == '-'
    assert tokens.normalize_code(code.lower()) == code.replace('-', '')
    assert tokens.normalize_code('o1l-i') == '0111'
    assert tokens.normalize_code('ab$cd') == ''
    assert tokens.normalize_code(None) == ''
    assert tokens.code_hash('abcde-fghjk') == tokens.code_hash('ABCDEFGHJK')


def test_csrf_token_is_per_session():
    key = b'k' * 32
    assert tokens.csrf_token(key, 's1') == tokens.csrf_token(key, 's1')
    assert tokens.csrf_token(key, 's1') != tokens.csrf_token(key, 's2')
    assert not tokens.same(None, 'x')


# ---------------------------------------------------------------- instance secret

def test_instance_secret_created_once(tmp_path):
    path = tmp_path / 'server' / 'instance.key'
    a = instance.load_or_create(path)
    assert len(a) == 32 and instance.load_or_create(path) == a
    if os.name != 'nt':
        assert (path.stat().st_mode & 0o777) == 0o600


def test_truncated_secret_is_refused(tmp_path):
    path = tmp_path / 'instance.key'
    path.write_bytes(b'short')
    with pytest.raises(RuntimeError):
        instance.load_or_create(path)


def test_derived_keys_are_distinct(tmp_path):
    keys = instance.InstanceKeys(instance.load_or_create(tmp_path / 'k'))
    derived = {keys.flask_secret_key, keys.csrf_key, keys.at_rest_key}
    assert len(derived) == 3
    assert len(keys.instance_id) == 16
    other = instance.InstanceKeys(b'\x01' * 32)
    assert other.flask_secret_key != keys.flask_secret_key


# ---------------------------------------------------------------- backoff

def test_backoff_allows_free_failures_then_doubles():
    now = [1000.0]
    b = Backoff(free_failures=2, clock=lambda: now[0])
    b.failure('k')
    b.failure('k')
    assert b.retry_after('k') == 1.0        # 2^0 after the 2 free ones
    b.failure('k')
    assert b.retry_after('k') == 2.0
    now[0] += 2
    assert b.retry_after('k') == 0.0
    b.success('k')
    assert b.retry_after('k') == 0.0


def test_backoff_window_and_cap():
    now = [0.0]
    b = Backoff(free_failures=0, window=60, max_delay=10, clock=lambda: now[0])
    for _ in range(20):
        b.failure('k')
    assert b.retry_after('k') == 10
    now[0] += 61
    assert b.retry_after('k') == 0


def test_backoff_is_thread_safe_and_bounded():
    b = Backoff(max_keys=50)
    threads = [threading.Thread(target=lambda i=i: [b.failure(f'k{i}-{j}') for j in range(20)])
               for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(b._failures) <= 50


# ---------------------------------------------------------------- policy

def test_decide_table():
    d = roles.decide
    assert d(None, 'GET /health', False) is None
    assert d(None, 'GET /api/messages', False) == 'auth_required'
    assert d(None, None, False) == 'auth_required'       # unknown path: no probing
    assert d('owner', 'POST /api/device/reboot', False) is None
    assert d('viewer', 'GET /api/messages', False) is None
    assert d('viewer', None, False) is None              # a plain 404 for them
    assert d('viewer', 'GET /api/backup/download', False) == 'forbidden'
    assert d('viewer', 'GET /api/some/new/route', False) == 'forbidden'   # default deny
    assert d('viewer', 'POST /api/messages', False) == 'forbidden'
    assert d('viewer', 'POST /api/messages', True) is None
    assert d('viewer', 'POST /api/device/reboot', True) == 'forbidden'
    assert roles.rule_key('HEAD', '/api/status') == 'GET /api/status'


def test_tables_do_not_overlap():
    assert not (roles.VIEWER_READ & roles.OWNER_READ)
    assert not (roles.PUBLIC & (roles.VIEWER_READ | roles.OWNER_READ))


# ---------------------------------------------------------------- service

class Clock:
    def __init__(self, t=1_800_000_000):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def sdb(tmp_path):
    database = ServerDatabase(tmp_path / 'server' / 'mc-server.db')
    yield database
    database.close()


@pytest.fixture
def svc(sdb, tmp_path):
    keys = instance.InstanceKeys(instance.load_or_create(tmp_path / 'server' / 'instance.key'))
    return AuthService(sdb.auth, keys, tmp_path / 'setup-code.txt', clock=Clock())


def test_bootstrap_writes_a_setup_code_and_keeps_it(svc, tmp_path, caplog):
    svc.bootstrap()
    code = instance.read_setup_code(tmp_path / 'setup-code.txt')
    assert len(tokens.normalize_code(code)) == 16
    assert 'SETUP CODE: ' + code in caplog.text
    svc.bootstrap()
    assert instance.read_setup_code(tmp_path / 'setup-code.txt') == code


def test_setup_needs_the_code_and_only_works_once(svc, tmp_path):
    svc.bootstrap()
    code = instance.read_setup_code(tmp_path / 'setup-code.txt')
    with pytest.raises(AuthError) as e:
        svc.complete_setup('AAAA-AAAA-AAAA-AAAA', 'long enough pw')
    assert e.value.code == 'invalid_setup_code'
    with pytest.raises(AuthError) as e:
        svc.complete_setup(code, 'short')
    assert e.value.code == 'password_too_short'
    session = svc.complete_setup(code.lower(), 'long enough pw')
    assert svc.resolve_session(session).role == 'owner'
    assert not (tmp_path / 'setup-code.txt').exists()
    with pytest.raises(AuthError) as e:
        svc.complete_setup(code, 'another password')
    assert e.value.code == 'already_set'


def test_first_password_insert_cannot_race(sdb):
    assert sdb.auth.create_owner('h1', 'setup', 1)
    assert not sdb.auth.create_owner('h2', 'setup', 2)
    assert sdb.auth.get_owner()['password_hash'] == 'h1'


def test_setup_attempts_are_rate_limited(svc):
    svc.bootstrap()
    for _ in range(5):
        with pytest.raises(AuthError):
            svc.complete_setup('BAD', 'long enough pw', ip='1.2.3.4')
    with pytest.raises(AuthError) as e:
        svc.complete_setup('BAD', 'long enough pw', ip='1.2.3.4')
    assert e.value.code == 'too_many_attempts' and e.value.retry_after > 0


def test_env_password_is_applied_and_ends_sessions(sdb, tmp_path):
    keys = instance.InstanceKeys(instance.load_or_create(tmp_path / 'k'))
    a = AuthService(sdb.auth, keys, tmp_path / 'sc.txt', env_password='first password')
    a.bootstrap()
    s1 = a.login('first password')
    a.bootstrap()                                 # unchanged: session survives
    assert a.resolve_session(s1) is not None
    b = AuthService(sdb.auth, keys, tmp_path / 'sc.txt', env_password='second password')
    b.bootstrap()
    b.invalidate_cache()
    assert b.resolve_session(s1) is None
    assert b.login('second password')
    with pytest.raises(AuthError) as e:
        b.change_password('second password', 'third password')
    assert e.value.code == 'password_managed_by_env'


def test_login_rate_limit_is_checked_before_verifying(svc, monkeypatch):
    svc.reset_password('the password')
    for _ in range(5):
        with pytest.raises(AuthError):
            svc.login('wrong', ip='9.9.9.9')
    calls = []
    monkeypatch.setattr(passwords, 'verify', lambda *a: calls.append(a) or True)
    with pytest.raises(AuthError) as e:
        svc.login('the password', ip='9.9.9.9')
    assert e.value.code == 'too_many_attempts' and calls == []
    assert svc.login('the password', ip='8.8.8.8')     # another address is fine


def test_sessions_slide_and_expire(svc, sdb):
    svc.reset_password('the password')
    sid = svc.login('the password')
    row = sdb.auth.get_session(tokens.sha256_hex(sid))
    assert row['expires_at'] - row['created_at'] == 30 * 86400
    svc._clock.t += 29 * 86400
    svc.invalidate_cache()
    assert svc.resolve_session(sid) is not None       # touched: slides
    sdb.auth._provider.writer.call(lambda: None)        # flush the async touch
    svc._clock.t += 29 * 86400
    svc.invalidate_cache()
    assert svc.resolve_session(sid) is not None
    svc._clock.t += 31 * 86400
    svc.invalidate_cache()
    assert svc.resolve_session(sid) is None


def test_password_change_keeps_this_session_ends_others_keeps_tokens(svc):
    svc.reset_password('old password')
    mine, other = svc.login('old password'), svc.login('old password')
    device = svc.pair_with_password('old password', 'Phone')
    revoked = []
    svc.add_revoke_listener(lambda kind, ident: revoked.append(kind))
    with pytest.raises(AuthError):
        svc.change_password('wrong', 'new password!', mine)
    assert svc.change_password('old password', 'new password!', mine) == 1
    assert svc.resolve_session(mine) is not None
    assert svc.resolve_session(other) is None
    assert svc.resolve_token(device['token']).role == 'owner'
    assert revoked == ['sessions_except']


def test_reset_password_ends_every_session(svc):
    svc.reset_password('old password')
    s = svc.login('old password')
    svc.reset_password('new password')
    assert svc.resolve_session(s) is None


def test_pairing_code_is_single_use_and_expires(svc, sdb):
    svc.reset_password('pw pw pw pw')
    issued = svc.create_pairing_code('viewer', 'Kitchen tablet')
    assert svc.pairing_status()['state'] == 'pending'
    paired = svc.pair_with_code(issued['code'].lower(), None, ip='1.1.1.1')
    assert paired['role'] == 'viewer' and paired['name'] == 'Kitchen tablet'
    assert svc.resolve_token(paired['token']).role == 'viewer'
    assert svc.pairing_status()['state'] == 'used'
    with pytest.raises(AuthError):
        svc.pair_with_code(issued['code'])
    late = svc.create_pairing_code('owner')
    svc._clock.t += 301
    with pytest.raises(AuthError):
        svc.pair_with_code(late['code'])
    assert svc.pairing_status()['state'] == 'expired'


def test_a_new_code_replaces_the_unused_one(svc):
    first = svc.create_pairing_code()
    svc.create_pairing_code()
    with pytest.raises(AuthError):
        svc.pair_with_code(first['code'])


def test_token_is_stored_hashed(svc, sdb):
    svc.reset_password('pw pw pw pw')
    paired = svc.pair_with_password('pw pw pw pw', 'Phone', role='viewer')
    row = sdb.auth.list_devices()[0]
    assert row['token_hash'] == tokens.sha256_hex(paired['token'])
    assert paired['token'] not in str(row)


def test_device_rename_role_revoke(svc):
    svc.reset_password('pw pw pw pw')
    d = svc.pair_with_password('pw pw pw pw', '  My   phone ')
    assert svc.list_devices()[0]['name'] == 'My phone'
    events = []
    svc.add_revoke_listener(lambda kind, ident: events.append((kind, ident)))
    svc.update_device(d['device_id'], role='viewer')
    assert svc.resolve_token(d['token']).role == 'viewer'
    with pytest.raises(AuthError):
        svc.update_device(d['device_id'], role='admin')
    assert svc.revoke_device(d['device_id'])
    assert svc.resolve_token(d['token']) is None
    assert events == [('device', d['device_id']), ('device', d['device_id'])]
    svc.pair_with_password('pw pw pw pw', 'a')
    svc.pair_with_password('pw pw pw pw', 'b')
    assert svc.revoke_all_devices() == 2


def test_viewer_can_send_setting(svc):
    assert svc.viewer_can_send() is False
    svc.set_viewer_can_send(True)
    assert svc.viewer_can_send() is True


# ---------------------------------------------------------------- CLI

def test_cli_reset_password_from_stdin(svc, monkeypatch, capsys):
    from app.auth import cli
    svc.reset_password('old password')
    s = svc.login('old password')
    monkeypatch.setattr('sys.stdin', io.StringIO('brand new password\n'))
    assert cli.main(['reset-password', '--password-stdin'], service=svc) == 0
    assert 'brand new password' not in capsys.readouterr().out
    assert svc.resolve_session(s) is None
    assert svc.login('brand new password')


def test_cli_refuses_a_short_password(svc, monkeypatch):
    from app.auth import cli
    monkeypatch.setattr('sys.stdin', io.StringIO('short\n'))
    assert cli.main(['reset-password', '--password-stdin'], service=svc) == 1


def test_cli_status_and_revoke(svc, capsys):
    from app.auth import cli
    svc.reset_password('pw pw pw pw')
    svc.pair_with_password('pw pw pw pw', 'x')
    assert cli.main(['status'], service=svc) == 0
    out = capsys.readouterr().out
    assert 'password set: yes' in out and 'paired devices: 1' in out
    assert cli.main(['revoke-tokens'], service=svc) == 0
    assert svc.list_devices() == []


def test_cli_builds_its_own_service(tmp_path, monkeypatch, capsys):
    from app.auth import cli
    from app.config import Config
    cfg = Config({'MC_CONFIG_DIR': str(tmp_path)})
    assert cli.main(['status'], config=cfg) == 0
    assert 'password set: no' in capsys.readouterr().out
    assert (tmp_path / 'server' / 'instance.key').exists()
