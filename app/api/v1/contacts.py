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
from concurrent.futures import TimeoutError as FuturesTimeoutError

from app.radio.commands import NotConnected, RadioError, RadioTimeout
from app.services.capabilities import CAPABILITIES
from app.services.contact_admin import (MAX_ID, ContactAdmin, FlagsStored, check_blocked_name,
                                        check_keys, check_listed_name)
from app.services.conversations import is_public_key
from app.services.sends import RadioChanged, live_radio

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


# -- the policy for new contacts (API revision 5) ----------------------------------------
#
# One resource for what was split between the operations device.autoadd(.set)
# and PATCH /settings contacts.*: both stay. Manual approval and auto-ignore
# go through SettingsService (same stored keys, same setting.changed event),
# the firmware's auto-add config through the operation's own service call.

AUTO_ADD_FIELDS = ('types', 'overwrite_oldest', 'hop_limit')
POLICY_FIELDS = ('manual_approval', 'auto_ignore_new_adverts', 'auto_add')


def _settings_service():
    from app.services.settings import SettingsService
    return SettingsService(current_app.device_manager, lambda: current_app.db)


def _contact_policy() -> dict:
    """Stored values, and what the radio says when it is connected
    (``auto_add`` null when it is not or did not answer)."""
    stored = _settings_service().get()['contacts']
    manual, auto_add = stored['manual_approval'], None
    manager = current_app.device_manager
    if getattr(manager, 'is_connected', False):
        try:
            policy = manager.contacts.auto_add_policy()
        except (RadioError, FuturesTimeoutError):     # the radio's queue did not answer in time
            policy = None
        if policy is not None:
            manual = bool(policy.get('manual', manual))
            supported = bool(policy.get('supported'))
            auto_add = {'supported': supported,
                        'types': policy.get('types') if supported else None,
                        'overwrite_oldest': policy.get('overwrite_oldest') if supported else None,
                        'hop_limit': policy.get('hop_limit') if supported else None}
    return {'manual_approval': manual,
            'auto_ignore_new_adverts': stored['auto_ignore_new_adverts'],
            'auto_add': auto_add}


@api_v1_bp.route('/contacts/policy', methods=['GET'])
def get_contact_policy():
    return jsonify({'policy': _contact_policy()})


@api_v1_bp.route('/contacts/policy', methods=['PATCH'])
def update_contact_policy():
    from app.domain.contacts import autoadd_to_config
    body = _body()
    unknown = [k for k in body if k not in POLICY_FIELDS]
    if unknown:
        raise ValueError(f'unknown field {str(unknown[0])[:80]} '
                         f"({', '.join(POLICY_FIELDS)})")
    auto_add = body.get('auto_add')
    if 'auto_add' in body:
        if not isinstance(auto_add, dict) or not auto_add:
            raise ValueError(f"auto_add must be an object with any of {', '.join(AUTO_ADD_FIELDS)}")
        bad = [k for k in auto_add if k not in AUTO_ADD_FIELDS]
        if bad:
            raise ValueError(f'unknown field auto_add.{str(bad[0])[:80]}')
        if 'types' in auto_add and not isinstance(auto_add['types'], dict):
            raise ValueError('auto_add.types must be an object')
        autoadd_to_config(0, 0, types=auto_add.get('types'),
                          overwrite_oldest=auto_add.get('overwrite_oldest'),
                          hop_limit=auto_add.get('hop_limit', 'unchanged'))      # validates
    settings = {k: body[k] for k in ('manual_approval', 'auto_ignore_new_adverts') if k in body}
    if not settings and not auto_add:
        raise ValueError(f"nothing to change: send any of {', '.join(POLICY_FIELDS)}")
    service = _settings_service()
    if settings:
        service.check({'contacts': settings})                              # 400 before the radio
    expect = expected()
    if auto_add:
        manager = current_app.device_manager
        if not getattr(manager, 'is_connected', False):
            raise NotConnected('the radio is not connected')
        if expect.radio and live_radio(manager) not in ('', expect.radio):
            raise RadioChanged('the radio changed meanwhile')
        # The radio first, in the order of the fields: a failure leaves what
        # came before it changed (GET tells). No read-back here: the answer
        # reads the policy once, and a slow read must not hide a done write
        try:
            manager.contacts.set_auto_add_policy(
                types=auto_add.get('types'), overwrite_oldest=auto_add.get('overwrite_oldest'),
                hop_limit=auto_add.get('hop_limit', 'unchanged'), read_back=False)
        except FuturesTimeoutError:
            raise RadioTimeout('the radio did not answer: the auto-add config may be changed')                 from None
    if settings:
        service.change({'contacts': settings}, expect=expect)
    return jsonify({'policy': _contact_policy()})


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
