"""
Tests for keeping passwords out of the log and the console history.

Run: python -m pytest tests/test_redact.py -v
"""

import json
import logging

import pytest

from app.redact import (
    SecretLogFilter,
    command_for_history,
    install_library_log_filter,
    redact_command,
    redact_reply,
)


# ================================================================
# The two forms of a command
# ================================================================

@pytest.mark.parametrize('command, logged, stored', [
    # login <name> <password>
    ('login Hilltop s3cret', 'login Hilltop ***', 'login Hilltop'),
    ('login "Hill top RPT" s3cret', 'login "Hill top RPT" ***', 'login "Hill top RPT"'),
    ('login Hilltop pass with spaces', 'login Hilltop ***', 'login Hilltop'),
    ('LOGIN Hilltop s3cret', 'LOGIN Hilltop ***', 'LOGIN Hilltop'),
    ('  login   Hilltop   s3cret', '  login   Hilltop   ***', '  login   Hilltop'),
    # set <secret param> <value> on the companion
    ('set pin 123456', 'set pin ***', 'set pin'),
    ('set wifi.pwd hunter2', 'set wifi.pwd ***', 'set wifi.pwd'),
    # the companion's own CLI
    ('cli set wifi.pwd hunter2', 'cli set wifi.pwd ***', 'cli set wifi.pwd'),
    # a repeater's CLI
    ('cmd Hilltop password n3w', 'cmd Hilltop password ***', 'cmd Hilltop password'),
    ('cmd Hilltop set guest.password g', 'cmd Hilltop set guest.password ***',
     'cmd Hilltop set guest.password'),
    ('cmd Hilltop set bridge.secret abc', 'cmd Hilltop set bridge.secret ***',
     'cmd Hilltop set bridge.secret'),
    ('cmd Hilltop set prv.key 00ff', 'cmd Hilltop set prv.key ***', 'cmd Hilltop set prv.key'),
    # firmware commands as typed into a repeater's CLI box
    ('password n3w', 'password ***', 'password'),
    ('set guest.password g', 'set guest.password ***', 'set guest.password'),
])
def test_secret_is_masked_in_the_log_and_dropped_from_the_history(command, logged, stored):
    assert redact_command(command) == logged
    assert command_for_history(command) == stored


@pytest.mark.parametrize('command', [
    'infos',
    'login',
    'login Hilltop',
    'logout Hilltop',
    'set name MarWoj',
    'set tx 20',
    'set radio 869.618,62.5,8,8',
    'set ping 5',
    'set keepalive 30',
    'get guest.password',
    'cmd Hilltop get guest.password',
    'cmd Hilltop set name Hilltop 2',
    'cmd Hilltop reboot',
    'cli get wifi.pwd',
    'msg Kosu my password is long',
    'chan 0 login here tomorrow',
    '',
])
def test_commands_without_a_secret_are_left_alone(command):
    assert redact_command(command) == command
    assert command_for_history(command) == command


def test_history_form_never_carries_the_mask():
    """A recalled 'set pin ***' would set the PIN to three asterisks."""
    assert '***' not in command_for_history('set pin 123456')


@pytest.mark.parametrize('reply, cleaned', [
    ('password now: n3w', 'password now: ***'),
    ('Password now: n3w with spaces', 'Password now: ***'),
    ('OK\npassword now: n3w\ndone', 'OK\npassword now: ***\ndone'),
    ('OK - clock set: 12:00', 'OK - clock set: 12:00'),
    ('> 869.618,62.5,8,8', '> 869.618,62.5,8,8'),
])
def test_password_echoed_by_the_firmware_is_masked(reply, cleaned):
    assert redact_reply(reply) == cleaned


# ================================================================
# meshcore library DEBUG lines
# ================================================================

