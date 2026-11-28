"""MeshCore packet encoding: path_len byte, GRP_TXT payload and raw packet.

Pure functions moved verbatim in stage 3 R1 from app/device_manager.py and
app/routes/api.py.

Two implementations of the GRP_TXT payload live here on purpose:
_compute_pkt_payload (from device_manager) and compute_pkt_payload (from the
routes). tests/test_pkt_payload_characterization.py (T10) pins both; R10
keeps one and deletes the other. Do not alias one to the other before that.
"""

import hashlib
import hmac as hmac_mod
import struct
from typing import Optional

from Crypto.Cipher import AES

from app.domain.regions import PAYLOAD_TYPE_GRP_TXT, calc_transport_code

GRP_TXT_TYPE_BYTE = 0x05

def decode_path_len(path_len_raw: int) -> tuple:
    """Decode the path_len byte (MeshCore v1.14+ encoding).

    Bits 7-6: hash_size - 1  (00=1B, 01=2B, 10=3B, 11=reserved/direct)
    Bits 5-0: hop_count       (0-63)

    Special case: 0xFF = direct routing (not flood) — returns (0, 1, 0).

    Returns:
        (hop_count, hash_size, path_byte_len)
    """
    if path_len_raw == 0xFF:
        return 0, 1, 0
    hash_size = (path_len_raw >> 6) + 1
    hop_count = path_len_raw & 0x3F
    return hop_count, hash_size, hop_count * hash_size


def pack_path_len(payload: dict):
    """Recombine the meshcore-lib-split path_len + path_hash_mode back into the
    original firmware byte (hop_count in 6 LSB | mode in upper 2 bits).

    Lib 2.x splits the wire byte: payload['path_len'] holds the masked hop
    count (or 0xFF for direct), payload['path_hash_mode'] holds the hash-size
    mode (or -1 for direct). Storing the recombined byte means downstream
    decode_path_len() works unchanged.
    """
    pl = payload.get('path_len')
    if pl is None:
        return None
    if pl == 0xFF:
        return 0xFF
    mode = payload.get('path_hash_mode', 0)
    if not isinstance(mode, int) or mode < 0:
        return pl
    return (pl & 0x3F) | ((mode & 0x03) << 6)


# --- GRP_TXT payload, device_manager implementation ---------------------

def _compute_pkt_payload(channel_secret_hex, sender_timestamp, txt_type, text, attempt=0):
    """Compute pkt_payload from message data + channel secret.

    Reconstructs the encrypted GRP_TXT payload:
      channel_hash(1) + HMAC-MAC(2) + AES-128-ECB(plaintext)
    where plaintext = timestamp(4 LE) + flags(1) + text(UTF-8) [+ null + zero-pad].
    """
    secret = bytes.fromhex(channel_secret_hex)
    flags = ((txt_type & 0x3F) << 2) | (attempt & 0x03)
    core = struct.pack('<I', sender_timestamp) + bytes([flags]) + text.encode('utf-8')
    if len(core) % 16 == 0:
        plaintext = core
    else:
        plaintext = core + b'\x00'
        pad_len = (16 - len(plaintext) % 16) % 16
        plaintext += b'\x00' * pad_len
    cipher = AES.new(secret[:16], AES.MODE_ECB)
    ciphertext = cipher.encrypt(plaintext)
    mac = hmac_mod.new(secret, ciphertext, hashlib.sha256).digest()[:2]
    chan_hash = hashlib.sha256(secret).digest()[0:1]
    return (chan_hash + mac + ciphertext).hex()


# GRP_TXT raw-packet construction for raw resend (CMD_SEND_RAW_PACKET, 0x41).
# Wire layout (Packet::writeTo in MeshCore Core/src/Packet.cpp):
#   header(1) [transport_codes(4) if TRANSPORT_FLOOD] path_len(1) payload(N)
# Packet hash (SHA256 over payload_type||payload) depends only on payload, so
# resending identical bytes lets repeaters dedupe via Mesh::hasSeen.
_PAYLOAD_TYPE_GRP_TXT = PAYLOAD_TYPE_GRP_TXT
_ROUTE_TYPE_FLOOD = 0x01
_ROUTE_TYPE_TRANSPORT_FLOOD = 0x00
_ROUTE_TYPE_TRANSPORT_DIRECT = 0x03


