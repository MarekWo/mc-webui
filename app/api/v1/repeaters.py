"""The list of administered repeaters and room servers on /api/v1 (G9).

Owner only, reads included: they are about the owner's admin sessions. Nothing
here transmits; what does is an operation ``repeater.*`` of POST /operations
(app/services/repeater_admin.py).
"""
from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp
from app.api.v1.radio_guard import expected
from app.domain.ids import conversation_for_dm
from app.domain.repeater_cli import check_password
from app.services.contact_admin import check_key
from app.services.conversations import is_public_key
from app.services.repeater_admin import TYPES, RepeaterAdmin
from app.services.repeaters import RepeaterService


def _admin() -> RepeaterAdmin:
    manager = current_app.device_manager
    admin = getattr(manager, 'repeater_admin', None)
    if admin is None:                   # a stand-in: no radio, no sessions
        admin = RepeaterAdmin(manager, RepeaterService(manager, None), lambda: current_app.db)
    return admin


def _key(value: str) -> str:
    key = (value or '').lower()
    if not is_public_key(key):
        raise LookupError(f'No repeater {value[:80]}')
    return key


def _body() -> dict:
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ValueError('The body must be a JSON object')
    return body


def _password(body: dict) -> str:
    """Write-only; null or '' is none."""
    value = body.get('password')
    return '' if value is None else check_password(value)


def _repeater(row: dict) -> dict:
    key = row['public_key']
    return {
        'public_key': key,
        'name': row['name'] or key[:12],
        'type': row['type'] if row['type'] in TYPES else None,
        'conversation': conversation_for_dm(key) if row['type'] in TYPES else None,
        'has_password': bool(row['has_password']),
        'added_at': row['added_at'],
        'last_login_at': row['last_login_at'],
        'last_login_role': row['last_login_role'] or None,
        'session': _admin().session_state(key),
    }


def _answer(key: str, status: int = 200):
    return jsonify({'repeater': _repeater(_admin().row(key))}), status


@api_v1_bp.route('/repeaters', methods=['GET'])
def list_repeaters():
    return jsonify({'repeaters': [_repeater(r) for r in current_app.db.repeater_summaries()]})


@api_v1_bp.route('/repeaters/<public_key>', methods=['GET'])
def get_repeater(public_key):
    return _answer(_key(public_key))


@api_v1_bp.route('/repeaters', methods=['POST'])
def add_repeater():
    body = _body()
    key = check_key(body.get('public_key'))
    _admin().add(key, _password(body), expected())
    return _answer(key, 201)


@api_v1_bp.route('/repeaters/<public_key>', methods=['PATCH'])
def update_repeater(public_key):
    key, body = _key(public_key), _body()
    if 'password' not in body:
        raise ValueError('nothing to change: send password')
    _admin().set_password(key, _password(body), expected())
    return _answer(key)


@api_v1_bp.route('/repeaters/<public_key>', methods=['DELETE'])
def delete_repeater(public_key):
    key = _key(public_key)
    _admin().remove(key, expected())
    return jsonify({'deleted': key})