@pytest.mark.parametrize('message, cleaned', [
    ('Setting device PIN to: 123456', 'Setting device PIN to: ***'),
    ('Setting custom var wifi.pwd to hunter2', 'Setting custom var wifi.pwd to ***'),
    ('Setting custom var gps to 1', 'Setting custom var gps to 1'),
    ('Sending command to a1b2c3d4e5f6: password n3w', 'Sending command to a1b2c3d4e5f6: password ***'),
    ('Sending command to a1b2c3d4e5f6: get radio', 'Sending command to a1b2c3d4e5f6: get radio'),
    ('Sending cli command: set wifi.pwd hunter2', 'Sending cli command: set wifi.pwd ***'),
    ('Getting battery information', 'Getting battery information'),
])
def test_library_lines_are_cleaned(message, cleaned):
    assert SecretLogFilter.clean(message) == cleaned


def test_filter_is_applied_to_the_meshcore_logger(caplog):
    install_library_log_filter()
    install_library_log_filter()   # idempotent
    lib_logger = logging.getLogger('meshcore')
    assert sum(isinstance(f, SecretLogFilter) for f in lib_logger.filters) == 1

    with caplog.at_level(logging.DEBUG, logger='meshcore'):
        lib_logger.debug('Setting device PIN to: %s', '123456')

    assert '123456' not in caplog.text
    assert 'Setting device PIN to: ***' in caplog.text


# ================================================================
# Console history and transcript routes
# ================================================================

@pytest.fixture
def client(tmp_path, monkeypatch):
    pytest.importorskip('meshcore', reason='app.routes.api needs the meshcore lib')
    from flask import Flask

    from app.config import config
    from app.routes import api as api_module

    monkeypatch.setattr(config, 'MC_CONFIG_DIR', str(tmp_path))
    app = Flask(__name__)
    app.register_blueprint(api_module.api_bp)
    with app.test_client() as test_client:
        test_client.data_dir = tmp_path
        yield test_client


def stored_json(client, name):
    return json.loads((client.data_dir / name).read_text(encoding='utf-8'))


def test_history_is_stored_without_the_password(client):
    client.post('/api/console/history', json={'command': 'infos'})
    response = client.post('/api/console/history', json={'command': 'login Hilltop s3cret'})

    assert response.get_json()['commands'] == ['infos', 'login Hilltop']
    assert 's3cret' not in (client.data_dir / 'console_history.json').read_text(encoding='utf-8')


def test_existing_history_file_is_scrubbed_when_read(client):
    """Files written before this fix already hold passwords."""
    (client.data_dir / 'console_history.json').write_text(json.dumps({'commands': [
        'login Hilltop',
        'login Hilltop s3cret',
        'set pin 123456',
        'infos',
    ]}), encoding='utf-8')

    response = client.get('/api/console/history')

    assert response.get_json()['commands'] == ['login Hilltop', 'set pin', 'infos']
    assert stored_json(client, 'console_history.json') == {
        'commands': ['login Hilltop', 'set pin', 'infos']}


def test_transcript_masks_the_password_of_a_typed_command(client):
    client.post('/api/console/output', json={'type': 'command', 'text': 'login Hilltop s3cret'})
    client.post('/api/console/output', json={'type': 'response', 'text': 'login ok, password s3 kept'})

    texts = [e['text'] for e in client.get('/api/console/output').get_json()['entries']]

    assert texts == ['login Hilltop ***', 'login ok, password s3 kept']
    assert 's3cret' not in (client.data_dir / 'console_output_history.json').read_text(encoding='utf-8')


def test_existing_transcript_is_scrubbed_when_read(client):
    (client.data_dir / 'console_output_history.json').write_text(json.dumps({'entries': [
        {'ts': '2026-11-01T10:00:00', 'type': 'command', 'text': 'cmd Hilltop password n3w'},
        {'ts': '2026-11-01T10:00:01', 'type': 'response', 'text': 'password now: n3w'},
    ]}), encoding='utf-8')

    texts = [e['text'] for e in client.get('/api/console/output').get_json()['entries']]

    assert texts == ['cmd Hilltop password ***', 'password now: ***']
    assert 'n3w' not in (client.data_dir / 'console_output_history.json').read_text(encoding='utf-8')
    assert stored_json(client, 'console_output_history.json')['entries'][0]['text'] == \
        'cmd Hilltop password ***'


