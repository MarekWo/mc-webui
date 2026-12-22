"""Contact cleanup on /api/v1 (T30, revision 14): preview, then delete by key.

The preview answers which contacts the filters pick and why; the delete is the
operation ``contacts.cleanup`` and takes the keys the user left ticked
(app/services/contact_cleanup.py). The nightly job has its own saved filters.
"""
from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp
from app.api.v1.radio_guard import expected
from app.auth.guard import current_principal
from app.auth.service import principal_key
from app.radio.commands import NotConnected
from app.services.capabilities import CAPABILITIES
from app.services.contact_cleanup import check_filters, check_scope


def _body() -> dict:
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ValueError('The body must be a JSON object')
    return body


def _manager():
    manager = current_app.device_manager
    if getattr(manager, 'contact_cleanup', None) is None:
        raise NotConnected('the radio is not connected')
    return manager


@api_v1_bp.route('/contacts/cleanup/preview', methods=['POST'])
def preview_contact_cleanup():
    body = _body()
    scope, filters = check_scope(body.get('scope')), check_filters(body.get('filters'))
    found = _manager().contact_cleanup.preview(scope, filters)
    selection, reasons = found['selection'], filters.active()
    return jsonify({
        'scope': scope,
        'contacts': [{
            'public_key': m.node.public_key,
            'name': m.node.name,
            'type': m.node.type,
            'on_device': m.node.on_device,
            'ignored': m.node.public_key in found['ignored'],
            'first_seen': m.node.first_seen,
            'last_seen': m.node.last_seen,
            'distance_km': None if m.distance_km is None else round(m.distance_km, 1),
            'reasons': reasons,
            'newer': None if m.newer is None else {'public_key': m.newer.public_key,
                                                   'last_seen': m.newer.last_seen},
        } for m in selection.matches],
        'total': len(selection.matches),
        'kept_back': {'total': selection.kept_back, 'reasons': selection.kept_reasons},
    })


def _settings_dto(settings: dict):
    from app.archiver.manager import get_local_timezone_name
    return jsonify({'settings': {
        **{k: settings[k] for k in ('enabled', 'hour', 'scope', 'filters', 'paused')},
        'timezone': get_local_timezone_name()}})


@api_v1_bp.route('/contacts/cleanup/settings', methods=['GET'])
def get_contact_cleanup_settings():
    return _settings_dto(_manager().contact_cleanup.settings())


@api_v1_bp.route('/contacts/cleanup/settings', methods=['PATCH'])
def update_contact_cleanup_settings():
    from app.archiver.manager import schedule_cleanup
    body = _body()
    if not body:
        raise ValueError('nothing to change: send any of enabled, hour, scope, filters')
    settings = _manager().contact_cleanup.change_settings(body, expected())
    schedule_cleanup(enabled=settings['enabled'], hour=settings['hour'])
    return _settings_dto(settings)


@api_v1_bp.route('/contacts/cleanup', methods=['POST'])
def start_contact_cleanup():
    params = CAPABILITIES['contacts.cleanup'].validate(_body())       # 400 before anything starts
    manager, principal, auth = _manager(), current_principal(), current_app.auth
    op = manager.capabilities.start('contacts.cleanup', params,
                                    started_by=principal_key(principal), expect=expected(),
                                    authorised=lambda: auth.still_owner(principal))
    return jsonify({'operation': op.public()}), 202
