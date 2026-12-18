"""GET and PATCH /settings (G8): owners only. GET /settings/chat: anyone signed
in; PATCH /settings/chat: owners (revision 7)."""

from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp
from app.api.v1.radio_guard import expected
from app.services.settings import (CONTACTS, DM_RETRY_DEFAULTS, SettingsService, change_chat,
                                   chat_settings, check_chat)
from app.services.sends import DatabaseSwapped, RadioChanged, in_database


def _service() -> SettingsService:
    return SettingsService(current_app.device_manager, lambda: current_app.db)


def _answer(settings):
    return jsonify({'settings': {
        'dm_retry': {name: settings['dm_retry'][name] for name in DM_RETRY_DEFAULTS},
        'contacts': {name: settings['contacts'][name] for name in CONTACTS},
        'channel_resend': dict(settings['channel_resend']),     # revision 13 (T25)
    }})


@api_v1_bp.route('/settings', methods=['GET'])
def get_server_settings():
    return _answer(_service().get())


@api_v1_bp.route('/settings', methods=['PATCH'])
def update_server_settings():
    return _answer(_service().change(request.get_json(silent=True), expect=expected()))


@api_v1_bp.route('/settings/chat', methods=['GET'])
def get_chat_settings():
    return jsonify({'chat': chat_settings(current_app.db)})


@api_v1_bp.route('/settings/chat', methods=['PATCH'])
def update_chat_settings():
    expect, db = expected(), current_app.db
    values = check_chat(request.get_json(silent=True))
    try:
        in_database(db, expect.db_path, change_chat, db, values)
    except DatabaseSwapped:
        raise RadioChanged('the radio changed meanwhile') from None
    return jsonify({'chat': chat_settings(db)})
