"""What a channel message's packet tells about it: payload, hash, hops, echoes,
region (2.x /api/messages*, and Message of /api/v1). Flask-free.

Moved from app/routes/api.py (G1). meshcore does not deliver a message's
packet payload, so it is stored when known and otherwise rebuilt here from
the text and the channel key; echoes and the analyzer hash hang on it.
Nothing is written. Channel keys, payloads and raw packets stay in here for
v1: ``attach`` puts only the results on a row.
"""

import json
import logging
from typing import Dict, List, Optional

from app.config import runtime_config
from app.domain.packets import (
    TXT_MSG_TYPE_BYTE,
    compute_packet_hash,
    compute_pkt_payload,
    _payload_from_raw_packet,
    decode_path_len,
    transport_codes_from_raw_packet,
)
from app.domain.regions import PAYLOAD_TYPE_GRP_TXT, match_region_by_transport_code

logger = logging.getLogger(__name__)

MAX_ECHOES = 200


def build_channel_secrets(db) -> dict:
    """Build {channel_idx: secret_hex} lookup for pkt_payload computation.

    Uses DB channels (fast) instead of get_channels_cached() which can block
    on device communication when cache is cold."""
    channel_secrets = {}
    for ch_info in (db.get_channels() if db else []):
        ch_key = ch_info.get('secret', ch_info.get('key', ''))
        ch_idx = ch_info.get('idx', ch_info.get('index'))
        if ch_key and ch_idx is not None:
            channel_secrets[ch_idx] = ch_key
    return channel_secrets


def row_pkt_payload(row: dict, channel_secrets: dict):
    """Return pkt_payload for a channel message row, computing it when not
    stored (v2: meshcore doesn't provide it). Returns None when it cannot
    be computed (legacy row or missing channel secret)."""
    pkt_payload = row.get('pkt_payload')
    if pkt_payload:
        return pkt_payload

    ch_idx = row.get('channel_idx', 0)
    sender_ts = row.get('sender_timestamp')
    txt_type = row.get('txt_type', 0)
    if not sender_ts or ch_idx not in channel_secrets:
        return None

    # Use original text from raw_json (preserves trailing whitespace)
    raw_text = None
    raw_json_str = row.get('raw_json')
    if raw_json_str:
        try:
            raw_text = json.loads(raw_json_str).get('text')
        except (json.JSONDecodeError, TypeError):
            pass
    # Fallback: reconstruct from sender + content. An own row is stored under
    # the name it went on air with, which after a rename is not the current one.
    if not raw_text:
        sender = row.get('sender', '')
        if not sender and row.get('is_own'):
            sender = runtime_config.get_device_name() or ''
        raw_text = f"{sender}: {row.get('content', '')}" if sender else row.get('content', '')

    return compute_pkt_payload(
        channel_secrets[ch_idx], sender_ts, txt_type, raw_text
    )


def echo_fields(echoes: list) -> dict:
    """The echo arrays a message carries to the frontend, index-aligned.

    One entry per copy of the packet the node heard, in the order it heard
    them, so the first entry is normally the copy the firmware delivered
    (later copies are dropped as duplicates but still RX-logged). A copy
    heard straight from the sender has an empty path; it is kept, since it
    is the delivered copy whenever the sender was in direct range, and the
    routes popup lists it as "Direct".
    """
    return {
        'echo_count': len(echoes),
        'echo_paths': [e.get('path') or '' for e in echoes],
        'echo_snrs': [e.get('snr') for e in echoes],
        'echo_hash_sizes': [e.get('hash_size') or 1 for e in echoes],
    }


def resolve_message_region(row: dict, pkt_payload, echoes: list, regions):
    """Name of the region this packet was flood-scoped to, or None.

    The packet carries only a 16-bit transport code, never the name, so this
    recomputes the code for every region the instance knows (Settings →
    Channels) and picks the one that reproduces it. The code comes from the
    first echo that recorded one; an own message falls back to the raw_packet
    snapshot taken at send time, so it resolves before any echo comes back.
    Unscoped packets, and scoped ones from a region not configured here,
    yield None.
    """
    if not regions or not pkt_payload:
        return None
    codes = next((e.get('transport_codes') for e in echoes if e.get('transport_codes')), None)
    if not codes:
        codes = transport_codes_from_raw_packet(row.get('raw_packet'))
    if not codes:
        return None
    return match_region_by_transport_code(codes, PAYLOAD_TYPE_GRP_TXT,
                                          bytes.fromhex(pkt_payload), regions)


def build_message_meta(row: dict, pkt_payload, echoes: list, regions=None) -> dict:
    """Assemble the meta payload (SNR, hops, route, region, analyzer hash) for one row.

    Pure: takes the already-resolved pkt_payload, its echoes and the region
    table so callers can batch the DB work."""
    path_len_raw = row.get('path_len')
    hop_count = None
    path_hash_size = 1
    if path_len_raw is not None:
        hop_count, path_hash_size, _ = decode_path_len(path_len_raw)

    meta = {
        'success': True,
        'snr': row.get('snr'),
        'path_len': path_len_raw,
        'hop_count': hop_count,
        'path_hash_size': path_hash_size,
        'pkt_payload': pkt_payload,
        'echo_state': row.get('echo_state') if row.get('is_own') else None,   # T25
    }

    if pkt_payload:
        meta['packet_hash'] = compute_packet_hash(pkt_payload)
        if echoes:
            meta.update(echo_fields(echoes))
        region = resolve_message_region(row, pkt_payload, echoes, regions)
        if region:
            meta['region'] = region

    return meta


