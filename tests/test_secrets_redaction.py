"""R14: secrets kept out of diagnostics captures, logs and responses, and the
diagnostics upload limited to allowed hosts (server-side request forgery)."""

import logging
import socket

import pytest

from app.diagnostics import check_upload_url
from app.redact import scrub_log_message


# ---------------------------------------------------------------- log scrubbing

def test_setup_code_is_masked_for_captures():
    assert scrub_log_message('    SETUP CODE: N2T2-J94K-FS8X-9RQC') == '    SETUP CODE: ***'


def test_library_secrets_are_masked_whatever_the_logger():
    assert scrub_log_message('Setting device PIN to: 123456') == 'Setting device PIN to: ***'
    assert '123456' not in scrub_log_message('Sending cli command: password 123456')


def test_capture_handler_scrubs(tmp_path, monkeypatch):
    from app.diagnostics import DiagnosticsManager

    class Cfg:
        MC_CONFIG_DIR = str(tmp_path)
        transport_type = 'tcp'

    class FakeDB:
        def __init__(self):
            self.store = {}

        def get_setting_json(self, key, default=None):
            return self.store.get(key, default)

        def set_setting_json(self, key, value):
            self.store[key] = value

    mgr = DiagnosticsManager(Cfg(), FakeDB())
    mgr.start()
    logging.getLogger('meshcore.child').warning('Setting device PIN to: 987654')
    logging.getLogger('app.auth.service').warning('    SETUP CODE: AAAA-BBBB-CCCC-DDDD')
    logging.getLogger('app.services').warning('capture-marker-123')
    mgr.stop()
    import zipfile
    capture = mgr.list_captures()[0]
    with zipfile.ZipFile(mgr.capture_path(capture['id'])) as z:
        text = ''.join(z.read(n).decode('utf-8', 'replace') for n in z.namelist())
    assert 'capture-marker-123' in text           # the tap is live
    assert '987654' not in text and 'AAAA-BBBB' not in text
    assert 'SETUP CODE: ***' in text


def test_remote_cli_dm_is_logged_redacted():
    import inspect
    from app import device_manager
    src = inspect.getsource(device_manager)
    assert 'remote CLI command from' in src
    assert '{redact_command(content)!r}' in src


# ---------------------------------------------------------------- upload URL policy

def resolver(*addresses):
    def resolve(host, port, proto=0):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (a, port)) for a in addresses]
    return resolve


PUBLIC = resolver('8.8.8.8')


@pytest.mark.parametrize('url,reason', [
    ('ftp://share.marwoj.net/x', 'https'),
    ('http://share.marwoj.net/api/upload', 'https'),
    ('https://user:pw@share.marwoj.net/api/upload', 'user name'),
    ('https://10.0.0.5/api/upload', 'not allowed'),
    ('https://evil.example/api/upload', 'not allowed'),
    ('https://share.marwoj.net:8443/api/upload', 'port'),
    ('', 'https'),
])
def test_refused_urls(url, reason):
    problem = check_upload_url(url, '', resolve=PUBLIC)
    assert problem and reason in problem


@pytest.mark.parametrize('address', ['10.1.2.3', '127.0.0.1', '169.254.169.254', '::1'])
def test_builtin_host_must_resolve_to_public_addresses(address):
    def resolve(host, port, proto=0):
        return [(socket.AF_INET6 if ':' in address else socket.AF_INET, 1, 6, '', (address, port))]
    assert 'non-public' in check_upload_url('https://share.marwoj.net/api/upload', '', resolve=resolve)


def test_builtin_host_with_public_addresses_is_fine():
    assert check_upload_url('https://share.marwoj.net/api/upload', '', resolve=PUBLIC) is None


def test_listed_hosts_may_be_private_and_plain_http():
    hosts = 'zipline.lan:3000, 192.168.1.20'
    assert check_upload_url('http://zipline.lan:3000/api/upload', hosts) is None
    assert check_upload_url('https://192.168.1.20/api/upload', hosts) is None
    assert 'port' in check_upload_url('http://zipline.lan:3001/api/upload', hosts)


def test_save_checks_statically_and_upload_checks_again(tmp_path, monkeypatch):
    from app.diagnostics import DiagnosticsManager

    class Cfg:
        MC_CONFIG_DIR = str(tmp_path)
        MC_DIAG_UPLOAD_HOSTS = ''
        transport_type = 'tcp'

    class FakeDB:
        def __init__(self):
            self.store = {'diagnostics_upload': {'url': 'https://internal.example/x', 'token': 't'}}

        def get_setting_json(self, key, default=None):
            return self.store.get(key, default)

        def set_setting_json(self, key, value):
            self.store[key] = value

    mgr = DiagnosticsManager(Cfg(), FakeDB())
    assert mgr.save_upload_settings(url='https://internal.example/x')['success'] is False
    mgr.start()
    mgr.stop()
    import requests
    posted = []
    monkeypatch.setattr(requests, 'post', lambda *a, **k: posted.append(a))
    result = mgr.upload(mgr.list_captures()[0]['id'])     # a 2.x URL already stored
    assert result['success'] is False and 'not allowed' in result['error']
    assert posted == []


def test_upload_refuses_redirects(tmp_path, monkeypatch):
    from app import diagnostics
    from app.diagnostics import DiagnosticsManager

    class Cfg:
        MC_CONFIG_DIR = str(tmp_path)
        MC_DIAG_UPLOAD_HOSTS = 'zip.example'
        transport_type = 'tcp'

    class FakeDB:
        store = {'diagnostics_upload': {'url': 'https://zip.example/api/upload', 'token': 't'}}

        def get_setting_json(self, key, default=None):
            return self.store.get(key, default)

        def set_setting_json(self, key, value):
            self.store[key] = value

    mgr = DiagnosticsManager(Cfg(), FakeDB())
    mgr.start()
    mgr.stop()
    seen = {}

    class Resp:
        status_code = 302
        text = ''

    def post(url, **kwargs):
        seen.update(kwargs)
        return Resp()
    import requests
    monkeypatch.setattr(requests, 'post', post)
    result = mgr.upload(mgr.list_captures()[0]['id'])
    assert seen['allow_redirects'] is False
    assert result['success'] is False and 'redirect' in result['error']