def _build_grp_txt_raw_packet(pkt_payload_hex, scope_key_hex=None, path_hash_size=1):
    """Build raw wire bytes for a GRP_TXT packet, suitable for CMD_SEND_RAW_PACKET.

    With a region scope key the packet goes out as TRANSPORT_FLOOD, stamped
    with the transport code the firmware would compute for that key (see
    calc_transport_code in app.domain.regions).

    Returns hex string for storage in channel_messages.raw_packet, or None if
    pkt_payload_hex is missing.
    """
    if not pkt_payload_hex:
        return None
    payload = bytes.fromhex(pkt_payload_hex)
    use_transport = bool(scope_key_hex)
    route_type = _ROUTE_TYPE_TRANSPORT_FLOOD if use_transport else _ROUTE_TYPE_FLOOD
    header = ((_PAYLOAD_TYPE_GRP_TXT & 0x0F) << 2) | (route_type & 0x03)
    path_len_byte = ((path_hash_size - 1) & 0x03) << 6  # hash_count = 0 on fresh send

    out = bytes([header])
    if use_transport:
        code = calc_transport_code(bytes.fromhex(scope_key_hex), _PAYLOAD_TYPE_GRP_TXT, payload)
        out += code + b'\x00\x00'  # transport_codes[1] is always 0 (set by sendFloodScoped)
    out += bytes([path_len_byte])
    out += payload
    return out.hex()


def transport_codes_from_raw_packet(raw_packet_hex) -> Optional[str]:
    """The 4 transport-code bytes (8 hex chars) of a raw packet snapshot.

    None when the packet carries none (plain FLOOD / DIRECT) or cannot be
    parsed. Lets an own message resolve its region without waiting for an
    echo: the snapshot taken at send time already holds the stamp its scope
    key produced.
    """
    if not raw_packet_hex:
        return None
    try:
        raw = raw_packet_hex if isinstance(raw_packet_hex, bytes) else bytes.fromhex(raw_packet_hex)
    except ValueError:
        return None
    if len(raw) < 5:
        return None
    if (raw[0] & 0x03) not in (_ROUTE_TYPE_TRANSPORT_FLOOD, _ROUTE_TYPE_TRANSPORT_DIRECT):
        return None
    return raw[1:5].hex()


def _payload_from_raw_packet(raw_packet_hex) -> Optional[str]:
    """Recover pkt_payload from a raw packet snapshot — inverse of
    _build_grp_txt_raw_packet.

    Strips header(1), the 4 transport-code bytes carried by TRANSPORT_FLOOD
    (and route_type 3), path_len(1) and any path hashes. Lets a resend re-arm
    echo correlation for a message that never caught its own echo: the bytes
    we are about to put back on air are exactly the ones repeaters will echo.

    Returns hex, or None when the buffer is too short to parse.
    """
    if not raw_packet_hex:
        return None
    raw = raw_packet_hex if isinstance(raw_packet_hex, bytes) else bytes.fromhex(raw_packet_hex)
    try:
        route_type = raw[0] & 0x03
        off = 1 + (4 if route_type in (_ROUTE_TYPE_TRANSPORT_FLOOD, _ROUTE_TYPE_TRANSPORT_DIRECT) else 0)
        _, _, path_byte_len = decode_path_len(raw[off])
        payload = raw[off + 1 + path_byte_len:]
    except IndexError:
        return None
    return payload.hex() or None


# --- packet hash and GRP_TXT payload, routes implementation --------------

def compute_packet_hash(pkt_payload):
    """Compute MeshCore Analyzer packet hash (16 uppercase hex chars) from a hex-encoded pkt_payload."""
    try:
        raw = bytes([GRP_TXT_TYPE_BYTE]) + bytes.fromhex(pkt_payload)
        return hashlib.sha256(raw).hexdigest()[:16].upper()
    except (ValueError, TypeError):
        return None


def compute_pkt_payload(channel_secret_hex, sender_timestamp, txt_type, text, attempt=0):
    """Compute pkt_payload from message data + channel secret.

    Reconstructs the encrypted GRP_TXT payload:
      channel_hash(1) + HMAC-MAC(2) + AES-128-ECB(plaintext)
    where plaintext = timestamp(4 LE) + flags(1) + text(UTF-8) [+ null + zero-pad].
    Firmware omits null+padding when header+text exactly fills an AES block boundary.
    """
    secret = bytes.fromhex(channel_secret_hex)
    flags = ((txt_type & 0x3F) << 2) | (attempt & 0x03)
    core = struct.pack('<I', sender_timestamp) + bytes([flags]) + text.encode('utf-8')
    if len(core) % 16 == 0:
        # Text exactly fills block boundary — firmware sends as-is, no null/padding
        plaintext = core
    else:
        plaintext = core + b'\x00'
        # Pad to AES block boundary (16 bytes)
        pad_len = (16 - len(plaintext) % 16) % 16
        plaintext += b'\x00' * pad_len
    # AES-128-ECB encrypt
    cipher = AES.new(secret[:16], AES.MODE_ECB)
    ciphertext = cipher.encrypt(plaintext)
    # HMAC-SHA256 truncated to 2 bytes
    mac = hmac_mod.new(secret, ciphertext, hashlib.sha256).digest()[:2]
    # Channel hash: first byte of SHA256(secret)
    chan_hash = hashlib.sha256(secret).digest()[0:1]
    return (chan_hash + mac + ciphertext).hex()
