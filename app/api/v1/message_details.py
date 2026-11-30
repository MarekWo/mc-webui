"""Echoes and resend of a channel message, analyzer links (G1).

``POST /messages/{id}/resend {client_id?}`` puts the stored packet of an own
channel message on air again. Viewers may with viewer_can_send, as on 2.x.
"""

from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp, dto
from app.api.v1.radio_guard import expected
from app.api.v1.sending import _raise_for, caller_key, sent_message
from app.auth.guard import current_role
from app.radio.commands import NotConnected
from app.services.conversations import ConversationService
from app.services.messaging import NotResendable
from app.services.sends import NotSent, check_client_id, previous, send_once

# Stands in for the text of a send; its conversation is a message id, which no
# send has, so a send and a resend never share a client_id.
RESEND = '\0resend'


def _service() -> ConversationService:
    return ConversationService(lambda: current_app.db, chat_only=current_role() != 'owner')


@api_v1_bp.route('/messages/<message_id>/echoes', methods=['GET'])
def list_message_echoes(message_id):
    rows, more = _service().echoes(message_id)
    return jsonify({'echoes': [dto.echo(r) for r in rows], 'has_more': more})


@api_v1_bp.route('/messages/<message_id>/resend', methods=['POST'])
def resend_message(message_id):
    service = _service()
    body = {} if not request.get_data() else request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ValueError('The body must be a JSON object')
    client_id = check_client_id(body.get('client_id'))
    caller = caller_key()
    done = previous(current_app.db, caller, client_id, message_id, RESEND)
    if done is not None:
        return sent_message(service, done, 200)
    space, row = service.message(message_id)             # 404 for unknown or blocked
    if space != 'cm' or not row.get('can_resend'):
        raise NotResendable('only an own channel message with a stored packet can be resent')
    manager = current_app.device_manager

    def resend():
        if not getattr(manager, 'is_connected', False):
            raise NotSent(NotConnected('the radio is not connected'))
        result = manager.messaging.resend(row['id'], expect=expected())
        if not result.get('success'):
            _raise_for(result)
        return message_id

    send_once(current_app.db, caller, client_id, message_id, RESEND, resend)
    return sent_message(service, message_id, 200)


@api_v1_bp.route('/analyzers', methods=['GET'])
def list_analyzers():
    return jsonify({'analyzers': [dto.analyzer(a) for a in current_app.db.list_analyzers()
                                  if not a.get('is_disabled')]})
