"""Adding, removing and sharing channels (G2), and the regions (G6).

Owner writes; the key of a channel is write-only but for ``/share`` (owners,
``no-store``). Reading channels is in resources.py, their preferences in
notifications.py. Every write carries what the request saw (radio, database,
channel): it is checked again right before the radio command.
"""

from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp, dto
from app.api.v1.errors import error
from app.api.v1.radio_guard import expected
from app.services.channels import ChannelExists, ChannelsService
from app.services.conversations import is_channel_id
from app.services.regions import RegionsService

MAX_ID = 2 ** 63 - 1


def _channels() -> ChannelsService:
    return ChannelsService(current_app.device_manager, lambda: current_app.db)


def _regions() -> RegionsService:
    return RegionsService(current_app.device_manager, lambda: current_app.db)


def _body() -> dict:
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ValueError('The body must be a JSON object')
    return body


def _channel_id(value: str) -> str:
    if not is_channel_id(value):
        raise LookupError(f'No channel {value[:80]}')
    return value


# -- channels ---------------------------------------------------------------------------

@api_v1_bp.route('/channels', methods=['POST'])
def create_channel():
    body = _body()
    try:
        channel_id = _channels().add(body.get('name'), key=body.get('key'),
                                     region=body.get('region'), expect=expected())
    except ChannelExists as e:
        extra = {'channel': e.channel_id} if e.channel_id else {}
        return error('channel_exists', 409, str(e), **extra)
    rows = current_app.db.channel_summaries(channel_id)
    if not rows:
        raise LookupError(f'No channel {channel_id}')      # removed again meanwhile
    return jsonify({'channel': dto.channel(rows[0])}), 201


@api_v1_bp.route('/channels/<channel_id>', methods=['DELETE'])
def delete_channel(channel_id):
    channel_id = _channel_id(channel_id)
    _channels().delete(channel_id, expect=expected(channel_id))
    return jsonify({'deleted': channel_id})


@api_v1_bp.route('/channels/<channel_id>/share', methods=['GET'])
def share_channel(channel_id):
    shared = _channels().share(_channel_id(channel_id))
    resp = jsonify({k: shared[k] for k in ('name', 'key', 'uri', 'region')})
    resp.headers['Cache-Control'] = 'no-store'
    return resp


# -- regions ----------------------------------------------------------------------------

def _region_list(warning=None):
    return jsonify({'regions': [dto.region(r) for r in _regions().list()],
                    'warning': (warning or '').strip() or None})


def _region_id(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError('id must be the id of a region')
    if not 0 < value <= MAX_ID:
        raise LookupError('Region not found')
    return value


@api_v1_bp.route('/regions', methods=['GET'])
def list_regions():
    return jsonify({'regions': [dto.region(r) for r in _regions().list()]})


@api_v1_bp.route('/regions', methods=['POST'])
def create_region():
    name = _body().get('name')
    if not isinstance(name, str):
        raise ValueError('name must be a string')
    return jsonify({'region': dto.region(_regions().create(name, expect=expected()))}), 201


@api_v1_bp.route('/regions/<int:region_id>', methods=['DELETE'])
def delete_region(region_id):
    return _region_list(_regions().delete(_region_id(region_id), expect=expected()))


@api_v1_bp.route('/regions/default', methods=['PUT'])
def set_default_region():
    _, warning = _regions().set_default(_region_id(_body().get('id')), expect=expected())
    return _region_list(warning)


@api_v1_bp.route('/regions/default', methods=['DELETE'])
def clear_default_region():
    return _region_list(_regions().clear_default(expect=expected()))
