"""The per-instance secret file and the keys derived from it.

One random file per server (``MC_CONFIG_DIR/server/instance.key``, mode 0600),
kept next to the databases but never inside them, so neither the downloadable
radio backups nor the server-DB backups contain it. Everything secret the
server needs is derived from it with a domain label:

- the Flask ``SECRET_KEY``;
- the CSRF key;
- the key of the page tokens of a search;
- a short public instance id (cookie names, so two servers on one host do not
  overwrite each other's session cookie: cookies ignore ports);
- the key that encrypts stored repeater and MQTT passwords (R14).

Losing the file logs every browser out and makes stored passwords unreadable;
it does not touch messages or contacts.
"""

import hashlib
import hmac
import logging
import os
import secrets
from pathlib import Path

logger = logging.getLogger(__name__)

SECRET_BYTES = 32


def load_or_create(path) -> bytes:
    """Read the secret, creating it (0600, exclusive) when absent."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        data = b''
    if len(data) >= SECRET_BYTES:
        return data[:SECRET_BYTES]
    if data:
        raise RuntimeError(f"Instance secret {path} is truncated ({len(data)} bytes); "
                           "restore it from a copy or delete it to start over")
    secret = secrets.token_bytes(SECRET_BYTES)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # Another process created it between the read and here: use theirs.
        return load_or_create(path)
    with os.fdopen(fd, 'wb') as f:
        f.write(secret)
        f.flush()
        os.fsync(f.fileno())
    logger.info("Created a new instance secret at %s", path)
    return secret


class InstanceKeys:
    """Keys derived from the instance secret."""

    def __init__(self, secret: bytes):
        if len(secret) < SECRET_BYTES:
            raise ValueError('instance secret too short')
        self._secret = secret

    def _derive(self, label: str) -> bytes:
        return hmac.new(self._secret, b'mc-server|' + label.encode('ascii'),
                        hashlib.sha256).digest()

    @property
    def flask_secret_key(self) -> bytes:
        return self._derive('flask-secret-key')

    @property
    def csrf_key(self) -> bytes:
        return self._derive('csrf')

    @property
    def known_browser_key(self) -> bytes:
        return self._derive('known-browser-v1')

    @property
    def at_rest_key(self) -> bytes:
        """AES-256 key for stored passwords (R14)."""
        return self._derive('at-rest-v1')

    @property
    def search_key(self) -> bytes:
        """AES-256 key for the ``next`` of a search (app/services/search.py)."""
        return self._derive('search-page-v1')

    @property
    def instance_id(self) -> str:
        """Public, stable, not secret: 16 hex characters."""
        return self._derive('instance-id').hex()[:16]


def write_setup_code(path, code: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + '.tmp')
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w', encoding='utf-8') as f:
        f.write(code + '\n')
    os.replace(tmp, path)


def read_setup_code(path) -> str:
    try:
        return Path(path).read_text(encoding='utf-8').strip()
    except (FileNotFoundError, OSError):
        return ''


def remove_setup_code(path) -> None:
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass
