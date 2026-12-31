"""Which event each Database write appends (stage 3, R12).

``Database`` runs every write listed here as one writer job: the repository
method and its events in one transaction. Writes that need their events
inside the repository (change detection over several statements) append them
there and are listed in ``IN_REPOSITORY``; writes that are not part of the
sync feed are in ``EXEMPT`` with the reason. tests/test_event_coverage.py
fails when a write of the facade is in none of the three.

A spec builds zero or more events from the bound arguments ``a`` (a dict),
the method's result ``r``, the open connection and an optional ``before``
snapshot taken in the same transaction before the write.
"""
from dataclasses import dataclass
from typing import Callable, Optional

from app.domain.ids import (conversation_for_channel, conversation_for_dm, conversation_of_dm,
                            is_sender_prefix)
from app.storage.radio_db.read_model import sender_prefix_sql

_SENDER_PREFIX = sender_prefix_sql('d')

# settings a client never shows (internal markers)
INTERNAL_SETTINGS = {'analyzer_letsmesh_seeded', 'analyzer_presets_seeded', 'manual_add_unknown',
                     'new_radio_hash_size'}

# settings of GET /api/v1/settings: the id of their event is the group
SETTING_GROUPS = {
    'dm_retry_settings': 'dm_retry',
    'manual_add_contacts': 'contacts',
    'auto_ignore_new_adverts': 'contacts',
    'chat_settings': 'chat',            # GET /api/v1/settings/chat (revision 7)
    'channel_resend_settings': 'channel_resend',    # revision 13 (T25)
    'contact_cleanup': 'contact_cleanup',   # GET /contacts/cleanup/settings (T30)
}


@dataclass
class Spec:
    type: str
    kind: str
    entity: Callable                   # (a, r, conn, before) -> id or None (no event)
    coalesce: bool = False
    conversation: Optional[Callable] = None
    data: Optional[Callable] = None
    before: Optional[Callable] = None   # (a, conn) -> snapshot


def _setting(a, r, conn, b):
    key = a['key']
    return None if key in INTERNAL_SETTINGS else SETTING_GROUPS.get(key, key)


def _settings_group(group):
    def entity(a, r, conn, b):
        keys = [*a['values'], *(a['merge'] or ())]
        return group if group in {SETTING_GROUPS.get(k) for k in keys} else None
    return Spec('setting.changed', 'setting', entity, coalesce=True)


def _yes(r):
    return bool(r)


def _slot_channel(conn, idx):
    row = conn.execute("SELECT channel_id FROM channels WHERE idx = ?", (idx,)).fetchone()
    return row[0] if row and row[0] else None


def _channel_prefs(a, r, conn, b):
    return _slot_channel(conn, a['channel_idx']) or f"slot:{a['channel_idx']}"


def _dm_conv(conn, dm_id):
    """d:<public key>, or d:<12-hex prefix> for an incoming DM stored
    without a contact (the same expression as the read model's)."""
    row = conn.execute(f"SELECT d.contact_pubkey, {_SENDER_PREFIX} FROM direct_messages d "
                       f"WHERE d.id = ?", (dm_id,)).fetchone()
    return conversation_of_dm(row[0], row[1]) if row else None


def _orphans_before(a, conn):
    """{dm id: sender prefix} of the incoming DMs stored without a contact,
    before a relink (few rows: they exist only until the key is known)."""
    rows = conn.execute(f"SELECT d.id, {_SENDER_PREFIX} FROM direct_messages d "
                        f"WHERE d.contact_pubkey IS NULL AND {_SENDER_PREFIX} IS NOT NULL").fetchall()
    return {r[0]: r[1] for r in rows}


def _incoming_of(a, conn):
    """Ids of a contact's incoming DMs, before a hard delete leaves them
    without a contact."""
    return [r[0] for r in conn.execute(
        "SELECT id FROM direct_messages WHERE contact_pubkey = ? AND direction = 'in'",
        (a['public_key'].lower(),)).fetchall()]


