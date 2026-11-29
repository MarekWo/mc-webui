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
    """Only a full key names a conversation; an unresolved prefix does not."""
    if public_key and len(public_key) == 64:
        return f'd:{public_key.lower()}'
    return None
