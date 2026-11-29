"""Stored repeater/MQTT passwords and the diagnostics upload token are sealed
at rest with the instance key (R14, app/storage/secretbox.py)."""

import json
import logging
import sqlite3

import pytest

from app.database import Database
from app.storage.secretbox import (LABEL_BROKER_PASSWORD, LABEL_REPEATER_PASSWORD, PREFIX,
                                   SecretBox, SecretCodec)

KEY_A = b'A' * 32
KEY_B = b'B' * 32
PK = 'cd' * 32
SENTINEL = 'Sentinel-Repeater-Pw-4711'
BROKER_PW = 'Sentinel-Broker-Pw-4712'
TOKEN = 'Sentinel-Upload-Token-4713'


# ---------------------------------------------------------------- the box

def test_round_trip_and_random_nonce():
    box = SecretBox(KEY_A)
    a, b = box.seal('pw', 'x'), box.seal('pw', 'x')
    assert a.startswith(PREFIX) and a != b
    assert box.open(a, 'x') == 'pw'


@pytest.mark.parametrize('mutate', [
    lambda s: s[:-2] + ('A' if s[-2] != 'A' else 'B') + s[-1],   # tampered tag
    lambda s: s[:len(PREFIX) + 4],                                 # truncated
    lambda s: PREFIX + '***not base64***',
])
def test_bad_ciphertext_does_not_open(mutate):
    box = SecretBox(KEY_A)
    assert box.open(mutate(box.seal('pw', 'x')), 'x') is None


def test_wrong_key_or_column_does_not_open():
    sealed = SecretBox(KEY_A).seal('pw', 'repeaters.password')
    assert SecretBox(KEY_B).open(sealed, 'repeaters.password') is None
    assert SecretBox(KEY_A).open(sealed, 'observer_brokers.password') is None


def test_key_length_is_checked():
    with pytest.raises(ValueError):
        SecretBox(b'short')


def test_codec_rules():
    c = SecretCodec()
    assert c.seal('pw', 'x') == 'pw'                  # no key yet: 2.x behaviour
    assert c.reveal('pw', 'x') == 'pw'
    c.box = SecretBox(KEY_A)
    assert c.seal('', 'x') == '' and c.seal(None, 'x') is None
    sealed = c.seal('pw', 'x')
    assert c.seal(sealed, 'x') == sealed              # never double-sealed
    assert c.reveal(sealed, 'x') == 'pw'
    assert c.reveal('legacy plaintext', 'x') == 'legacy plaintext'
    assert SecretCodec().reveal(sealed, 'x') == ''    # no key: "no saved password"
    assert SecretCodec(SecretBox(KEY_B)).reveal(sealed, 'x') == ''


# ---------------------------------------------------------------- the database

def raw(db, sql, *args):
    with sqlite3.connect(db.db_path) as conn:
        return conn.execute(sql, args).fetchone()[0]


def seed(db):
    db.add_repeater(PK)
    db.set_repeater_password(PK, SENTINEL)
    broker = db.create_observer_broker('b1', 'mqtt.example', 1883, 'user', BROKER_PW)
    db.set_setting_json('diagnostics_upload', {'url': 'https://share.marwoj.net', 'token': TOKEN})
    return broker


def test_written_sealed_read_plain(tmp_path):
    db = Database(tmp_path / 'r.db')
    db.attach_secret_box(SecretBox(KEY_A))
    broker = seed(db)
    assert raw(db, 'SELECT password FROM repeaters').startswith(PREFIX)
    assert raw(db, 'SELECT password FROM observer_brokers').startswith(PREFIX)
    assert db.get_repeater(PK)['password'] == SENTINEL
    assert db.get_repeaters()[0]['password'] == SENTINEL
    assert db.get_observer_broker(broker)['password'] == BROKER_PW
    db.update_observer_broker(broker, password='new broker pw')
    assert raw(db, 'SELECT password FROM observer_brokers').startswith(PREFIX)
    assert db.list_observer_brokers()[0]['password'] == 'new broker pw'
    db.update_observer_broker(broker, name='renamed')          # None = unchanged
    assert db.get_observer_broker(broker)['password'] == 'new broker pw'


def test_plaintext_from_2x_is_sealed_on_attach_and_leaves_the_file(tmp_path, caplog):
    db = Database(tmp_path / 'r.db')               # no key: stored as in 2.x
    seed(db)
    assert raw(db, 'SELECT password FROM repeaters') == SENTINEL
    cursor = db.event_cursor()
    with caplog.at_level(logging.INFO, logger='app.database'):
        result = db.attach_secret_box(SecretBox(KEY_A))
    assert result == {'sealed': 3, 'unreadable': 0}
    assert 'Encrypted 3 stored password(s)' in caplog.text
    assert db.attach_secret_box(SecretBox(KEY_A)) == {'sealed': 0, 'unreadable': 0}
    assert db.event_cursor() == cursor             # no events for the pass
    token = json.loads(raw(db, "SELECT value FROM app_settings WHERE key='diagnostics_upload'"))
    assert token['token'].startswith(PREFIX)
    db.close()
    data = b''.join(p.read_bytes() for p in tmp_path.glob('r.db*'))
    for secret in (SENTINEL, BROKER_PW, TOKEN):
        assert secret.encode() not in data