def _unlinked(a, r, conn, before):
    """{d:<prefix>: count} of a deleted contact's incoming DMs, which now
    belong to a prefix conversation (revision 4)."""
    out = {}
    ids = list(before or ())
    for i in range(0, len(ids), 500):
        part = ids[i:i + 500]
        marks = ','.join('?' * len(part))
        for (prefix,) in conn.execute(
                f"SELECT {_SENDER_PREFIX} FROM direct_messages d WHERE d.id IN ({marks})",
                part).fetchall():
            conv = conversation_of_dm(None, prefix)
            if conv:
                out[conv] = out.get(conv, 0) + 1
    return out


def _unlinked_entity(a, r, conn, before):
    return a['public_key'].lower() if r and _unlinked(a, r, conn, before) else None


def _unlinked_conversation(a, r, conn, before):
    moved = _unlinked(a, r, conn, before)
    return next(iter(moved)) if len(moved) == 1 else None


def _unlinked_data(a, r, conn, before):
    moved = _unlinked(a, r, conn, before)
    src = conversation_for_dm(a['public_key'])
    return {'count': sum(moved.values()),
            'moved': [{'from': src, 'to': to} for to in sorted(moved)]}


def _relink_data(a, r, conn, before):
    """{count, moved: [{from: d:<prefix>, to: d:<key>}]}: which prefix
    conversations the relink emptied into which contact's (revision 4)."""
    moved = set()
    if before:
        ids = list(before)
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            marks = ','.join('?' * len(part))
            for dm_id, pk in conn.execute(
                    f"SELECT id, contact_pubkey FROM direct_messages WHERE id IN ({marks}) "
                    f"AND contact_pubkey IS NOT NULL", part).fetchall():
                to = conversation_for_dm(pk)
                if to:
                    moved.add((conversation_of_dm(None, before[dm_id]), to))
    return {'count': r, 'moved': [{'from': f, 'to': t} for f, t in sorted(moved)]}


def _contact_row(a, conn):
    return conn.execute(
        """SELECT name, type, flags, out_path, out_path_len, adv_lat, adv_lon, is_protected,
                  source, no_auto_flood FROM contacts WHERE public_key = ?""",
        ((a.get('public_key') or a.get('contact_pubkey') or '').lower(),)).fetchone()


def _path_owner(a, conn):
    row = conn.execute("SELECT contact_pubkey FROM contact_paths WHERE id = ?",
                       (a['path_id'],)).fetchone()
    return row[0] if row else None


def _contact_changed(a, r, conn, before):
    """Only a real change: last_seen / last_advert / lastmod are not news."""
    after = _contact_row(a, conn)
    if after is None:
        return None
    if before is not None:
        same = tuple(before) == tuple(after)
        if same:
            return None
    return (a.get('public_key') or a.get('contact_pubkey')).lower()


def _read_marker_before(a, conn):
    row = conn.execute("SELECT last_seen_ts FROM read_status WHERE key = ?",
                       (a['key'],)).fetchone()
    return row[0] if row else None


def _read_marker_moved(a, r, conn, before):
    row = conn.execute("SELECT last_seen_ts FROM read_status WHERE key = ?",
                       (a['key'],)).fetchone()
    return a['key'] if row and row[0] != before else None


_HEX = set('0123456789abcdef')


def _read_marker_conversation(a, r, conn, before):
    """The conversation a read-status key names (R16): ``chan_<slot>`` is the
    slot's channel, ``dm_pk_<key>`` the contact, a key prefix only when one
    contact matches it. Anything else (legacy name keys) names none."""
    key = a['key']
    if key.startswith('chan_'):
        try:
            idx = int(key[5:])
        except ValueError:
            return None
        return conversation_for_channel(_slot_channel(conn, idx))
    if key.startswith('dm_pk_'):
        pk = key[6:].lower()
        if not pk or len(pk) > 64 or not set(pk) <= _HEX:
            return None
        if len(pk) == 64:
            return conversation_for_dm(pk)
        rows = conn.execute("SELECT public_key FROM contacts WHERE public_key LIKE ? LIMIT 2",
                            (pk + '%',)).fetchall()
        # A prefix conversation with DMs is what the key marks (also when a
        # contact with that prefix exists already but the DMs were not moved)
        if is_sender_prefix(pk) and conn.execute(
                f"SELECT 1 FROM direct_messages d WHERE d.contact_pubkey IS NULL "
                f"AND d.direction = 'in' AND {_SENDER_PREFIX} = ? LIMIT 1", (pk,)).fetchone():
            return conversation_of_dm(None, pk)
        return conversation_for_dm(rows[0][0]) if len(rows) == 1 else None
    return None


