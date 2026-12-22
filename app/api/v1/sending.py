"""Sending and read markers on /api/v1 (R16).

``POST /conversations/{id}/messages {text}`` sends on the radio and answers
201 with the stored message once the radio took it (channel sends are
synchronous today; a DM's delivery is followed through message.updated
events and ``delivery``). ``POST /conversations/{id}/read {ts | message_id}``
moves the read marker forward, never back. Viewers may do both only when the
owner allows viewers to send (``viewer_can_send``).

``client_id`` (optional, the client's own id of this send) makes a repeat
after a lost answer safe: 200 with the first message and nothing on air
(app/services/sends.py). A repeat is answered before its conversation or
recipient is looked up: either may be gone by then. Every send carries what
the request saw when it came in (radio, database, channel) and goes out only
if that still holds (409 radio_changed).

A failed send raises what app/api/v1/errors.py maps: 503 not connected,
504 radio_timeout no answer (the message may still have gone out), 504
scope_timeout no answer to the region command before it (nothing was sent),
502 refused by the radio, 404 an unknown recipient, 409 not_on_device a
contact the radio does not hold (T27), 400 a bad text. A reply in a
prefix conversation (d:<12 hex>) goes to the one contact of the radio with that
prefix, whose conversation the earlier DMs join; 404 recipient_unknown when the
radio has none. A room post (R18) is 409
login_required without a session and 409 read_only for a role that cannot
post, both before anything is sent.
"""

from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp, dto
from app.api.v1.errors import error
from app.api.v1.radio_guard import expected
from app.api.v1.rooms import room_view
from app.auth.guard import client_ip, current_principal, current_role
from app.auth.service import principal_key
from app.domain.messages import check_text
from app.radio.commands import NotConnected, RadioRejected, RadioTimeout
from app.services.contact_admin import NotOnDevice
from app.services.conversations import (DM_OWNER_ONLY, ROOM_TYPE, ConversationService, is_prefix,
                                        may_dm, parse_conversation, recipient_type,
                                        resolve_prefix_recipient)

from app.services.messaging import FirmwareTooOld, NotResendable
from app.services.rooms import LoginRequired, ReadOnly
from app.services.sends import (MessageGone, NotSent, RadioChanged, ScopeTimeout,
                                check_client_id, db_path, previous, send_once)

ROOM_NOT_SHARED = 'Posting in this room is owner-only'


def _service() -> ConversationService:
    owner = current_role() == 'owner'
    return ConversationService(lambda: current_app.db, chat_only=not owner,
                               room_view=room_view(owner))


def _body() -> dict:
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise ValueError('The body must be a JSON object')
    return body


def _raise_for(result: dict) -> None:
    """Raise what errors.py maps; NotSent around it when nothing went out."""
    kind = result.get('error_kind')
    text = result.get('error') or 'Send failed'
    issued = {'timeout': RadioTimeout, 'device': RadioRejected}
    if kind in issued:                    # the command was given, unless it says not
        if result.get('not_sent'):
            raise NotSent(ScopeTimeout(text) if kind == 'timeout' else issued[kind](text))
        raise issued[kind](text)
    failures = {'not_connected': NotConnected, 'radio_changed': RadioChanged,
                'not_found': LookupError, 'not_on_device': NotOnDevice, 'ambiguous': ValueError, 'invalid': ValueError,
                'not_resendable': NotResendable, 'firmware': FirmwareTooOld}
    if kind in failures:
        raise NotSent(failures[kind](text))
    raise RuntimeError(text)              # 500 internal_error, text not shown


def caller_key() -> str:
    """Whose client ids these are: the device, the session, else the address
    (everyone without a login would share one set)."""
    key = principal_key(current_principal())
    return f'{key}@{client_ip()}' if key in ('auth_off', 'anonymous') else key


