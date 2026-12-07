"""The read model of /api/v1 (R16): conversations, messages, contacts,
channels, the device. Viewer-readable; every body is built by app/api/v1/dto.py.

Paging: ``GET /conversations/{id}/messages`` returns at most ``limit``
messages oldest first. Without ``before``/``after`` the newest ones;
``before=<message id>`` the ones just older (``has_more``: older still exist),
``after=<message id>`` the ones just newer (``has_more``: newer still exist),
``at=<unix seconds>`` the first ones from that time on (``has_more``: as after).
"""

from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp, dto
from app.auth.guard import current_role
from app.api.v1.contacts import contacts_dto
from app.api.v1.rooms import room_view
from app.domain.device import channel_text_max, dm_text_max, stats_view
from app.domain.messages import MAX_TEXT_BYTES
from app.services.contact_admin import ContactAdmin
from app.services.conversations import ConversationService, is_channel_id, is_public_key
from app.services.sync import radio_of


def _service() -> ConversationService:
    # Viewers see chat DMs and the rooms the owner shares (no repeater/room/
    # sensor admin traffic)
    notifications = getattr(current_app, 'notifications', None)
    owner = current_role() == 'owner'
    return ConversationService(lambda: current_app.db, chat_only=not owner,
                               notify_context=notifications.context_and_name if notifications else None,
                               room_view=room_view(owner))


# -- conversations and messages -------------------------------------------------------

@api_v1_bp.route('/conversations', methods=['GET'])
def list_conversations():
    return jsonify({'conversations': [dto.conversation(c) for c in _service().list()]})


@api_v1_bp.route('/conversations/<conversation_id>', methods=['GET'])
def get_conversation(conversation_id):
    return jsonify({'conversation': dto.conversation(_service().get(conversation_id))})


@api_v1_bp.route('/conversations/<conversation_id>/messages', methods=['GET'])
def list_conversation_messages(conversation_id):
    page = _service().messages(conversation_id, before=request.args.get('before'),
                               after=request.args.get('after'),
                               at=request.args.get('at'),
                               limit=request.args.get('limit'))
    convert = dto.channel_message if page['kind'] == 'c' else dto.direct_message
    return jsonify({'messages': [convert(r) for r in page['rows']],
                    'has_more': page['has_more'], 'has_older': page['has_older']})


@api_v1_bp.route('/messages', methods=['GET'])
def get_messages_by_ids():
    raw = request.args.get('ids', '')
    ids = [i for i in raw.split(',') if i]
    if not ids:
        raise ValueError('ids is required: cm:<n> and dm:<n>, comma-separated')
    return jsonify({'messages': [dto.message(s, r) for s, r in _service().messages_by_ids(ids)]})


@api_v1_bp.route('/messages/<message_id>', methods=['GET'])
def get_message(message_id):
    space, row = _service().message(message_id)
    return jsonify({'message': dto.message(space, row)})


# -- contacts -----------------------------------------------------------------------

@api_v1_bp.route('/contacts', methods=['GET'])
def list_contacts():
    since = _changed_since()
    if since is None:
        rows, as_of = current_app.db.get_contacts(), None
    else:
        rows, as_of = current_app.db.get_contacts_changed_since(since)
    rows, more = _contact_page(rows)
    answer = {'contacts': contacts_dto(rows), 'has_more': more}
    if as_of is not None:
        answer['as_of'] = as_of
    return jsonify(answer)


MAX_CONTACTS = 1000
MAX_UNIX = 2 ** 33          # far past any real time, still an SQLite integer


def _changed_since():
    """``changed_since`` (API revision 5): unix seconds, server clock (the
    ``as_of`` of an earlier answer), or None."""
    raw = request.args.get('changed_since')
    if raw in (None, ''):
        return None
    if not raw.isdigit() or len(raw) > 11 or int(raw) > MAX_UNIX:
        raise ValueError('changed_since must be unix seconds (the as_of of an earlier answer)')
    return int(raw)


def _contact_page(rows):
    """The rows the query asks for, and whether more follow (J6). Without
    ``limit`` everything, in the stored order; with it pages in key order."""
    kind = request.args.get('type') or None
    if kind is not None:
        if not kind.isdigit() or len(kind) > 3:
            raise ValueError('type must be a number (1 chat, 2 repeater, 3 room, 4 sensor)')
        rows = [c for c in rows if int(c.get('type') or 0) == int(kind)]
    source = request.args.get('source') or None
    if source is not None:
        rows = [c for c in rows if (c.get('source') or '') == source]
    after = (request.args.get('after') or '').lower()
    if after and not is_public_key(after):
        raise ValueError('after must be a public key')
    raw = request.args.get('limit')
    if raw in (None, ''):
        if after:
            raise ValueError('after needs a limit')
        return rows, False
    try:
        limit = int(raw)
    except ValueError:
        limit = 0
    if not 1 <= limit <= MAX_CONTACTS:
        raise ValueError(f'limit must be an integer from 1 to {MAX_CONTACTS}')
    rows = sorted((c for c in rows if c['public_key'] > after), key=lambda c: c['public_key'])
    return rows[:limit], len(rows) > limit


@api_v1_bp.route('/contacts/<public_key>', methods=['GET'])
def get_contact(public_key):
    key = (public_key or '').lower()
    row = current_app.db.get_contact(key) if is_public_key(key) else None
    if row is None:
        raise LookupError(f'No contact {public_key[:80]}')
    return jsonify({'contact': contacts_dto([row])[0]})


# -- channels and the device ---------------------------------------------------------

@api_v1_bp.route('/channels', methods=['GET'])
def list_channels():
    return jsonify({'channels': [dto.channel(c) for c in current_app.db.channel_summaries()]})


@api_v1_bp.route('/channels/<channel_id>', methods=['GET'])
def get_channel(channel_id):
    rows = current_app.db.channel_summaries(channel_id) if is_channel_id(channel_id) else []
    if not rows:
        raise LookupError(f'No channel {channel_id[:80]}')
    return jsonify({'channel': dto.channel(rows[0])})


@api_v1_bp.route('/device', methods=['GET'])
def get_device():
    manager = getattr(current_app, 'device_manager', None)
    connected = bool(getattr(manager, 'is_connected', False))
    row = current_app.db.get_device_info()
    return jsonify({'device': dto.device(row, connected, owner=current_role() == 'owner',
                                         limits=_device_limits(row, manager))})


def _device_limits(row, manager) -> dict:
    """What the radio holds and how long a text may be; stored data only."""
    limits = {'text_max_bytes': MAX_TEXT_BYTES, 'dm_text_max': dm_text_max()}
    if not row:
        return limits
    about = dto.stored_json(row.get('device_info'))
    channels = [c for c in current_app.db.get_channels() if c.get('name')]
    admin = ContactAdmin(manager, lambda: current_app.db)
    live = admin.live_keys()
    if live is None:
        pending = admin.pending_keys()
        live = [c for c in current_app.db.get_contacts() if admin.is_on_device(c, None, pending)]
    return {**limits,
            'contacts_max': about.get('max_contacts') or None, 'contacts_used': len(live),
            'channels_max': about.get('max_channels') or None, 'channels_used': len(channels),
            'channel_text_max': channel_text_max(row.get('name'))}


@api_v1_bp.route('/device/stats', methods=['GET'])
def get_device_stats():
    db = current_app.db
    device = getattr(getattr(current_app, 'device_manager', None), 'device', None)
    kept = device.last_stats(radio_of(db)) if device is not None else None
    return jsonify({'stats': dto.device_stats(stats_view(kept), db.get_stats())})
