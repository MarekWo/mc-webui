"""Changing contacts, their paths, the pending contacts and the block list (G4).

Owner writes, synchronous: each is a few local radio commands, checked and
read back (app/services/contact_admin.py). Approving pending contacts takes
many and is the operation ``contacts.approve``. Reading contacts is in
resources.py. Every write carries what the request saw (radio, database).
"""

from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp, dto
from app.api.v1.errors import error, status_for
from app.api.v1.radio_guard import expected
from app.auth.guard import current_principal
from app.auth.service import principal_key
from app.radio.commands import NotConnected
from app.services.capabilities import CAPABILITIES
from app.services.contact_admin import (MAX_ID, ContactAdmin, FlagsStored, check_blocked_name,
                                        check_keys, check_listed_name)
from app.services.conversations import is_public_key

STATE_FIELDS = ('protected', 'ignored', 'blocked', 'no_auto_flood')


def _admin() -> ContactAdmin:
    return ContactAdmin(current_app.device_manager, lambda: current_app.db)


def _body(optional: bool = False) -> dict:
    if optional and not request.get_data():
        return {}
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ValueError('The body must be a JSON object')
    return body


def _key(value: str) -> str:
    key = (value or '').lower()
    if not is_public_key(key):
        raise LookupError(f'No contact {value[:80]}')
    return key


def _path_id(value: int) -> int:
    if not 0 < value <= MAX_ID:
        raise LookupError('No such path of this contact')
    return value


def contacts_dto(rows) -> list:
    """Any number of contact rows as the client sees them, with one look at
    each list they may be on."""
    db, admin = current_app.db, _admin()
    ignored, blocked = db.get_ignored_keys(), db.get_blocked_keys()
    live, pending = admin.live_keys(), admin.pending_keys()
    return [dto.contact(c, ignored=c['public_key'] in ignored, blocked=c['public_key'] in blocked,
                        on_device=admin.is_on_device(c, live, pending),
                        pending=c['public_key'] in pending) for c in rows]


def _contact(key: str, status: int = 200):
    row = current_app.db.get_contact(key)
    if row is None:
        raise LookupError(f'No contact {key}')          # removed again meanwhile
    return jsonify({'contact': contacts_dto([row])[0]}), status


# -- contacts -----------------------------------------------------------------------------

@api_v1_bp.route('/contacts', methods=['POST'])
def add_contact():
    body = _body()
    key = _admin().add(body, body.get('target') or 'device', expect=expected())
    return _contact(key, 201)


@api_v1_bp.route('/contacts/<public_key>', methods=['PATCH'])
def update_contact(public_key):
    key, body, state = _key(public_key), _body(), {}
    for name in STATE_FIELDS:
        if name in body:
            if not isinstance(body[name], bool):
                raise ValueError(f'{name} must be true or false')
            state[name] = body[name]
    if not state:
        raise ValueError(f"nothing to change: send {', '.join(STATE_FIELDS)}")
    try:
        _admin().set_state(key, expect=expected(), **state)
    except FlagsStored as e:
        status, code, message, retry = status_for(e.cause)
        return error(code, status, message, retry, stored=True)
    return _contact(key)


@api_v1_bp.route('/contacts/<public_key>', methods=['DELETE'])
def delete_contact(public_key):
    key, scope = _key(public_key), request.args.get('scope') or ''
    _admin().delete(key, scope, expect=expected())
    row = current_app.db.get_contact(key)
    return jsonify({'deleted': key, 'scope': scope,
                    'contact': contacts_dto([row])[0] if row else None})


@api_v1_bp.route('/contacts/<public_key>/push', methods=['POST'])
def push_contact(public_key):
    key = _key(public_key)
    _admin().push(key, expect=expected())
    return _contact(key)


@api_v1_bp.route('/contacts/<public_key>/move-to-cache', methods=['POST'])
def move_contact_to_cache(public_key):
    key = _key(public_key)
    _admin().move_to_cache(key, expect=expected())
    return _contact(key)


@api_v1_bp.route('/contacts/<public_key>/share', methods=['POST'])
def share_contact(public_key):
    key = _key(public_key)
    _admin().share(key, expect=expected())
    return _contact(key)


@api_v1_bp.route('/contacts/<public_key>/uri', methods=['GET'])
def get_contact_uri(public_key):
    shared = _admin().uri(_key(public_key))
    return jsonify({'uri': shared['uri'], 'card': shared['card']})


# -- pending contacts --------------------------------------------------------------------