# -- /api/v1 ------------------------------------------------------------------------

def path_shape(path_len) -> tuple:
    """(hops, bytes per hop) of a stored path_len byte; None where unknown."""
    if not isinstance(path_len, int) or isinstance(path_len, bool) or not 0 <= path_len <= 0xFF:
        return None, None
    hops, hash_size, _ = decode_path_len(path_len)
    return hops, hash_size if hash_size <= 3 else None


class _Keys:
    """Payloads of a batch of rows. Channel keys: by the row's channel id, else
    by its slot. 2.x looks only at the slot, and rebuilds a message of a channel that
    has left its slot with the next channel's key (a wrong hash)."""

    def __init__(self, db):
        self._by_slot, self._by_id = {}, {}
        for ch in db.get_channels():
            if ch.get('secret'):
                self._by_slot[ch['idx']] = ch['secret']
                if ch.get('channel_id'):
                    self._by_id[ch['channel_id']] = ch['secret']

    def payload(self, row: dict) -> Optional[str]:
        """The row's payload (hex), or None: one malformed row must not fail a
        page. An own message before its first echo: the payload of the packet
        as it was sent, which is stored for resends."""
        slot = row.get('channel_idx') or 0
        key = (self._by_id.get(row['channel_id']) if row.get('channel_id')
               else self._by_slot.get(slot))
        try:
            found = row_pkt_payload(row, {slot: key} if key else {})
            if not found and row.get('is_own'):
                found = _payload_from_raw_packet(row.get('raw_packet'))
            return found if isinstance(found, str) and found else None
        except Exception as e:          # bad key, out-of-range timestamp, odd raw JSON
            logger.debug(f"No payload for channel message #{row.get('id')}: {type(e).__name__}")
            return None


def attach(db, rows: List[Dict]) -> None:
    """Put ``hops``, ``hash_size``, ``region``, ``packet_hash``, ``can_resend``,
    ``echo_count`` (J7) and, on own ones, ``echo_repeaters`` (revision 7) on
    channel message rows of the read model: four reads for all the rows. A
    value that cannot be told stays None."""
    rows = [r for r in rows if r is not None]
    if not rows:
        return
    full = db.get_channel_messages_by_ids(sorted({r['id'] for r in rows}))
    keys = _Keys(db)
    payloads = {i: keys.payload(row) for i, row in full.items()}
    own = {payloads.get(r['id']) for r in rows if (full.get(r['id']) or {}).get('is_own')}
    heard = db.echo_summaries(sorted({p for p in payloads.values() if p}),
                              first_hops_for=sorted(p for p in own if p))
    regions = db.list_regions()
    for r in rows:
        row, payload = full.get(r['id']) or {}, payloads.get(r['id'])
        echoes = heard.get(payload) or {'count': 0, 'transport_codes': None}
        try:
            region = resolve_message_region(row, payload, [echoes], regions)
        except Exception:               # stored payload or codes that are not hex
            region = None
        try:
            packet_hash = compute_packet_hash(payload) if payload else None
        except Exception:
            packet_hash = None
        r['hops'], r['hash_size'] = path_shape(row.get('path_len'))
        r['region'] = region
        r['packet_hash'] = packet_hash
        r['can_resend'] = bool(row.get('is_own') and row.get('raw_packet'))
        r['echo_count'] = echoes['count']
        # Own messages: the repeaters that repeated it (distinct first hops)
        r['echo_repeaters'] = (echoes.get('first_hops') or []) if row.get('is_own') else None


def echoes_of(db, message_id: int, limit: int = MAX_ECHOES) -> tuple:
    """(the first ``limit`` echo rows in the order heard, whether more exist)
    of a channel message."""
    row = db.get_channel_message_by_id(message_id)
    payload = _Keys(db).payload(row) if row else None
    if not payload:
        return [], False
    echoes = db.get_echoes_for_message(payload, limit=limit + 1)
    return echoes[:limit], len(echoes) > limit


def attach_dm(db, rows: List[Dict]) -> None:
    """Put ``echo_count``, ``rssi`` and ``packet_hash`` on incoming DM rows
    whose packet was heard and correlated (T23, revision 13); others get
    None. One read for all the rows."""
    rows = [r for r in rows if r is not None]
    # Only rows whose packet is stored (read model: has_packet); a row without
    # the flag (another reader) is asked about
    incoming = sorted({r['id'] for r in rows if r.get('direction') == 'in'
                       and r.get('has_packet', True)})
    summaries = getattr(db, 'dm_echo_summaries', None)
    found = summaries(incoming) if incoming and summaries else {}
    for r in rows:
        heard = found.get(r['id'])
        r['echo_count'] = heard['count'] if heard else None
        r['rssi'] = heard['rssi'] if heard else None
        r['packet_hash'] = (compute_packet_hash(heard['pkt_payload'], TXT_MSG_TYPE_BYTE)
                            if heard else None)


def dm_echoes_of(db, dm_id: int, limit: int = MAX_ECHOES) -> tuple:
    """(the first ``limit`` heard copies of an incoming DM, whether more exist)."""
    echoes = db.get_echoes_for_dm(dm_id, limit=limit + 1)
    return echoes[:limit], len(echoes) > limit
