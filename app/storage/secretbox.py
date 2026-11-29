"""Stored secrets encrypted at rest (R14, audit section 13 answer 5).

Repeater admin passwords, room server passwords, MQTT broker passwords and the diagnostics upload
token are sealed with AES-256-GCM under a key derived from the per-instance
secret file (``server/instance.key``), which lives next to the databases but
never inside them. That protects backups and diagnostic bundles, not a
compromised server.

Stored form: ``enc:v1:`` + base64url(nonce(12) | ciphertext | tag(16)), with
the column's name as associated data, so a value copied into another column
does not open.

A value without the prefix is a 2.x plaintext row: it reads as it is until the
startup pass seals it. A sealed value that cannot be opened (no key, another
instance's key) reads as '' — "no saved password" — and stays in the row in
case the right key comes back.
"""

import base64
import binascii
import logging
from typing import Optional

from Crypto.Cipher import AES
from Crypto.Random import get_random_bytes

logger = logging.getLogger(__name__)

PREFIX = 'enc:v1:'
NONCE_BYTES = 12
TAG_BYTES = 16

LABEL_REPEATER_PASSWORD = 'repeaters.password'
LABEL_ROOM_PASSWORD = 'rooms.password'
LABEL_BROKER_PASSWORD = 'observer_brokers.password'
LABEL_UPLOAD_TOKEN = 'app_settings.diagnostics_upload.token'


def is_sealed(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


class SecretBox:
    def __init__(self, key: bytes):
        if not isinstance(key, (bytes, bytearray)) or len(key) != 32:
            raise ValueError('SecretBox needs a 32-byte key')
        self._key = bytes(key)

    def seal(self, plaintext: str, label: str) -> str:
        nonce = get_random_bytes(NONCE_BYTES)     # pycryptodome's default is 16
        cipher = AES.new(self._key, AES.MODE_GCM, nonce=nonce, mac_len=TAG_BYTES)
        cipher.update(label.encode('utf-8'))
        ct, tag = cipher.encrypt_and_digest(plaintext.encode('utf-8'))
        blob = nonce + ct + tag
        return PREFIX + base64.urlsafe_b64encode(blob).decode('ascii').rstrip('=')

    def open(self, stored: str, label: str) -> Optional[str]:
        """The plaintext, or None when it does not open (wrong key, wrong
        column, tampered, truncated)."""
        if not is_sealed(stored):
            return None
        body = stored[len(PREFIX):]
        try:
            blob = base64.urlsafe_b64decode(body + '=' * (-len(body) % 4))
        except (binascii.Error, ValueError):
            return None
        if len(blob) < NONCE_BYTES + TAG_BYTES:
            return None
        nonce, ct, tag = blob[:NONCE_BYTES], blob[NONCE_BYTES:-TAG_BYTES], blob[-TAG_BYTES:]
        try:
            cipher = AES.new(self._key, AES.MODE_GCM, nonce=nonce, mac_len=TAG_BYTES)
            cipher.update(label.encode('utf-8'))
            return cipher.decrypt_and_verify(ct, tag).decode('utf-8')
        except (ValueError, KeyError, UnicodeDecodeError):
            return None


class SecretCodec:
    """What the repositories hold. ``box`` is None until create_app attaches
    the instance key; until then values are stored as in 2.x (plain)."""

    def __init__(self, box: Optional[SecretBox] = None):
        self.box = box

    def seal(self, value, label: str):
        """For the startup pass: leaves already-sealed values alone."""
        if value is None or value == '' or self.box is None or is_sealed(value):
            return value
        return self.box.seal(str(value), label)

    def seal_input(self, value, label: str):
        """For a value the user just typed: always sealed, even one that
        happens to start with the prefix."""
        if value is None or value == '':
            return value
        value = str(value)
        if self.box is None:
            return value
        return self.box.seal(value, label)

    def reveal(self, value, label: str) -> str:
        if value is None or value == '':
            return value
        if not is_sealed(value):
            return value                      # 2.x plaintext, sealed by the startup pass
        if self.box is None:
            return ''
        opened = self.box.open(value, label)
        return '' if opened is None else opened

    def readable(self, value, label: str) -> bool:
        """False for a sealed value this instance cannot open."""
        if not is_sealed(value):
            return True
        return self.box is not None and self.box.open(value, label) is not None
