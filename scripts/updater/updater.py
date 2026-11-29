#!/usr/bin/env python3
"""
mc-webui Update Webhook Server

A simple HTTP server that listens for update requests and executes
the update script. Designed to run as a systemd service on the host.

Two kinds of installation are supported, told apart at request time:
- source - a git checkout: runs scripts/update.sh (git pull + rebuild)
- image  - a bare docker-compose.yml using the published Docker Hub image:
           runs update-image.sh (docker compose pull + up -d)

Security:
- Listens on all interfaces: the mc-webui container reaches this over the
  Docker bridge, so binding to loopback would put it out of reach. Binding
  to the bridge address would not help either - Linux accepts a packet for
  that address on any interface
- Instead every request is checked by where it comes from: this host itself,
  or a container on one of its Docker bridge networks. Anything else (the
  LAN, the internet) is refused and logged with its address. Unusual setups
  can add networks with UPDATER_ALLOW_NETS (comma-separated CIDRs)
- mc-webui 3.0 has its own login, and its Update button is owner-only
- Every request except a bare /health needs the token from UPDATER_TOKEN_FILE
  (Authorization: Bearer). install.sh generates it into the mc-webui data
  directory (<data>/server/updater.token), where the container reads it. With
  no token file the service refuses every update (fails closed)
- POST /update also needs the X-MC-Updater header, which the mc-webui server
  sends, and is refused when it carries an Origin header. A web page cannot
  send that header to another origin, so a page open in a browser on this
  host cannot start an update behind the user's back. No CORS headers are
  sent for the same reason: nothing in a browser talks to this port
- The 2.x UPDATER_TOKEN variable and the ?token= query parameter are gone: a
  query string lands in the request log

Endpoints:
- GET  /health  - Check if webhook is running
- POST /update  - Trigger update (returns immediately, runs in background)
- GET  /status  - Check if update is in progress
"""

import hmac
import os
import re
import sys
import json
import ipaddress
import subprocess
import threading
import time
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse

# Configuration
HOST = '0.0.0.0'  # Listen on all interfaces (Docker needs this)
PORT = 5050
MCWEBUI_DIR = os.environ.get('MCWEBUI_DIR', os.path.expanduser('~/mc-webui'))
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
SOURCE_UPDATE_SCRIPT = os.path.join(MCWEBUI_DIR, 'scripts', 'update.sh')
IMAGE_UPDATE_SCRIPT = os.path.join(SCRIPT_DIR, 'update-image.sh')
# The shared secret (3.0): a file written by install.sh, re-read on every
# request so a rotated token takes effect without a restart.
TOKEN_FILE = os.environ.get('UPDATER_TOKEN_FILE', '')
MIN_TOKEN_LENGTH = 32

# Reported by /health. Bump it when the behaviour of this file changes in a
# way the server or update.sh needs to know about: the web UI uses its absence
# to spot an updater that predates the access checks, and update.sh compares
# it with the file on disk to see whether the running service is stale.
UPDATER_VERSION = 3

# Header the mc-webui server sends with POST /update. Its value is not a
# secret; what matters is that a browser cannot attach a custom header to a
# cross-origin request without asking first, and that question (the CORS
# preflight) is never answered here.
REQUEST_HEADER = 'X-MC-Updater'

# Interfaces whose networks hold containers: the default Docker bridge, the
# per-project bridges (br-<12 hex digits>), and the Podman equivalents. The
# pattern is deliberately narrow: an ordinary LAN bridge is often called
# br-lan or br0, and matching it would let the whole LAN in.
CONTAINER_BRIDGE_RE = re.compile(r'^(docker\d+|br-[0-9a-f]{12}|podman\d+|cni-podman\d+)$')

# Used only when the interfaces cannot be read: the range Docker allocates
# its bridge networks from by default.
FALLBACK_NETS = ('172.16.0.0/12',)

# Global state
update_in_progress = False
last_update_result = None
last_update_time = None


def detect_mode():
    """Decide how this installation updates itself.

    Resolved per request rather than cached at startup, so cloning the
    repository into what was an image-only installation flips the mode
    without anyone remembering to restart this service.

    Returns 'source', 'image', or 'unknown'.
    """
    if (os.path.isdir(os.path.join(MCWEBUI_DIR, '.git'))
            and os.path.exists(SOURCE_UPDATE_SCRIPT)):
        return 'source'

    for name in ('docker-compose.yml', 'docker-compose.yaml'):
        if os.path.exists(os.path.join(MCWEBUI_DIR, name)):
            return 'image'

    return 'unknown'


