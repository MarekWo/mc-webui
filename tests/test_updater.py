"""
Tests for the update webhook (scripts/updater/updater.py) and the server side
that calls it.

The webhook runs as root on the host and starts update scripts, so who may
talk to it matters: only the host itself and containers on its Docker
networks, and never a web page.

The webhook lives outside the app package. These tests need the scripts/
folder next to tests/; they are skipped where it is not there (the image has
no scripts/updater, so mount it: -v <repo>/scripts:/app/scripts:ro).

Run: python -m pytest tests/test_updater.py -v
"""

import importlib.util
import ipaddress
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import HTTPServer
from pathlib import Path

import pytest

UPDATER_PATH = Path(__file__).resolve().parent.parent / 'scripts' / 'updater' / 'updater.py'
UPDATE_SH_PATH = UPDATER_PATH.parent.parent / 'update.sh'

needs_updater = pytest.mark.skipif(
    not UPDATER_PATH.exists(), reason='scripts/updater/updater.py is not available here')


@pytest.fixture(scope='module')
def updater():
    spec = importlib.util.spec_from_file_location('mc_updater_under_test', UPDATER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# `ip -j -4 addr` on a host with the default bridge and one compose project
IP_ADDR_JSON = json.dumps([
    {'ifname': 'lo', 'addr_info': [{'family': 'inet', 'local': '127.0.0.1', 'prefixlen': 8}]},
    {'ifname': 'eth0', 'addr_info': [{'family': 'inet', 'local': '192.168.131.80', 'prefixlen': 24}]},
    {'ifname': 'docker0', 'addr_info': [{'family': 'inet', 'local': '172.17.0.1', 'prefixlen': 16}]},
    {'ifname': 'br-3f9a1c2b7d10', 'addr_info': [{'family': 'inet', 'local': '172.18.0.1', 'prefixlen': 16}]},
    {'ifname': 'veth12ab', 'addr_info': []},
])


# ================================================================
# Who is allowed in
# ================================================================

@needs_updater
class TestSourceFilter:
    @pytest.fixture
    def allowed(self, updater):
        own, nets = updater.parse_interfaces(IP_ADDR_JSON)
        return lambda address, extra=(): updater.source_is_allowed(address, own, nets + list(extra))

    def test_bridges_are_container_networks_and_the_lan_is_not(self, updater):
        own, nets = updater.parse_interfaces(IP_ADDR_JSON)

        assert sorted(str(n) for n in nets) == ['172.17.0.0/16', '172.18.0.0/16']
        assert ipaddress.ip_address('192.168.131.80') in own

    @pytest.mark.parametrize('address', [
        '127.0.0.1',          # the host, over loopback
        '172.17.0.2',         # a container on the default bridge
        '172.18.0.3',         # the mc-webui container on its compose network
        '192.168.131.80',     # the host talking to its own LAN address
        '::ffff:172.18.0.3',  # the same container seen through a dual-stack socket
    ])
    def test_host_and_its_containers_are_allowed(self, allowed, address):
        assert allowed(address) is True

    @pytest.mark.parametrize('address', [
        '192.168.131.15',     # another machine on the LAN
        '10.0.0.7',
        '203.0.113.9',        # the internet
        '172.19.0.2',         # a Docker-looking address with no bridge behind it
        'not-an-address',
        '',
    ])
    def test_everyone_else_is_refused(self, allowed, address):
        assert allowed(address) is False

    def test_ordinary_lan_bridge_is_not_taken_for_a_container_network(self, updater):
        """Hosts that bridge their LAN port (br-lan, br0, br-ex) would otherwise
        put the whole LAN on the allow-list."""
        ip_json = json.dumps([
            {'ifname': 'br-lan', 'addr_info': [
                {'family': 'inet', 'local': '192.168.1.10', 'prefixlen': 24}]},
            {'ifname': 'br0', 'addr_info': [
                {'family': 'inet', 'local': '10.0.0.10', 'prefixlen': 24}]},
            {'ifname': 'docker0', 'addr_info': [
                {'family': 'inet', 'local': '172.17.0.1', 'prefixlen': 16}]},
        ])
        own, nets = updater.parse_interfaces(ip_json)

        assert [str(n) for n in nets] == ['172.17.0.0/16']
        assert updater.source_is_allowed('192.168.1.77', own, nets) is False
        assert updater.source_is_allowed('10.0.0.77', own, nets) is False
        assert updater.source_is_allowed('192.168.1.10', own, nets) is True   # the host itself

    def test_extra_networks_can_be_allowed_by_the_operator(self, updater, allowed):
        extra = updater.parse_extra_nets('10.88.0.0/16, nonsense ,')

        assert [str(n) for n in extra] == ['10.88.0.0/16']
        assert allowed('10.88.0.5', extra) is True
        assert allowed('10.89.0.5', extra) is False

    def test_bridge_created_after_startup_is_picked_up(self, updater):
        """A compose project started later has a bridge the service has not
        seen; the first refusal re-reads the interfaces."""
        access = updater.AccessList()
        access.REFRESH_SECONDS = 0
        before = json.dumps(json.loads(IP_ADDR_JSON)[:3])     # no br-… yet
        outputs = [before, IP_ADDR_JSON]
        access.read_interfaces = lambda: outputs.pop(0) if len(outputs) > 1 else outputs[0]

        assert access.allows('172.17.0.2') is True
        assert access.allows('172.18.0.3') is True
        assert access.allows('192.168.131.15') is False

    def test_unreadable_interfaces_do_not_lock_the_container_out(self, updater):
        access = updater.AccessList()
        access.read_interfaces = lambda: None

        assert access.allows('172.18.0.3') is True       # default Docker pool
        assert access.allows('192.168.131.15') is False


# ================================================================
# The HTTP surface
# ================================================================

class Reply:
    def __init__(self, status, headers, body):
        self.status = status
        self.headers = headers
        self.json = json.loads(body) if body else None


TOKEN = 'a' * 64
AUTH = {'Authorization': 'Bearer ' + TOKEN}


@pytest.fixture
def webhook(updater, monkeypatch, tmp_path):
    """The real handler on a loopback port, with the update itself stubbed out
    and a token file in place (3.0)."""
    token_file = tmp_path / 'updater.token'
    token_file.write_text(TOKEN + '\n')
    monkeypatch.setattr(updater, 'TOKEN_FILE', str(token_file))
    started = []
    monkeypatch.setattr(updater, 'resolve_update_script', lambda: ('source', str(UPDATER_PATH)))
    monkeypatch.setattr(updater, 'run_update', lambda mode, script: started.append(mode))
    monkeypatch.setattr(updater, 'update_in_progress', False)
    access = updater.AccessList()
    access.read_interfaces = lambda: IP_ADDR_JSON
    monkeypatch.setattr(updater, 'access_list', access)

    server = HTTPServer(('127.0.0.1', 0), updater.UpdateHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_address[1]}'

    def call(method, path, headers=None):
        request = urllib.request.Request(base + path, method=method, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return Reply(response.status, response.headers, response.read())
        except urllib.error.HTTPError as e:
            body = e.read()
            return Reply(e.code, e.headers, body if body.startswith(b'{') else b'')

    call.started = started
    call.updater = updater
    call.token_file = token_file
    yield call
    server.shutdown()
    server.server_close()


@needs_updater
class TestWebhook:
    def test_health_reports_the_updater_version(self, webhook):
        reply = webhook('GET', '/health')

        assert reply.status == 200
        assert reply.json['updater_version'] == webhook.updater.UPDATER_VERSION

    def test_health_without_the_token_says_little(self, webhook):
        reply = webhook('GET', '/health')
        assert reply.json['authorized'] is False and reply.json['token_configured'] is True
        assert 'mcwebui_dir' not in reply.json and 'last_update_result' not in reply.json
        full = webhook('GET', '/health', AUTH).json
        assert full['authorized'] is True and 'mcwebui_dir' in full

    def test_status_needs_the_token(self, webhook):
        assert webhook('GET', '/status').status == 401
        assert webhook('GET', '/status', AUTH).status == 200

    def test_update_from_the_server_is_started(self, webhook):
        reply = webhook('POST', '/update', {'X-MC-Updater': '1', **AUTH})

        assert reply.status == 200
        assert reply.json['success'] is True
        assert webhook.started == ['source']

    def test_update_without_the_header_is_refused(self, webhook, capsys):
        """A body-less POST is what a web page can send to another origin
        without asking; it used to be enough to start an update as root."""
        reply = webhook('POST', '/update')

        assert reply.status == 403
        assert webhook.started == []
        assert 'missing X-MC-Updater header' in capsys.readouterr().out

    def test_update_sent_by_a_web_page_is_refused(self, webhook, capsys):
        reply = webhook('POST', '/update',
                        {'X-MC-Updater': '1', 'Origin': 'https://evil.example'})

        assert reply.status == 403
        assert webhook.started == []
        assert 'https://evil.example' in capsys.readouterr().out

    def test_no_cors_headers_are_sent(self, webhook):
        for reply in (webhook('GET', '/health'), webhook('POST', '/update', {'X-MC-Updater': '1'})):
            assert reply.headers.get('Access-Control-Allow-Origin') is None

    def test_preflight_is_not_answered(self, webhook):
        reply = webhook('OPTIONS', '/update', {
            'Origin': 'https://evil.example',
            'Access-Control-Request-Method': 'POST',
            'Access-Control-Request-Headers': 'x-mc-updater',
        })

        assert reply.status >= 400
        assert reply.headers.get('Access-Control-Allow-Origin') is None
        assert reply.headers.get('Access-Control-Allow-Headers') is None

    @pytest.mark.parametrize('method, path', [('GET', '/health'), ('GET', '/status'),
                                              ('POST', '/update')])
    def test_request_from_outside_is_refused_and_logged_with_its_address(
            self, webhook, monkeypatch, capsys, method, path):
        # The test can only connect from loopback, so the access list is told
        # to treat that as an outside address.
        monkeypatch.setattr(webhook.updater.access_list, 'allows',
                            lambda address: False)

        reply = webhook(method, path, {'X-MC-Updater': '1'})

        assert reply.status == 403
        assert webhook.started == []
        log = capsys.readouterr().out
        assert '[ACCESS] Refused' in log
        assert 'from 127.0.0.1' in log          # the refused peer, as connected
        assert 'UPDATER_ALLOW_NETS' in log

    def test_update_needs_the_token(self, webhook, capsys):
        assert webhook('POST', '/update', {'X-MC-Updater': '1'}).status == 401
        bad = webhook('POST', '/update', {'X-MC-Updater': '1', 'Authorization': 'Bearer ' + 'b' * 64})
        assert bad.status == 401
        assert webhook('POST', '/update?token=' + TOKEN, {'X-MC-Updater': '1'}).status == 401
        assert webhook.started == []
        assert TOKEN not in capsys.readouterr().out          # never logged

    def test_no_token_file_fails_closed(self, webhook):
        webhook.token_file.unlink()
        reply = webhook('POST', '/update', {'X-MC-Updater': '1', **AUTH})
        assert reply.status == 503 and reply.json == {'error': 'updater_token_missing'}

    def test_short_token_counts_as_missing(self, webhook):
        webhook.token_file.write_text('short')
        assert webhook('POST', '/update', {'X-MC-Updater': '1', **AUTH}).status == 503

    def test_rotated_token_works_without_a_restart(self, webhook):
        webhook.token_file.write_text('c' * 64)
        assert webhook('POST', '/update', {'X-MC-Updater': '1', **AUTH}).status == 401
        assert webhook('POST', '/update', {'X-MC-Updater': '1',
                                           'Authorization': 'Bearer ' + 'c' * 64}).status == 200

    def test_symlinked_token_file_is_not_followed(self, webhook, tmp_path):
        if not hasattr(os, 'O_NOFOLLOW'):
            pytest.skip('no O_NOFOLLOW here')
        real = tmp_path / 'real.token'
        real.write_text(TOKEN)
        webhook.token_file.unlink()
        try:
            webhook.token_file.symlink_to(real)
        except OSError:
            pytest.skip('cannot create symlinks here')
        assert webhook('POST', '/update', {'X-MC-Updater': '1', **AUTH}).status == 503


# ================================================================
# update.sh and the file agree on how the version is written
# ================================================================

@needs_updater
def test_update_sh_can_read_the_version_from_the_file(updater):
    """update.sh greps UPDATER_VERSION out of updater.py to decide whether the
    running service is stale. A reformatted assignment would silently stop
    the restart."""
    import re

    lines = [line for line in UPDATER_PATH.read_text(encoding='utf-8').splitlines()
             if re.match(r'^UPDATER_VERSION *= *[0-9]+', line)]

    assert len(lines) == 1
    assert int(re.search(r'[0-9]+', lines[0].split('=', 1)[1]).group()) == updater.UPDATER_VERSION
    assert "'^UPDATER_VERSION *= *[0-9]+'" in UPDATE_SH_PATH.read_text(encoding='utf-8')


# ================================================================
# The webhook is not restarted under a running update
# ================================================================

RESTART_SH_PATH = UPDATER_PATH.parent / 'restart-when-idle.sh'
needs_flock = pytest.mark.skipif(
    not RESTART_SH_PATH.exists() or not shutil.which('flock') or not shutil.which('bash'),
    reason='needs scripts/updater, bash and flock')


@pytest.fixture
def restart_script(tmp_path):
    """Start restart-when-idle.sh with a systemctl that only records the call."""
    bin_dir = tmp_path / 'bin'
    bin_dir.mkdir()
    calls = tmp_path / 'calls'
    # A link to sh, not a script of our own: /tmp may be mounted noexec. Called
    # as `systemctl restart <service>` it runs the file "restart" in the cwd.
    (bin_dir / 'systemctl').symlink_to(shutil.which('sh'))
    (tmp_path / 'restart').write_text(f'echo "restart $@" >> {calls}\nexit ${{FAKE_RC:-0}}\n')
    repo = tmp_path / 'mc-webui'
    repo.mkdir()
    env = {**os.environ, 'PATH': f"{bin_dir}:{os.environ['PATH']}"}
    started = []

    def start(**extra):
        proc = subprocess.Popen(
            ['bash', str(RESTART_SH_PATH), str(repo), 'mc-webui-updater', '0.2'],
            env={**env, **extra}, cwd=tmp_path)
        started.append(proc)
        return proc

    start.repo = repo
    start.calls = lambda: calls.read_text().splitlines() if calls.exists() else []
    yield start
    for proc in started:
        proc.kill()
        proc.wait()


@needs_flock
def test_restart_happens_when_no_update_runs(restart_script):
    assert restart_script().wait(timeout=10) == 0
    assert restart_script.calls() == ['restart mc-webui-updater']


@needs_flock
def test_restart_waits_for_a_running_update(restart_script):
    # the way update.sh holds its lock: on the directory itself
    update = subprocess.Popen(
        ['flock', str(restart_script.repo), 'sh', '-c', 'echo locked; sleep 2'],
        stdout=subprocess.PIPE)
    with update:
        assert update.stdout.readline().strip() == b'locked'
        proc = restart_script()
        time.sleep(1)
        assert restart_script.calls() == [] and proc.poll() is None

        assert update.wait(timeout=10) == 0
    assert proc.wait(timeout=10) == 0
    assert restart_script.calls() == ['restart mc-webui-updater']


@needs_flock
def test_failed_restart_is_not_repeated(restart_script):
    assert restart_script(FAKE_RC='1').wait(timeout=10) == 1
    assert len(restart_script.calls()) == 1


@needs_updater
def test_update_sh_locks_before_it_changes_anything():
    text = UPDATE_SH_PATH.read_text(encoding='utf-8')
    assert text.index('flock -n 9') < text.index('http.version=HTTP/1.1 pull')
    assert 'restart-when-idle.sh' in text and '--on-active' not in text


# ================================================================
# The server side
# ================================================================

class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


@pytest.fixture
def server(monkeypatch, tmp_path):
    pytest.importorskip('meshcore', reason='app.routes.api needs the meshcore lib')
    from flask import Flask

    from app.routes import api as api_module

    token_file = tmp_path / 'updater.token'
    token_file.write_text(TOKEN)
    monkeypatch.setenv('MC_UPDATER_TOKEN_FILE', str(token_file))
    calls = []
    health = {'status': 'ok', 'mode': 'image', 'updater_version': 3, 'authorized': True}

    def fake_get(url, timeout=None, **kwargs):
        calls.append(('GET', url, kwargs.get('headers') or {}))
        return FakeResponse(health)

    def fake_post(url, timeout=None, **kwargs):
        calls.append(('POST', url, kwargs.get('headers') or {}))
        return FakeResponse({'success': True, 'mode': 'image'})

    monkeypatch.setattr(api_module.requests, 'get', fake_get)
    monkeypatch.setattr(api_module.requests, 'post', fake_post)
    app = Flask(__name__)
    app.register_blueprint(api_module.api_bp)
    with app.test_client() as client:
        client.calls = calls
        client.health = health
        client.token_file = token_file
        yield client


def test_server_sends_the_header_the_updater_asks_for(server):
    response = server.post('/api/updater/trigger')

    assert response.get_json()['success'] is True
    posts = [(url, headers) for method, url, headers in server.calls if method == 'POST']
    assert len(posts) == 1
    assert posts[0][0].endswith(':5050/update')
    assert posts[0][1].get('X-MC-Updater') == '1'
    assert posts[0][1].get('Authorization') == 'Bearer ' + TOKEN
    # The probe that finds the updater carries no token (a candidate name may
    # resolve somewhere else); every call after it does.
    assert 'Authorization' not in server.calls[0][2]
    assert all(h.get('Authorization') == 'Bearer ' + TOKEN for _, _, h in server.calls[1:])


@pytest.mark.parametrize('change,state', [
    (lambda s: s.health.update(updater_version=2), 'outdated'),
    (lambda s: s.health.update(authorized=False), 'rejected'),
    (lambda s: s.token_file.unlink(), 'no_token'),
])
def test_server_refuses_an_updater_it_cannot_authenticate_with(server, change, state):
    change(server)
    status = server.get('/api/updater/status').get_json()
    assert status['auth'] == state and status['reinstall_required'] is True
    response = server.post('/api/updater/trigger')
    assert response.status_code == 409 and response.get_json()['reinstall_required'] is True
    assert [c for c in server.calls if c[0] == 'POST'] == []


@needs_updater
def test_server_and_updater_agree_on_the_header(updater):
    from app.routes import api as api_module

    assert list(api_module.UPDATER_HEADERS) == [updater.REQUEST_HEADER]
    assert api_module.MIN_UPDATER_VERSION == updater.UPDATER_VERSION


def test_install_sh_writes_the_token_file():
    text = (UPDATER_PATH.parent / 'install.sh').read_text(encoding='utf-8')
    assert 'Environment="UPDATER_TOKEN_FILE=' in text
    assert 'UPDATER_TOKEN=' not in text.replace('UPDATER_TOKEN_FILE=', '')
    assert 'O_EXCL' in text and 'O_NOFOLLOW' in text and '--rotate-token' in text
    assert 'curl -s -H @' in text           # the token stays off the command line


def test_install_sh_token_helper_runs(tmp_path):
    """The token writer embedded in install.sh, run as it would be."""
    import re
    import subprocess
    import sys
    text = (UPDATER_PATH.parent / 'install.sh').read_text(encoding='utf-8')
    code = re.search(r"<<'PYEOF'[^\n]*\n(.*?)\nPYEOF", text, re.S).group(1)
    subprocess.run([sys.executable, '-c', code, str(tmp_path)], check=True)
    token = (tmp_path / 'updater.token').read_text().strip()
    assert len(token) == 64 and set(token) <= set('0123456789abcdef')
    if os.name != 'nt':
        assert (tmp_path / 'updater.token').stat().st_mode & 0o777 == 0o600


def test_current_updater_is_not_reported_as_outdated(server):
    assert server.get('/api/updater/status').get_json()['updater_outdated'] is False


def test_updater_without_a_version_is_reported_as_outdated(server):
    """What the update dialog uses to tell a Docker Hub install to run the
    installer again."""
    del server.health['updater_version']

    data = server.get('/api/updater/status').get_json()

    assert data['available'] is True
    assert data['updater_outdated'] is True
    assert data['mode'] == 'image'
