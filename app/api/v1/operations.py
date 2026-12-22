"""Operations on /api/v1 (R16): the console-only capabilities as resources.

Owner-only: every kind transmits or changes the radio
(app/services/capabilities.py). ``POST /operations {kind, params}`` validates
first (400, nothing started), then submits and answers 202 with the running
operation; a ``quick`` kind (a local command) is waited for up to 5 s and
answered 200 with its outcome, whichever it is (``state`` succeeded or
failed). Results are read with ``GET /operations/{id}`` (only for operations
started here; the 2.x routes' operations are listed without one); operations
live in memory for an hour and a restart forgets them (404: treat as lost).
"""

from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp
from app.api.v1.radio_guard import expected
from app.auth.guard import current_principal
from app.auth.service import principal_key
from app.radio.commands import NotConnected
from app.services.capabilities import CAPABILITIES
from app.services.operations import CANCELLED, FAILED, RUNNING, SUCCEEDED

QUICK_WAIT = 5.0
STATES = (RUNNING, SUCCEEDED, FAILED, CANCELLED)


def _manager():
    manager = current_app.device_manager
    if getattr(manager, 'operations', None) is None:
        raise NotConnected('the radio is not connected')
    return manager


def _found(op_id: str, value):
    if value is None:
        raise LookupError(f'No operation {op_id[:80]}')
    return value


@api_v1_bp.route('/capabilities', methods=['GET'])
def list_capabilities():
    catalogue = getattr(current_app.device_manager, 'capabilities', None)
    items = catalogue.describe() if catalogue else []
    return jsonify({'capabilities': items})


@api_v1_bp.route('/operations', methods=['GET'])
def list_operations():
    state = request.args.get('state') or None
    if state is not None and state not in STATES:
        raise ValueError(f"state must be one of {', '.join(STATES)}")
    kind = request.args.get('kind') or None
    return jsonify({'operations': _manager().operations.list(kind=kind, state=state)})


@api_v1_bp.route('/operations/<op_id>', methods=['GET'])
def get_operation(op_id):
    registry = _manager().operations
    result = _found(op_id, registry.result(op_id))
    op = registry.operation(op_id)
    if op is None or not op.journal:
        # Started by a 2.x route (operations.run): its result is that route's
        # answer and was not redacted for storage (repeater CLI and login
        # replies), so only operations started here carry one.
        result['result'] = result['progress'] = None
    return jsonify({'operation': result})


@api_v1_bp.route('/operations', methods=['POST'])
def start_operation():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ValueError('The body must be a JSON object')
    kind = body.get('kind')
    cap = CAPABILITIES.get(kind) if isinstance(kind, str) else None
    if cap is None:
        raise ValueError(f'Unknown operation kind {str(kind)[:80]!r}')
    params = body.get('params')
    if params is not None and not isinstance(params, dict):
        raise ValueError('params must be an object')
    cap.validate(params or {})              # 400 before anything else, nothing started
    manager = _manager()
    if not manager.is_connected:
        raise NotConnected('the radio is not connected')
    principal, auth = current_principal(), current_app.auth
    op = manager.capabilities.start(kind, params, started_by=principal_key(principal),
                                    expect=expected(),
                                    authorised=lambda: auth.still_owner(principal))
    if cap.quick:
        manager.operations.wait(op.id, QUICK_WAIT)
        if op.done.is_set():
            return jsonify({'operation': manager.operations.result(op.id)}), 200
    return jsonify({'operation': op.public()}), 202


@api_v1_bp.route('/operations/<op_id>/cancel', methods=['POST'])
def cancel_operation(op_id):
    return jsonify({'operation': _manager().operations.cancel(op_id)})