def test_a_backup_holds_no_plaintext(tmp_path):
    db = Database(tmp_path / 'r.db')
    seed(db)
    db.attach_secret_box(SecretBox(KEY_A))
    backup = db.create_backup(tmp_path / 'backups')
    path = backup if not isinstance(backup, dict) else backup.get('path')
    assert path
    data = open(path, 'rb').read()
    assert SENTINEL.encode() not in data and BROKER_PW.encode() not in data


def test_another_instance_key_reads_as_no_saved_password(tmp_path, caplog):
    db = Database(tmp_path / 'r.db')
    db.attach_secret_box(SecretBox(KEY_A))
    seed(db)
    db.seal_stored_secrets()            # the raw setting write above is not sealed by itself
    sealed = raw(db, 'SELECT password FROM repeaters')
    other = Database(tmp_path / 'r.db')
    with caplog.at_level(logging.WARNING, logger='app.database'):
        assert other.attach_secret_box(SecretBox(KEY_B)) == {'sealed': 0, 'unreadable': 3}
    assert 'cannot be read' in caplog.text
    assert other.get_repeater(PK)['password'] == ''
    assert other.list_observer_brokers()[0]['password'] == ''
    assert raw(other, 'SELECT password FROM repeaters') == sealed     # kept for the right key


def test_diagnostics_token_is_sealed(tmp_path):
    from app.config import config
    from app.diagnostics import DiagnosticsManager
    db = Database(tmp_path / 'r.db')
    db.attach_secret_box(SecretBox(KEY_A))
    diag = DiagnosticsManager(config, db)
    diag.save_upload_settings(token=TOKEN)
    assert json.loads(raw(db, "SELECT value FROM app_settings WHERE key='diagnostics_upload'"))[
        'token'].startswith(PREFIX)
    assert diag.get_upload_settings()['has_token'] is True
    assert diag.get_upload_settings(include_token=True)['token'] == TOKEN


def test_create_app_always_attaches_the_key(make_app, db):
    app = make_app()
    assert db.secrets.box is not None
    db.add_repeater(PK)
    db.set_repeater_password(PK, SENTINEL)
    assert raw(db, 'SELECT password FROM repeaters').startswith(PREFIX)
    with app.test_client() as c:
        body = c.get(f'/api/repeaters/{PK}').get_data(as_text=True)
    assert SENTINEL not in body and PREFIX not in body


def test_labels_are_distinct():
    assert LABEL_BROKER_PASSWORD != LABEL_REPEATER_PASSWORD


def test_no_owner_get_returns_a_stored_secret(make_app, device, db, caplog):
    """Stored secrets are write-only over the API, for the owner too."""
    import re
    from tests.test_auth_web import owner_client
    app = make_app(manager=device.dm, auth='on')
    db.add_repeater(PK)
    db.set_repeater_password(PK, SENTINEL)
    db.create_observer_broker('b1', 'mqtt.example', 1883, 'user', BROKER_PW)
    app.diagnostics.save_upload_settings(token=TOKEN)
    owner = owner_client(app)
    checked = 0
    for rule in app.url_map.iter_rules():
        if 'GET' not in rule.methods or rule.rule.startswith(('/static', '/i18n')):
            continue
        if '/repeaters/<public_key>/' in rule.rule and rule.rule.rsplit('/', 1)[-1] in (
                'status', 'telemetry', 'settings', 'regions', 'neighbours', 'clock'):
            continue                     # these ask the radio: answered by the fake, not the DB
        path = re.sub(r'<int:[a-z_]+>', '1', rule.rule)
        path = re.sub(r'<(pubkey|public_key)>', PK, path)
        if '<' in path:
            continue
        body = owner.get(path).get_data(as_text=True)
        checked += 1
        for secret in (SENTINEL, BROKER_PW, TOKEN):
            assert secret not in body, (rule.rule, secret)
    assert checked > 60
    for secret in (SENTINEL, BROKER_PW, TOKEN):
        assert secret not in caplog.text


def test_typed_value_with_the_prefix_is_still_sealed(tmp_path):
    db = Database(tmp_path / 'r.db')
    db.attach_secret_box(SecretBox(KEY_A))
    db.add_repeater(PK)
    db.set_repeater_password(PK, PREFIX + 'looks-sealed')
    assert db.get_repeater(PK)['password'] == PREFIX + 'looks-sealed'


def test_non_string_password_is_stored_as_text(tmp_path):
    db = Database(tmp_path / 'r.db')
    db.attach_secret_box(SecretBox(KEY_A))
    broker = db.create_observer_broker('b', 'h', 1883, 'u', 1234)
    assert db.get_observer_broker(broker)['password'] == '1234'


def test_a_failing_seal_pass_does_not_stop_startup(make_app, db, monkeypatch, caplog):
    def boom(*a, **k):
        raise RuntimeError('disk on fire')
    monkeypatch.setattr(Database, 'seal_stored_secrets', boom)
    make_app()
    assert 'Encrypting stored passwords failed' in caplog.text
