"""/api/v1/auth: device pairing and token management (R13, ADR-003 section 2).

Public (rate limited): ``POST pair`` (one-time code from the QR),
``POST token`` (owner password) and, only while MC_DEMO is on,
``POST demo-device`` (a viewer token for the public demo, revision 6).
Everything else needs the owner, except ``GET me``.
"""

import base64
import logging
from urllib.parse import quote

from flask import current_app, g, jsonify, request

from app.api.v1 import api_v1_bp
from app.api.v1.errors import error
from app.auth.guard import client_ip, demo_join_ip
from app.auth.service import AuthError
from app.config import config
from app.qr import qr_png

logger = logging.getLogger(__name__)


def _auth_error(e: AuthError):
    return error(e.code, retry_after=e.retry_after)


def _svc():
    return current_app.auth


@api_v1_bp.before_request
def _auth_must_be_on():
    """With MC_AUTH=off anyone could mint an owner token that keeps working
    once auth is switched on: pairing and token management are refused."""
    if request.path == DEMO_DEVICE_PATH and not current_app.auth_guard.demo:
        # Not a demo server: as if the route did not exist.
        return error('not_found', 404, 'no such route')
    if request.path.startswith('/api/v1/auth/') and not current_app.auth_guard.enabled:
        if request.path not in ('/api/v1/auth/me', WEB_SESSION_CODE_PATH):
            return error('auth_disabled', 409, 'authentication is off on this server (MC_AUTH=off)')
    return None


DEMO_DEVICE_PATH = '/api/v1/auth/demo-device'
WEB_SESSION_CODE_PATH = '/api/v1/auth/web-session-code'


def _body() -> dict:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


def server_url() -> str:
    """The URL a native client should use (MC_PUBLIC_URL, else what the
    owner's browser used; with MC_TRUST_PROXY that is the proxy's host)."""
    return config.MC_PUBLIC_URL or request.host_url.rstrip('/')


def pairing_uri(code: str) -> str:
    uri = f'mcwebui://pair?v=1&url={quote(server_url(), safe="")}&code={quote(code)}'
    if config.MC_TLS_FINGERPRINT:
        uri += '&fp=' + quote(config.MC_TLS_FINGERPRINT.replace(':', '').lower())
    return uri


def _qr_data_url(text: str) -> str:
    return 'data:image/png;base64,' + base64.b64encode(
        qr_png(text, box_size=8, border=3)).decode()


# ------------------------------------------------------------ public

@api_v1_bp.route('/auth/pair', methods=['POST'])
def pair():
    body = _body()
    try:
        result = _svc().pair_with_code(body.get('code'), body.get('device_name'), client_ip(),
                                       request.headers.get('User-Agent'))
    except AuthError as e:
        return _auth_error(e)
    return jsonify(result), 201


@api_v1_bp.route('/auth/token', methods=['POST'])
def token():
    body = _body()
    try:
        result = _svc().pair_with_password(body.get('password'), body.get('device_name'),
                                           body.get('role') or 'owner', client_ip(),
                                           request.headers.get('User-Agent'))
    except AuthError as e:
        return _auth_error(e)
    return jsonify(result), 201


@api_v1_bp.route('/auth/demo-device', methods=['POST'])
def demo_device():
    """A viewer token for a visitor of the public demo (MC_DEMO only): the
    same rights as an anonymous visitor of the web UI, but a device of its
    own (notification switches, client ids). Dropped after two weeks unused."""
    body = _body()
    try:
        result = _svc().join_demo(body.get('device_name'), demo_join_ip(),
                                  request.headers.get('User-Agent'))
    except AuthError as e:
        return _auth_error(e)
    return jsonify(result), 201


# ------------------------------------------------------------ any caller

@api_v1_bp.route('/auth/me', methods=['GET'])
def me():
    p = g.mc_principal
    guard = current_app.auth_guard
    if p is None:
        return error('auth_required', 401)
    return jsonify({
        'role': p.role, 'kind': p.kind, 'device_id': p.device_id, 'name': p.name,
        'auth': guard.mode, 'viewer_can_send': guard.viewer_can_send(),
    })