# ================================================================
# Who may talk to this service
# ================================================================

def parse_interfaces(ip_json):
    """Split `ip -j -4 addr` output into (own addresses, container networks).

    own addresses: every IPv4 address of this host - a connection from one of
    them was made on this machine.
    container networks: the subnets of the bridge interfaces.
    """
    own, nets = set(), []
    for iface in json.loads(ip_json or '[]'):
        name = iface.get('ifname', '')
        for info in iface.get('addr_info', []):
            if info.get('family') != 'inet' or not info.get('local'):
                continue
            try:
                own.add(ipaddress.ip_address(info['local']))
                if CONTAINER_BRIDGE_RE.match(name):
                    nets.append(ipaddress.ip_network(
                        f"{info['local']}/{info.get('prefixlen', 32)}", strict=False))
            except ValueError:
                continue
    return own, nets


def parse_extra_nets(raw):
    """Parse UPDATER_ALLOW_NETS, skipping (and reporting) bad entries."""
    nets = []
    for chunk in (raw or '').split(','):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            nets.append(ipaddress.ip_network(chunk, strict=False))
        except ValueError:
            print(f"[ACCESS] UPDATER_ALLOW_NETS: ignoring unparseable entry {chunk!r}")
    return nets


def source_is_allowed(address, own, nets):
    """True when `address` is this host or sits in an allowed network."""
    try:
        ip = ipaddress.ip_address((address or '').split('%')[0])
    except ValueError:
        return False
    if getattr(ip, 'ipv4_mapped', None):
        ip = ip.ipv4_mapped
    return ip.is_loopback or ip in own or any(ip in net for net in nets)


class AccessList:
    """The addresses allowed in, re-read from the interfaces when needed.

    A compose project started after this service gets a bridge that did not
    exist at startup, so an address that is refused triggers one fresh read
    (at most every REFRESH_SECONDS) before the refusal stands.
    """

    REFRESH_SECONDS = 5

    def __init__(self):
        self.own = set()
        self.nets = []
        self.extra = parse_extra_nets(os.environ.get('UPDATER_ALLOW_NETS', ''))
        self._read_at = 0.0
        self._lock = threading.Lock()

    def read_interfaces(self):
        """Return `ip -j -4 addr` output, or None when it cannot be had."""
        try:
            return subprocess.run(
                ['ip', '-j', '-4', 'addr'], capture_output=True, text=True, timeout=5,
                check=True
            ).stdout
        except Exception as e:
            print(f"[ACCESS] Could not read network interfaces: {e}")
            return None

    def refresh(self):
        with self._lock:
            self._read_at = time.time()
            raw = self.read_interfaces()
            if raw is None:
                # Not knowing the bridges must not lock the web UI out of
                # updating; fall back to the default Docker address pool.
                self.own = set()
                self.nets = [ipaddress.ip_network(n) for n in FALLBACK_NETS]
                return
            try:
                self.own, self.nets = parse_interfaces(raw)
            except Exception as e:
                print(f"[ACCESS] Could not parse network interfaces: {e}")

    def allows(self, address):
        if not self._read_at:
            self.refresh()
        if source_is_allowed(address, self.own, self.nets + self.extra):
            return True
        if time.time() - self._read_at >= self.REFRESH_SECONDS:
            self.refresh()
            return source_is_allowed(address, self.own, self.nets + self.extra)
        return False

    def describe(self):
        nets = ', '.join(str(n) for n in self.nets + self.extra) or '(none)'
        return f"this host, and containers in {nets}"


access_list = AccessList()