# ================================================================
# The raw frames the meshcore library logs at DEBUG
# ================================================================

KEY = 'e448c6c57203' + 'ab' * 26
TIMESTAMP = (1764000000).to_bytes(4, 'little')


def cli_frame(txt_type, text):
    return (bytes([0x02, txt_type, 0]) + TIMESTAMP
            + bytes.fromhex(KEY[:12]) + text.encode())


def raw_line(frame):
    """meshcore Commands.send()"""
    return f"Sending raw data: {frame.hex()}"


def old_raw_line(frame):
    """The same for a bytearray in older meshcore versions (2.3.19)"""
    return f"Sending raw data: {bytearray(frame)}"


def pkt_line(frame):
    """meshcore tcp_cx and serial_cx"""
    pkt = b'\x3c' + len(frame).to_bytes(2, 'little') + frame
    return f"sending pkt : {pkt}"


SECRET = "hunter2 'pw'"

SECRET_FRAMES = {
    'login': b'\x1a' + bytes.fromhex(KEY) + SECRET.encode(),
    'cli_data': cli_frame(1, f'password {SECRET}'),
    'cli_cmd': cli_frame(3, f'set wifi.pwd {SECRET}'),
    'device_cli': b'\x42' + f'set wifi.pwd {SECRET}'.encode(),
    'custom_var': b'\x29' + f'wifi_password:{SECRET}'.encode(),
    'channel_key': b'\x20\x03' + b'ch'.ljust(32, b'\x00') + SECRET.encode().ljust(16, b'!'),
    'private_key': b'\x18' + SECRET.encode(),
}


@pytest.mark.parametrize('line', [raw_line, old_raw_line, pkt_line])
@pytest.mark.parametrize('name', sorted(SECRET_FRAMES))
def test_secret_frames_are_masked(name, line):
    message = line(SECRET_FRAMES[name])
    cleaned = SecretLogFilter.clean(message)

    assert cleaned.endswith('***')
    assert cleaned.split(': ')[0] == message.split(': ')[0]
    assert 'hunter2' not in cleaned
    assert b'hunter2'.hex() not in cleaned


@pytest.mark.parametrize('line', [raw_line, pkt_line])
def test_pin_frame_is_masked(line):
    pin = (998877).to_bytes(4, 'little')
    cleaned = SecretLogFilter.clean(line(b'\x25' + pin))
    assert cleaned.endswith('25***')
    assert pin.hex() not in cleaned


def test_login_frame_keeps_the_contact_key():
    assert SecretLogFilter.clean(raw_line(SECRET_FRAMES['login'])) == \
        'Sending raw data: 1a' + KEY + '***'


@pytest.mark.parametrize('line', [raw_line, pkt_line])
@pytest.mark.parametrize('frame', [
    b'\x02\x00\x00' + TIMESTAMP + bytes.fromhex(KEY[:12]) + b'hello',  # plain message
    b'\x1a' + bytes.fromhex(KEY),                                      # blank login
    b'\x29gps:1',                                                      # harmless custom var
    b'\x16\x03',
    b'',
])
def test_other_frames_are_left_alone(frame, line):
    assert SecretLogFilter.clean(line(frame)) == line(frame)


@pytest.mark.parametrize('message', [
    'Sending raw data: <memory at 0x1a>',
    "sending pkt : b'unterminated",
])
def test_unknown_frame_format_is_hidden(message):
    assert SecretLogFilter.clean(message).endswith(': ***')