@api_v1_bp.route('/auth/web-session-code', methods=['POST'])
def web_session_code():
    """App sign-on (revision 8): a one-time code for /auth/app-signin, which
    opens a browser session of this device's role for the app's web view.
    Device tokens only. With MC_AUTH=off the code is not checked (everyone is
    the owner) but is still handed out, so the app has one flow."""
    p = g.mc_principal
    if not current_app.auth_guard.enabled:
        import secrets
        from app.auth.service import WEB_CODE_SECONDS
        issued = {'code': secrets.token_urlsafe(32), 'expires_in': WEB_CODE_SECONDS}
    else:
        try:
            issued = _svc().issue_web_session_code(p)
        except AuthError as e:
            return _auth_error(e)
    resp = jsonify({**issued, 'signin_path': '/auth/app-signin'})
    resp.headers['Cache-Control'] = 'no-store'
    return resp, 201


# ------------------------------------------------------------ owner

@api_v1_bp.route('/auth/devices', methods=['GET'])
def list_devices():
    return jsonify({'devices': _svc().list_devices()})


@api_v1_bp.route('/auth/devices/<int:device_id>', methods=['PATCH'])
def update_device(device_id):
    body = _body()
    notify = {}
    for field, key in (('notify_enabled', 'enabled'), ('notify_sound', 'sound')):
        if field in body:
            if not isinstance(body[field], bool):
                raise ValueError(f'{field} must be a boolean')
            notify[key] = body[field]
    try:
        ok = True
        if body.get('name') is not None or body.get('role') is not None or not notify:
            ok = _svc().update_device(device_id, name=body.get('name'), role=body.get('role'))
    except AuthError as e:
        return _auth_error(e)
    if ok and notify:
        prefs = _svc().set_device_notify(device_id, notify.get('enabled'), notify.get('sound'))
        ok = prefs is not None
        if ok and getattr(current_app, 'ws_hub', None) is not None:
            current_app.ws_hub.set_notify_prefs(f'device:{device_id}', prefs['enabled'], prefs['sound'])
    if not ok:
        return error('not_found')
    device = next((d for d in _svc().list_devices() if d['id'] == device_id), None)
    return jsonify({'device': device})


@api_v1_bp.route('/auth/devices/<int:device_id>', methods=['DELETE'])
def revoke_device(device_id):
    if not _svc().revoke_device(device_id):
        return error('not_found')
    return jsonify({'revoked': device_id})


@api_v1_bp.route('/auth/devices/revoke-all', methods=['POST'])
def revoke_all():
    return jsonify({'revoked': _svc().revoke_all_devices()})


@api_v1_bp.route('/auth/pairing-codes', methods=['POST'])
def create_pairing_code():
    body = _body()
    try:
        issued = _svc().create_pairing_code(body.get('role') or 'owner', body.get('device_name'))
    except AuthError as e:
        return _auth_error(e)
    uri = pairing_uri(issued['code'])
    return jsonify({**issued, 'server_url': server_url(), 'qr_payload': uri,
                    'qr_png': _qr_data_url(uri)}), 201


@api_v1_bp.route('/auth/pairing-codes/current', methods=['GET'])
def pairing_status():
    return jsonify({'pairing': _svc().pairing_status()})


@api_v1_bp.route('/auth/pairing-codes/current', methods=['DELETE'])
def cancel_pairing():
    return jsonify({'cancelled': _svc().cancel_pairing()})


@api_v1_bp.route('/auth/password', methods=['PUT'])
def change_password():
    body = _body()
    try:
        ended = _svc().change_password(body.get('current'), body.get('new'),
                                       getattr(g, 'mc_session_id', None), client_ip())
    except AuthError as e:
        return _auth_error(e)
    if getattr(g, 'mc_session_id', None):
        # The new password ended every known browser; this one knows it.
        g.mc_known_browser = _svc().issue_known_browser()
    return jsonify({'changed': True, 'sessions_ended': ended})


@api_v1_bp.route('/auth/settings', methods=['GET'])
def get_settings():
    return jsonify({'viewer_can_send': _svc().viewer_can_send(),
                    'password_managed_by_env': _svc().password_managed_by_env,
                    'demo': current_app.auth_guard.demo})


@api_v1_bp.route('/auth/settings', methods=['PUT'])
def put_settings():
    body = _body()
    if 'viewer_can_send' in body:
        if not isinstance(body['viewer_can_send'], bool):
            return error('invalid_value', message='viewer_can_send must be true or false')
        _svc().set_viewer_can_send(body['viewer_can_send'])
    return get_settings()


@api_v1_bp.route('/auth/sessions/logout-others', methods=['POST'])
def logout_others():
    return jsonify({'ended': _svc().logout_other_sessions(getattr(g, 'mc_session_id', None))})