def _read_marker_data(a, r, conn, before):
    row = conn.execute("SELECT last_seen_ts FROM read_status WHERE key = ?",
                       (a['key'],)).fetchone()
    return {'ts': row[0]} if row else None


def _dm_updated(field='dm_id', when=None):
    def entity(a, r, conn, b):
        if when is not None and not when(r):
            return None
        return a.get(field)
    return Spec('message.updated', 'direct_message', entity, coalesce=True,
                conversation=lambda a, r, conn, b: _dm_conv(conn, a.get(field)))


def _raw_packet_before(a, conn):
    row = conn.execute("SELECT raw_packet FROM channel_messages WHERE id = ?",
                       (a['msg_id'],)).fetchone()
    return row[0] if row else None


def _became_resendable(a, r, conn, before):
    """Message.can_resend (v1) changed; a rebuilt snapshot is no news."""
    return a['msg_id'] if not before and a['raw_packet'] else None


def _ack_dm(a, r, conn, b):
    return (a.get('kwargs') or {}).get('dm_id')


EVENTS = {
    # -- messages ------------------------------------------------------------
    'update_message_pkt_payload': [Spec('message.updated', 'channel_message',
                                        lambda a, r, c, b: a['msg_id'], coalesce=True)],
    'update_message_raw_packet': [Spec('message.updated', 'channel_message', _became_resendable,
                                       before=_raw_packet_before, coalesce=True)],
    'set_echo_state': [Spec('message.updated', 'channel_message',
                            lambda a, r, c, b: a['msg_id'] if r else None, coalesce=True)],
    'delete_channel_messages': [Spec('channel.messages_cleared', 'channel',
                                     lambda a, r, c, b: (_slot_channel(c, a['channel_idx'])
                                                         or f"slot:{a['channel_idx']}") if r else None,
                                     data=lambda a, r, c, b: {'slot': a['channel_idx'], 'count': r})],
    'insert_direct_message': [Spec('message.added', 'direct_message', lambda a, r, c, b: r,
                                   conversation=lambda a, r, c, b: _dm_conv(c, r))],
    'relink_orphaned_dms': [Spec('conversation.relinked', 'contact',
                                 lambda a, r, c, b: a['public_key'].lower() if r else None,
                                 conversation=lambda a, r, c, b: conversation_for_dm(a['public_key']),
                                 data=_relink_data, before=_orphans_before)],
    'relink_orphaned_incoming_dms': [Spec('conversation.relinked', 'contact',
                                          lambda a, r, c, b: '*' if r else None,
                                          data=_relink_data, before=_orphans_before)],
    'set_dm_pkt_payload': [_dm_updated(when=_yes)],      # T23
    'update_dm_delivery_info': [_dm_updated()],
    'update_dm_delivery_status': [_dm_updated()],
    'insert_ack': [Spec('message.updated', 'direct_message', _ack_dm, coalesce=True,
                        conversation=lambda a, r, c, b: _dm_conv(c, _ack_dm(a, r, c, b)))],
    'claim_ack': [_dm_updated(when=_yes)],
    'dm_retry_set_attempt': [_dm_updated()],
    'dm_retry_finish': [_dm_updated(when=_yes)],
    'dm_retry_confirm': [_dm_updated(when=_yes)],
    # -- contacts ------------------------------------------------------------
    'upsert_contact': [Spec('contact.changed', 'contact', _contact_changed, before=_contact_row,
                            coalesce=True)],
    'delete_contact': [Spec('contact.changed', 'contact', _contact_changed, before=_contact_row,
                            coalesce=True)],
    'downgrade_stale_device_contacts': [Spec('contacts.changed', 'contact',
                                             lambda a, r, c, b: '*' if r else None,
                                             data=lambda a, r, c, b: {'count': r})],
    'hard_delete_contact': [Spec('contact.deleted', 'contact',
                                 lambda a, r, c, b: a['public_key'].lower() if r else None),
                            # Its incoming DMs move to d:<prefix> (revision 4)
                            Spec('conversation.relinked', 'contact', _unlinked_entity,
                                 conversation=_unlinked_conversation, data=_unlinked_data,
                                 before=_incoming_of)],
    'set_contact_blocked': [Spec('contact.changed', 'contact',
                                 lambda a, r, c, b: a['public_key'].lower(), coalesce=True)],
    'set_contact_ignored': [Spec('contact.changed', 'contact',
                                 lambda a, r, c, b: a['public_key'].lower(), coalesce=True)],
    'set_contact_no_auto_flood': [Spec('contact.changed', 'contact', _contact_changed,
                                       before=_contact_row, coalesce=True)],
    'set_contact_protected': [Spec('contact.changed', 'contact', _contact_changed,
                                   before=_contact_row, coalesce=True)],
    'set_contact_out_path': [Spec('contact.changed', 'contact', _contact_changed,
                                  before=_contact_row, coalesce=True)],
    'set_contact_state': [Spec('contact.changed', 'contact',
                               lambda a, r, c, b: a['public_key'].lower() if r else None,
                               coalesce=True)],
    'set_contact_flags': [Spec('contact.changed', 'contact', _contact_changed,
                               before=_contact_row, coalesce=True)],
    'set_name_blocked': [Spec('blocklist.changed', 'blocklist', lambda a, r, c, b: 'names',
                              coalesce=True)],
    'add_contact_path': [Spec('contact.paths_changed', 'contact',
                              lambda a, r, c, b: a['contact_pubkey'].lower(), coalesce=True)],
    'delete_all_contact_paths': [Spec('contact.paths_changed', 'contact',
                                      lambda a, r, c, b: a['contact_pubkey'].lower() if r else None,
                                      coalesce=True)],
    'reorder_contact_paths': [Spec('contact.paths_changed', 'contact',
                                   lambda a, r, c, b: a['contact_pubkey'].lower(), coalesce=True)],
    'delete_contact_path': [Spec('contact.paths_changed', 'contact',
                                 lambda a, r, c, b: b if r else None, before=_path_owner,
                                 coalesce=True)],
    'update_contact_path': [Spec('contact.paths_changed', 'contact',
                                 lambda a, r, c, b: b if r else None, before=_path_owner,
                                 coalesce=True)],
    # -- channels and read state ------------------------------------------------
    'mark_read': [Spec('read_marker.moved', 'read_marker', _read_marker_moved,
                       before=_read_marker_before, coalesce=True,
                       conversation=_read_marker_conversation, data=_read_marker_data)],
    'set_channel_favorite': [Spec('channel.prefs_changed', 'channel', _channel_prefs, coalesce=True)],
    'set_channel_muted': [Spec('channel.prefs_changed', 'channel', _channel_prefs, coalesce=True)],
    'set_channel_notify': [Spec('channel.prefs_changed', 'channel', _channel_prefs, coalesce=True)],
    'set_channel_scope': [Spec('channel.prefs_changed', 'channel', _channel_prefs, coalesce=True)],
    # -- configuration resources (ids only: never passwords) -------------------
    'create_region': [Spec('region.changed', 'region', lambda a, r, c, b: r)],
    'set_default_region': [Spec('region.changed', 'region', lambda a, r, c, b: 'default', coalesce=True)],
    'create_analyzer': [Spec('analyzer.changed', 'analyzer', lambda a, r, c, b: r)],
    'update_analyzer': [Spec('analyzer.changed', 'analyzer',
                             lambda a, r, c, b: a['analyzer_id'] if r else None, coalesce=True)],
    'delete_analyzer': [Spec('analyzer.removed', 'analyzer',
                             lambda a, r, c, b: a['analyzer_id'] if r else None)],
    'set_default_analyzer': [Spec('analyzer.changed', 'analyzer', lambda a, r, c, b: 'default',
                                  coalesce=True)],
    'create_observer_broker': [Spec('observer_broker.changed', 'observer_broker', lambda a, r, c, b: r)],
    'update_observer_broker': [Spec('observer_broker.changed', 'observer_broker',
                                    lambda a, r, c, b: a['broker_id'] if r else None, coalesce=True)],
    'delete_observer_broker': [Spec('observer_broker.removed', 'observer_broker',
                                    lambda a, r, c, b: a['broker_id'] if r else None)],
    'add_repeater': [Spec('repeater.changed', 'repeater',
                          lambda a, r, c, b: a['public_key'].lower() if r else None)],
    'delete_repeater': [Spec('repeater.removed', 'repeater',
                             lambda a, r, c, b: a['public_key'].lower() if r else None)],
    'set_repeater_password': [Spec('repeater.changed', 'repeater',
                                   lambda a, r, c, b: a['public_key'].lower() if r else None,
                                   coalesce=True)],
    'update_repeater_login': [Spec('repeater.changed', 'repeater',
                                   lambda a, r, c, b: a['public_key'].lower() if r else None,
                                   coalesce=True)],
    'note_repeater_session': [Spec('repeater.changed', 'repeater',
                                   lambda a, r, c, b: a['public_key'].lower() if r else None,
                                   coalesce=True)],
    # R18: id only, never the password
    'save_room_settings': [Spec('room.changed', 'room',
                                lambda a, r, c, b: a['public_key'].lower() if r else None,
                                coalesce=True)],
    'set_room_password': [Spec('room.changed', 'room',
                               lambda a, r, c, b: a['public_key'].lower() if r else None,
                               coalesce=True)],
    'update_room_login': [Spec('room.changed', 'room',
                               lambda a, r, c, b: a['public_key'].lower() if r else None,
                               coalesce=True)],
    'set_setting': [Spec('setting.changed', 'setting', _setting, coalesce=True)],
    'set_setting_json': [Spec('setting.changed', 'setting', _setting, coalesce=True)],
    'change_settings': [_settings_group(g) for g in sorted(set(SETTING_GROUPS.values()))],
    'set_device_info': [Spec('device.changed', 'device', lambda a, r, c, b: 'self', coalesce=True)],
    'update_device_info': [Spec('device.changed', 'device', lambda a, r, c, b: 'self' if r else None,
                                coalesce=True)],
}

