"""GET and PATCH /settings (G8): owners only."""

from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp
from app.api.v1.radio_guard import expected
from app.services.settings import CONTACTS, DM_RETRY_DEFAULTS, SettingsService


def _service() -> SettingsService:
    return SettingsService(current_app.device_manager, lambda: current_app.db)


def _answer(settings):
    return jsonify({'settings': {
        'dm_retry': {name: settings['dm_retry'][name] for name in DM_RETRY_DEFAULTS},
        'contacts': {name: settings['contacts'][name] for name in CONTACTS},
    }})


@api_v1_bp.route('/settings', methods=['GET'])
def get_server_settings():
    return _answer(_service().get())


@api_v1_bp.route('/settings', methods=['PATCH'])
def update_server_settings():
    return _answer(_service().change(request.get_json(silent=True), expect=expected()))
