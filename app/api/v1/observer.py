"""Analyzer links and the MQTT observer, configured natively (revision 10).

The writes of Settings > Analyzer and Settings > Observer, through the same
services as the web UI (app/services/analyzers.py, observer_config.py).
Owners only, but GET /analyzers (viewers: the enabled ones). Bodies are type
checked here; broker passwords are write-only (responses: has_password).
"""

from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp, dto
from app.api.v1.radio_guard import expected
from app.auth.guard import current_role
from app.services import analyzers, observer_config
from app.services.invalid import InvalidField
from app.services.sends import DatabaseSwapped, RadioChanged, in_database

MAX_ID = 2 ** 31 - 1


def _body() -> dict:
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ValueError('The body must be a JSON object')
    return body


def _write(fn, *args):
    """One writer job on the radio database the request saw."""
    try:
        return in_database(current_app.db, expected().db_path, fn, *args)
    except DatabaseSwapped:
        raise RadioChanged('the radio changed meanwhile') from None


def _check(body: dict, types: dict) -> dict:
    """The known keys of ``body``, each of its type (ValueError otherwise)."""
    out = {}
    for key, (kinds, what) in types.items():
        if key not in body:
            continue
        value = body[key]
        if (isinstance(value, bool) and bool not in kinds) or not isinstance(value, kinds):
            raise InvalidField(key, 'invalid_type', f'{key} must be {what}')
        out[key] = value
    return out


def _id(value, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidField('id', 'invalid_type', f'id must be the id of {what}')
    if not 0 < value <= MAX_ID:
        raise LookupError(f'{what.capitalize()} not found')
    return value


# -- analyzers ----------------------------------------------------------------------

ANALYZER_FIELDS = {
    'name': ((str,), 'a string'),
    'url_template': ((str,), 'a string'),
    'is_disabled': ((bool,), 'true or false'),
}


def _all_analyzers():
    return jsonify({'analyzers': [dto.analyzer(a) for a in current_app.db.list_analyzers()]})


@api_v1_bp.route('/analyzers', methods=['GET'])
def list_analyzers():
    rows = current_app.db.list_analyzers()
    everything = (request.args.get('include_disabled') in ('1', 'true')
                  and current_role() == 'owner')
    return jsonify({'analyzers': [dto.analyzer(a) for a in rows
                                  if everything or not a.get('is_disabled')]})


@api_v1_bp.route('/analyzers', methods=['POST'])
def create_analyzer():
    body = _check(_body(), ANALYZER_FIELDS)
    for key in ('name', 'url_template'):
        if key not in body:
            raise InvalidField(key, 'required', f'{key} is required')
    row = _write(analyzers.create, current_app.db, body['name'], body['url_template'])
    if body.get('is_disabled'):
        row = _write(analyzers.update, current_app.db, row['id'], None, None, True)
    return jsonify({'analyzer': dto.analyzer(row)}), 201


@api_v1_bp.route('/analyzers/<int:analyzer_id>', methods=['PATCH'])
def update_analyzer(analyzer_id):
    body = _check(_body(), ANALYZER_FIELDS)
    row = _write(analyzers.update, current_app.db, _id(analyzer_id, 'an analyzer'),
                 body.get('name'), body.get('url_template'), body.get('is_disabled'))
    return jsonify({'analyzer': dto.analyzer(row)})


@api_v1_bp.route('/analyzers/<int:analyzer_id>', methods=['DELETE'])
def delete_analyzer(analyzer_id):
    _write(analyzers.delete, current_app.db, _id(analyzer_id, 'an analyzer'))
    return _all_analyzers()


@api_v1_bp.route('/analyzers/default', methods=['PUT'])
def set_default_analyzer():
    _write(analyzers.set_default, current_app.db, _id(_body().get('id'), 'an analyzer'))
    return _all_analyzers()


@api_v1_bp.route('/analyzers/default', methods=['DELETE'])
def clear_default_analyzer():
    _write(analyzers.set_default, current_app.db, None)
    return _all_analyzers()


# -- observer -----------------------------------------------------------------------

SETTINGS_FIELDS = {
    'enabled': ((bool,), 'true or false'),
    'iata': ((str,), 'a string'),
    'advert_interval_hours': ((int,), 'a whole number of hours'),
}
BROKER_FIELDS = {
    'preset': ((str, type(None)), 'a preset id, empty or null'),
    'name': ((str,), 'a string'),
    'host': ((str,), 'a string'),
    'port': ((int,), 'a whole number'),
    'username': ((str, type(None)), 'a string or null'),
    'password': ((str, type(None)), 'a string or null'),
    'use_tls': ((bool,), 'true or false'),
    'tls_verify': ((bool,), 'true or false'),
    'is_disabled': ((bool,), 'true or false'),
}


def _observer():
    obs = getattr(current_app, 'observer_manager', None)
    if obs is None:
        raise RuntimeError('the observer is not available')
    return obs


def _status() -> dict:
    return _observer().get_status()


def _broker(broker_id: int) -> dict:
    for b in _status()['brokers']:
        if b['id'] == broker_id:
            return dto.observer_broker(b)
    raise LookupError('Broker not found')


@api_v1_bp.route('/observer', methods=['GET'])
def get_observer():
    return jsonify(dto.observer(_status()))


@api_v1_bp.route('/observer/settings', methods=['PATCH'])
def update_observer_settings():
    body = _check(_body(), SETTINGS_FIELDS)
    settings = _write(observer_config.save_settings, current_app.db, _observer(), body)
    return jsonify({'settings': dto.observer_settings(settings)})


@api_v1_bp.route('/observer/brokers', methods=['POST'])
def create_observer_broker():
    body = _check(_body(), BROKER_FIELDS)
    row = _write(observer_config.create_broker, current_app.db, _observer(), body)
    return jsonify({'broker': _broker(row['id'])}), 201


@api_v1_bp.route('/observer/brokers/<int:broker_id>', methods=['PATCH'])
def update_observer_broker(broker_id):
    body = _check(_body(), BROKER_FIELDS)
    broker_id = _id(broker_id, 'a broker')
    _write(observer_config.update_broker, current_app.db, _observer(), broker_id, body)
    return jsonify({'broker': _broker(broker_id)})


@api_v1_bp.route('/observer/brokers/<int:broker_id>', methods=['DELETE'])
def delete_observer_broker(broker_id):
    _write(observer_config.delete_broker, current_app.db, _observer(), _id(broker_id, 'a broker'))
    return jsonify({'brokers': [dto.observer_broker(b) for b in _status()['brokers']]})
