"""Stable identifiers for channels and conversations (stage 3, R12).

A channel was addressed by its device slot, and a slot is reused after a
delete. Its stable id is derived from the channel key (never revealing it);
a slot without a known key falls back to its name. A conversation is a
channel (``c:<channel_id>``) or a direct conversation with a contact
(``d:<public key>``).
"""
import hashlib
from typing import Optional


def channel_id(secret_hex: Optional[str], name: Optional[str]) -> Optional[str]:
    """'k' + 16 hex of SHA-256 over the key, else 'n' + 16 hex over the name."""
    if secret_hex:
        try:
            return 'k' + hashlib.sha256(bytes.fromhex(secret_hex)).hexdigest()[:16]
        except ValueError:
            pass
    if name:
        return 'n' + hashlib.sha256(name.strip().lower().encode('utf-8')).hexdigest()[:16]
    return None


def conversation_for_channel(cid: Optional[str]) -> Optional[str]:
    return f'c:{cid}' if cid else None


def conversation_for_dm(public_key: Optional[str]) -> Optional[str]:
    """Only a full key names a contact's conversation (see conversation_of_dm
    for a DM whose sender is known by its key prefix only)."""
    if public_key and len(public_key) == 64:
        return f'd:{public_key.lower()}'
    return None


# A DM names its sender by the first 6 bytes of the key (12 hex)
SENDER_PREFIX_LEN = 12
_HEX = frozenset('0123456789abcdef')


def is_sender_prefix(value) -> bool:
    """12 lowercase hex: the key prefix an incoming DM names its sender by."""
    return (isinstance(value, str) and len(value) == SENDER_PREFIX_LEN
            and set(value) <= _HEX)


def conversation_of_dm(contact_pubkey: Optional[str],
                       sender_prefix: Optional[str] = None) -> Optional[str]:
    """The conversation of a stored DM: ``d:<public key>`` of its contact, or
    ``d:<12-hex prefix>`` for an incoming DM stored without a contact (a
    sender the server never resolved, or a contact deleted since). Such a
    "prefix conversation" moves to ``d:<public key>`` once the key is known
    (conversation.relinked). None when neither is known."""
    return conversation_for_dm(contact_pubkey) or (
        f'd:{sender_prefix}' if not contact_pubkey and is_sender_prefix(sender_prefix) else None)