def sent_message(service, message_id, status):
    """The answer of a send that went through, now or at its first attempt;
    504 when its database is not the open one any more: the id is a row of
    that file. (Back on that radio, a repeat of the client_id finds it.)"""
    gone = None
    try:
        space, row = service.message(message_id)
    except LookupError as e:
        gone = e
    if db_path(current_app.db) != expected().db_path:
        raise RadioTimeout('the radio was swapped meanwhile; the message may have gone out')
    if gone is not None:
        raise MessageGone('it was sent; it has been deleted since, or is hidden now') from None
    return jsonify({'message': dto.message(space, row)}), status


@api_v1_bp.route('/conversations/<conversation_id>/messages', methods=['POST'])
def send_message(conversation_id):
    # Unfiltered on purpose: a viewer's DM to a repeater is a 403, not a 404
    service = ConversationService(lambda: current_app.db)
    body = _body()
    text = check_text(body.get('text'))
    client_id = check_client_id(body.get('client_id'))
    caller = caller_key()
    done = previous(current_app.db, caller, client_id, conversation_id, text)
    if done is not None:
        return sent_message(service, done, 200)
    kind, key = parse_conversation(conversation_id)
    if is_prefix(key) and current_role() != 'owner':
        # Prefix conversations are owner-only: no viewer reads or writes them
        raise LookupError(f'No conversation {conversation_id}')
    service.get(conversation_id)                       # 404 for unknown or blocked
    manager = current_app.device_manager
    if is_prefix(key):
        # A reply to a sender known by its key prefix (revision 4): only to a
        # contact the radio holds. 404 recipient_unknown otherwise, nothing sent.
        # Asked of a connected radio only: an offline one knows no contacts,
        # and the conversation must not move for a send that cannot go out.
        if not getattr(manager, 'is_connected', False):
            raise NotConnected('the radio is not connected')
        key = resolve_prefix_recipient(current_app.db, manager, key)
    if kind == 'c':
        slot = current_app.db.slot_of_channel(key)
        if slot is None:
            raise LookupError(f'No conversation {conversation_id}')
        space = 'cm'

        def transmit():
            return manager.send_channel_message(slot, text, expect=expected(key))
    else:
        space = 'dm'
        peer_type = recipient_type(current_app.db, manager, key)
        if peer_type == ROOM_TYPE:
            # A room post (R18): owners always; viewers only to a room shared
            # with viewers 'post' (viewer_can_send is the guard's VIEWER_SEND
            # check). Refused before the session state is looked at.
            if current_role() != 'owner':
                room = current_app.db.get_room(key) or {}
                if room.get('viewers') != 'post':
                    return error('forbidden', 403, ROOM_NOT_SHARED, required_role='owner')
            rooms = getattr(manager, 'rooms', None)

            def transmit():
                if rooms is None:
                    raise NotSent(NotConnected('the radio is not connected'))
                try:
                    return rooms.post(key, text, expect=expected())   # 409 login_required / read_only
                except (LoginRequired, ReadOnly) as e:
                    raise NotSent(e)
        else:
            if not may_dm(current_role(), peer_type):
                return error('forbidden', 403, DM_OWNER_ONLY, required_role='owner')

            def transmit():
                return manager.send_dm(key, text, expect=expected())

    def send():
        if not getattr(manager, 'is_connected', False):
            raise NotSent(NotConnected('the radio is not connected'))
        result = transmit()
        if not result.get('success'):
            _raise_for(result)
        return f"{space}:{result['id']}"

    message_id, sent = send_once(current_app.db, caller, client_id, conversation_id, text, send)
    return sent_message(service, message_id, 201 if sent else 200)


@api_v1_bp.route('/conversations/<conversation_id>/read', methods=['POST'])
def mark_conversation_read(conversation_id):
    body = _body()
    service = _service()
    key, ts = service.read_marker_target(conversation_id, ts=body.get('ts'),
                                         message_id=body.get('message_id'))
    current_app.db.mark_read(key, ts)
    return jsonify({'conversation': dto.conversation(service.get(conversation_id))})