# Writes whose events the repository appends itself
IN_REPOSITORY = {
    'upsert_channel': 'channel.added/changed/removed, change-detected (channels.py)',
    'delete_channel': 'channel.removed, or changed while in another slot (channels.py)',
    'add_channel': 'the events of upsert_channel, the region in the same job (channels.py)',
    'delete_channel_and_messages': 'channel.messages_cleared per channel, as delete_channel (channels.py)',
    'delete_region': 'region.removed, channel.prefs_changed per channel scoped to it (regions.py)',
    'set_channel_region': 'channel.prefs_changed (regions.py)',
    'edit_notification_profiles': 'setting.changed, channel.prefs_changed per channel of a '
                                  'deleted one (notify_profiles.py)',
    'clear_channel_notify_profile': 'channel.prefs_changed per channel (notify_profiles.py)',
    'insert_channel_message': 'message.added with the slot channel id (channel_messages.py)',
    'insert_dm_with_retry': 'message.added for the DM, one job with the retry row (database.py)',
    'insert_echo': 'message.echoes_changed per message, coalesced (echoes.py)',
    'fail_stale_echo_states': 'message.updated per message (channel_messages.py, T25)',
    'cleanup_old_messages': 'messages.pruned and the event-log prune (maintenance.py)',
    'forget_contacts': 'the events of hard_delete_contact, per contact (database.py, T30)',
    'record_pending_changed': 'contact.pending_changed per key (database.py): the list is in RAM',
    'record_operation_finished': 'operation.finished for submitted operations (database.py, R15)',
}

# Writes that are not part of the sync feed
EXEMPT = {
    'insert_advertisement': 'diagnostic history; the contact effect is contact.changed',
    'seal_stored_secrets': 're-encodes stored passwords at rest (R14); no domain change',
    'insert_path': 'diagnostic history (paths table)',
    'dm_retry_add_code': 'internal retry state',
    'dm_retry_set_path_rotated': 'internal retry state',
    'begin_send': 'idempotency bookkeeping; the message has its own event',
    'finish_send': 'idempotency bookkeeping',
    'vacuum': 'no domain change',
    'create_backup': 'no domain change',
    'cleanup_old_backups': 'no domain change',
    'seed_default_analyzers': 'one-time startup seeds: Letsmesh (first sync is a resync), then create_analyzer',
}