def test_login_frame_is_masked_on_the_way_to_the_log_ring():
    from app.log_handler import MemoryLogHandler
    install_library_log_filter()
    ring = MemoryLogHandler()
    lib_logger = logging.getLogger('meshcore')
    level = lib_logger.level
    lib_logger.addHandler(ring)
    lib_logger.setLevel(logging.DEBUG)
    try:
        lib_logger.debug(raw_line(SECRET_FRAMES['login']))
        lib_logger.debug(pkt_line(SECRET_FRAMES['login']))
    finally:
        lib_logger.removeHandler(ring)
        lib_logger.setLevel(level)
    messages = [entry['message'] for entry in ring.buffer]
    assert len(messages) == 2
    assert all(m.endswith('***') and 'hunter2' not in m for m in messages)


# ---------------------------------------------------------------- v3: R18 review M1, diagnostics

def _frame_line(data):
    """The line meshcore 2.3.19 Commands.send() logs (commands/base.py)."""
    return f"Sending raw data: {data.hex() if isinstance(data, bytes) else data}"


def test_login_frame_password_is_masked():
    frame = b'\x1a' + bytes.fromhex(KEY) + 'hunter2 pw'.encode()
    cleaned = SecretLogFilter.clean(_frame_line(frame))
    assert cleaned == 'Sending raw data: 1a' + KEY + '***'
    assert 'hunter2 pw'.encode().hex() not in cleaned


def test_blank_login_frame_is_left_alone():
    frame = b'\x1a' + bytes.fromhex(KEY)
    assert SecretLogFilter.clean(_frame_line(frame)) == _frame_line(frame)


@pytest.mark.parametrize('txt_type', [1, 3])
def test_cli_frame_text_is_masked_also_as_a_bytearray_repr(txt_type):
    frame = bytearray([0x02, txt_type, 0]) + (1764000000).to_bytes(4, 'little') \
        + bytes.fromhex(KEY[:12]) + b'password n3w'
    cleaned = SecretLogFilter.clean(_frame_line(frame))
    assert 'n3w' not in cleaned and cleaned.endswith('***')
    assert cleaned.startswith('Sending raw data: 02')


def test_plain_message_and_other_frames_are_left_alone():
    plain = b'\x02\x00\x00' + (1).to_bytes(4, 'little') + bytes.fromhex(KEY[:12]) + b'hello'
    assert SecretLogFilter.clean(_frame_line(plain)) == _frame_line(plain)
    assert SecretLogFilter.clean(_frame_line(b'\x16')) == _frame_line(b'\x16')
    assert SecretLogFilter.clean('Sending raw data: bytearray(b"x")') == \
        'Sending raw data: bytearray(b"x")'


def test_login_frame_through_the_logger_ring_and_diagnostics(caplog):
    from app.log_handler import MemoryLogHandler
    from app.redact import scrub_log_message
    install_library_log_filter()
    ring = MemoryLogHandler()
    lib_logger = logging.getLogger('meshcore')
    lib_logger.addHandler(ring)
    secret = 'RoomSecret-1'.encode().hex()
    try:
        with caplog.at_level(logging.DEBUG, logger='meshcore'):
            lib_logger.debug(_frame_line(b'\x1a' + bytes.fromhex(KEY) + b'RoomSecret-1'))
    finally:
        lib_logger.removeHandler(ring)
    assert secret not in caplog.text
    assert secret not in str(ring.get_entries() if hasattr(ring, 'get_entries') else
                             list(getattr(ring, 'buffer', getattr(ring, '_buffer', []))))
    line = _frame_line(b'\x1a' + bytes.fromhex(KEY) + b'RoomSecret-1')
    assert secret not in scrub_log_message(line)


@pytest.mark.parametrize('line', [raw_line, old_raw_line, pkt_line])
@pytest.mark.parametrize('name', sorted(SECRET_FRAMES))
def test_secret_frames_are_masked_in_a_diagnostics_capture(name, line):
    """scrub_log_message: whatever logger the line came from."""
    from app.redact import scrub_log_message
    scrubbed = scrub_log_message(line(SECRET_FRAMES[name]))
    assert 'hunter2' not in scrubbed and b'hunter2'.hex() not in scrubbed
    assert scrubbed.endswith('***')