def read_token():
    """The configured token, or '' when there is none usable."""
    if not TOKEN_FILE:
        return ''
    try:
        fd = os.open(TOKEN_FILE, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    except OSError:
        return ''
    try:
        data = os.read(fd, 257)
    finally:
        os.close(fd)
    if len(data) > 256:
        return ''
    token = data.decode('utf-8', 'replace').strip()
    return token if len(token) >= MIN_TOKEN_LENGTH else ''


def resolve_update_script():
    """Return (mode, script_path); script_path is None when there is none."""
    mode = detect_mode()
    if mode == 'source':
        return mode, SOURCE_UPDATE_SCRIPT
    if mode == 'image':
        return mode, IMAGE_UPDATE_SCRIPT
    return mode, None


class UpdateHandler(BaseHTTPRequestHandler):
    """HTTP request handler for update webhook."""

    def log_message(self, format, *args):
        """Override to use custom logging format. Query strings are dropped:
        nothing secret belongs there, and if a client puts it there anyway
        it must not land in journalctl."""
        line = re.sub(r'\?\S*', '', str(args[0]), count=1) if args else ''
        print(f"[{self.log_date_time_string()}] {line}")

    def send_json(self, data, status=200):
        """Send JSON response."""
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def check_source(self):
        """Refuse (and log) a request that does not come from this host or
        one of its containers. Returns True when the request may go on."""
        address = self.client_address[0]
        if access_list.allows(address):
            return True
        # One clear line: this is what someone reads in journalctl when the
        # Update button stops working after a network change.
        print(f"[ACCESS] Refused {self.command} {urlparse(self.path).path} from {address}: "
              f"not this host or one of its Docker networks. Allowed: "
              f"{access_list.describe()}. Add a network with "
              f"UPDATER_ALLOW_NETS=<cidr> in the service file if this address "
              f"is your mc-webui container.")
        self.send_json({'error': 'Forbidden'}, 403)
        return False

    def check_request_header(self):
        """Refuse (and log) an update request a browser could have forged."""
        address = self.client_address[0]
        if self.headers.get('Origin'):
            print(f"[ACCESS] Refused {self.command} {urlparse(self.path).path} from {address}: "
                  f"sent by a web page (Origin: {self.headers.get('Origin', '')[:100]!r})")
            self.send_json({'error': 'Forbidden'}, 403)
            return False
        if not self.headers.get(REQUEST_HEADER):
            print(f"[ACCESS] Refused {self.command} {urlparse(self.path).path} from {address}: "
                  f"missing {REQUEST_HEADER} header. An mc-webui older than this "
                  f"updater does not send it - update mc-webui by hand once.")
            self.send_json({
                'error': f'Missing {REQUEST_HEADER} header (mc-webui is older than '
                         'this updater; update it by hand once)'
            }, 403)
            return False
        return True

    def authorized(self):
        """True when the request carries the configured token."""
        expected = read_token()
        if not expected:
            return False
        header = self.headers.get('Authorization', '')
        if not header.startswith('Bearer '):
            return False
        return hmac.compare_digest(header[7:].strip().encode(), expected.encode())

    def require_token(self):
        """Refuse (and log, never the value) a request without the token."""
        if not read_token():
            print(f"[ACCESS] Refused {self.command} {urlparse(self.path).path}: no token "
                  f"configured (UPDATER_TOKEN_FILE={TOKEN_FILE or 'unset'}). Re-run "
                  f"scripts/updater/install.sh.")
            self.send_json({'error': 'updater_token_missing'}, 503)
            return False
        if not self.authorized():
            print(f"[ACCESS] Refused {self.command} {urlparse(self.path).path} from "
                  f"{self.client_address[0]}: bad or missing token")
            self.send_json({'error': 'Unauthorized'}, 401)
            return False
        return True

    def do_GET(self):
        """Handle GET requests."""
        if not self.check_source():
            return
        parsed = urlparse(self.path)
        path = parsed.path

        if path == '/health':
            self.handle_health()
        elif path == '/status':
            if self.require_token():
                self.handle_status()
        else:
            self.send_json({'error': 'Not found'}, 404)

    def do_POST(self):
        """Handle POST requests."""
        if not self.check_source() or not self.check_request_header():
            return
        parsed = urlparse(self.path)
        path = parsed.path

        if path == '/update':
            self.handle_update()
        else:
            self.send_json({'error': 'Not found'}, 404)

    def handle_health(self):
        """Health check endpoint: liveness for anyone allowed to connect,
        the details only with the token."""
        authorized = self.authorized()
        basic = {
            'status': 'ok',
            'service': 'mc-webui-updater',
            'updater_version': UPDATER_VERSION,
            'token_configured': bool(read_token()),
            'authorized': authorized,
        }
        if not authorized:
            self.send_json(basic)
            return
        mode, script = resolve_update_script()
        self.send_json({
            **basic,
            'update_in_progress': update_in_progress,
            'mcwebui_dir': MCWEBUI_DIR,
            'mode': mode,
            'update_script': script,
            'update_script_present': bool(script and os.path.exists(script)),
            # Carried here as well so the web UI can read the outcome of the
            # run it just triggered without a second round trip.
            'last_update_result': last_update_result,
            'last_update_time': last_update_time
        })

    def handle_status(self):
        """Get update status."""
        self.send_json({
            'update_in_progress': update_in_progress,
            'last_update_result': last_update_result,
            'last_update_time': last_update_time
        })

    def handle_update(self):
        """Trigger update."""
        global update_in_progress

        if not self.require_token():
            return

        if update_in_progress:
            self.send_json({
                'success': False,
                'error': 'Update already in progress'
            }, 409)
            return

        mode, script = resolve_update_script()

        if mode == 'unknown':
            self.send_json({
                'success': False,
                'error': (f'No mc-webui installation found in {MCWEBUI_DIR}: '
                          'neither a git checkout nor a docker-compose.yml.')
            }, 500)
            return

        if not script or not os.path.exists(script):
            self.send_json({
                'success': False,
                'error': f'Update script not found: {script}'
            }, 500)
            return

        # Start update in background thread
        update_in_progress = True
        thread = threading.Thread(
            target=run_update, args=(mode, script), daemon=True
        )
        thread.start()

        self.send_json({
            'success': True,
            'mode': mode,
            'message': 'Update started',
            'note': 'Server will restart. Poll /health to detect completion.'
        })


def parse_result_marker(stdout):
    """Read the MC_UPDATE_RESULT=... line the update scripts print last.

    It separates "something new was installed" from "the remote had nothing
    newer". Without it the web UI can only watch for the version to change,
    and then sits through its whole timeout whenever there was legitimately
    nothing to change - which is the normal case while a pushed commit is
    still being built into an image. None means a script older than the
    marker, and the caller should fall back to watching the version.
    """
    for line in reversed((stdout or '').strip().splitlines()):
        line = line.strip()
        if line.startswith('MC_UPDATE_RESULT='):
            return line.split('=', 1)[1].strip()
    return None


def run_update(mode, script):
    """Run update script in background."""
    global update_in_progress, last_update_result, last_update_time

    try:
        print(f"[UPDATE] Starting {mode} update from {script}")

        # Run the update script
        result = subprocess.run(
            ['/bin/bash', script],
            cwd=MCWEBUI_DIR,
            capture_output=True,
            text=True,
            timeout=300  # 5 minute timeout
        )

        marker = parse_result_marker(result.stdout)
        last_update_result = {
            'success': result.returncode == 0,
            'mode': mode,
            'changed': None if marker is None else marker == 'updated',
            'returncode': result.returncode,
            'stdout': result.stdout[-2000:] if result.stdout else '',  # Last 2000 chars
            'stderr': result.stderr[-500:] if result.stderr else ''
        }
        last_update_time = time.strftime('%Y-%m-%d %H:%M:%S')

        if result.returncode == 0:
            print(f"[UPDATE] Update completed successfully")
        else:
            print(f"[UPDATE] Update failed with code {result.returncode}")
            print(f"[UPDATE] stderr: {result.stderr}")

    except subprocess.TimeoutExpired:
        last_update_result = {
            'success': False,
            'mode': mode,
            'error': 'Update timed out after 5 minutes'
        }
        last_update_time = time.strftime('%Y-%m-%d %H:%M:%S')
        print("[UPDATE] Update timed out")

    except Exception as e:
        last_update_result = {
            'success': False,
            'mode': mode,
            'error': str(e)
        }
        last_update_time = time.strftime('%Y-%m-%d %H:%M:%S')
        print(f"[UPDATE] Update error: {e}")

    finally:
        update_in_progress = False


def main():
    """Main entry point."""
    mode, script = resolve_update_script()

    print(f"mc-webui Update Webhook Server")
    print(f"  Listening on: {HOST}:{PORT}")
    print(f"  mc-webui dir: {MCWEBUI_DIR}")
    print(f"  Install mode: {mode}")
    print(f"  Update script: {script or '(none)'}")
    print(f"  Token file: {TOKEN_FILE or '(unset)'} - "
          f"{'present' if read_token() else 'MISSING: updates are refused, re-run install.sh'}")
    if os.environ.get('UPDATER_TOKEN'):
        print("  WARNING: UPDATER_TOKEN is ignored since 3.0; install.sh sets UPDATER_TOKEN_FILE")
    access_list.refresh()
    print(f"  Accepting requests from: {access_list.describe()}")
    print()

    if not os.path.exists(MCWEBUI_DIR):
        print(f"WARNING: mc-webui directory not found: {MCWEBUI_DIR}")

    if mode == 'unknown':
        print(f"WARNING: {MCWEBUI_DIR} holds neither a git checkout nor a "
              "docker-compose.yml - nothing to update")
    elif not script or not os.path.exists(script):
        print(f"WARNING: Update script not found: {script}")

    server = HTTPServer((HOST, PORT), UpdateHandler)

    try:
        print(f"Server started. Press Ctrl+C to stop.")
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.shutdown()


if __name__ == '__main__':
    main()