@api_v1_bp.route('/contacts/pending', methods=['GET'])
def list_pending_contacts():
    return jsonify({'contacts': [dto.pending_contact(c) for c in _admin().pending()]})


@api_v1_bp.route('/contacts/pending/approve', methods=['POST'])
def approve_contacts():
    params = {'public_keys': _body().get('public_keys')}
    CAPABILITIES['contacts.approve'].validate(params)          # 400 before anything starts
    manager = current_app.device_manager
    if not getattr(manager, 'is_connected', False) or getattr(manager, 'capabilities', None) is None:
        raise NotConnected('the radio is not connected')
    op = manager.capabilities.start('contacts.approve', params,
                                    started_by=principal_key(current_principal()),
                                    expect=expected())
    return jsonify({'operation': op.public()}), 202


@api_v1_bp.route('/contacts/pending/reject', methods=['POST'])
def reject_contacts():
    result = _admin().reject(check_keys(_body().get('public_keys')), expect=expected())
    return jsonify({'outcomes': [{'public_key': o['public_key'], 'outcome': o['outcome']}
                                 for o in result['outcomes']]})


# -- saved paths and the path on the radio -----------------------------------------------

def _paths(key: str):
    return jsonify({'paths': [dto.saved_path(p) for p in _admin().saved_paths(key)]})


@api_v1_bp.route('/contacts/<public_key>/paths', methods=['GET'])
def list_contact_paths(public_key):
    return _paths(_key(public_key))


@api_v1_bp.route('/contacts/<public_key>/paths', methods=['POST'])
def add_contact_path(public_key):
    row = _admin().add_path(_key(public_key), _body(), expect=expected())
    return jsonify({'path': dto.saved_path(row)}), 201


@api_v1_bp.route('/contacts/<public_key>/paths', methods=['DELETE'])
def clear_contact_paths(public_key):
    return jsonify({'deleted': _admin().clear_paths(_key(public_key), expect=expected())})


@api_v1_bp.route('/contacts/<public_key>/paths/order', methods=['PUT'])
def order_contact_paths(public_key):
    key = _key(public_key)
    _admin().order_paths(key, _body().get('ids'), expect=expected())
    return _paths(key)


@api_v1_bp.route('/contacts/<public_key>/paths/<int:path_id>', methods=['PATCH'])
def update_contact_path(public_key, path_id):
    row = _admin().change_path(_key(public_key), _path_id(path_id), _body(), expect=expected())
    return jsonify({'path': dto.saved_path(row)})


@api_v1_bp.route('/contacts/<public_key>/paths/<int:path_id>', methods=['DELETE'])
def delete_contact_path(public_key, path_id):
    _admin().delete_path(_key(public_key), _path_id(path_id), expect=expected())
    return jsonify({'deleted': 1})


@api_v1_bp.route('/contacts/<public_key>/paths/<int:path_id>/apply', methods=['POST'])
def apply_contact_path(public_key, path_id):
    key = _key(public_key)
    _admin().apply_path(key, _path_id(path_id), expect=expected())
    return _contact(key)


@api_v1_bp.route('/contacts/<public_key>/path', methods=['PUT'])
def set_device_path(public_key):
    key, body = _key(public_key), _body()
    _admin().set_path(key, body.get('path'), body.get('hash_size'), expect=expected())
    return _contact(key)


@api_v1_bp.route('/contacts/<public_key>/path', methods=['DELETE'])
def reset_device_path(public_key):
    key = _key(public_key)
    _admin().reset_path(key, expect=expected())
    return _contact(key)


# -- the block list -----------------------------------------------------------------------

def _blocklist():
    db = current_app.db
    return jsonify({
        'names': [{'name': n['name'], 'since': dto._unix(n.get('created_at'))}
                  for n in db.get_blocked_names_list()],
        'contacts': [{'public_key': c['public_key'], 'name': c.get('name') or ''}
                     for c in db.get_blocked_contacts()]})


@api_v1_bp.route('/blocklist', methods=['GET'])
def get_blocklist():
    return _blocklist()


# The name is in the body: in a path, one with slashes at its ends is another one

@api_v1_bp.route('/blocklist/names', methods=['POST'])
def block_name():
    _admin().block_name(check_blocked_name(_body().get('name')), True, expect=expected())
    return _blocklist()


@api_v1_bp.route('/blocklist/names/remove', methods=['POST'])
def unblock_name():
    _admin().unblock_name(check_listed_name(_body().get('name')), expect=expected())
    return _blocklist()
