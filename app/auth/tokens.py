"""Random secrets and their stored forms.

Device tokens, web session ids, pairing codes and the setup code are random;
the database keeps only their SHA-256, so a leaked database or backup does not
hand out working credentials.
"""

import hashlib
import hmac
import secrets

# Crockford base32 without I, L, O, U: readable aloud, no 0/O or 1/I mix-ups.
_CODE_ALPHABET = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'
_CODE_MAP = {c: c for c in _CODE_ALPHABET}
_CODE_MAP.update({'O': '0', 'I': '1', 'L': '1'})


def sha256_hex(value: str) -> str:
    # surrogatepass: JSON may carry a lone surrogate; it matches nothing
    return hashlib.sha256(value.encode('utf-8', 'surrogatepass')).hexdigest()


def new_device_token() -> str:
    """256 random bits, URL-safe (43 characters)."""
    return secrets.token_urlsafe(32)


def new_session_id() -> str:
    return secrets.token_urlsafe(32)


def new_code(groups: int = 2, group_len: int = 5) -> str:
    """A short human code like ``7K2QM-9XH4D`` (5 bits per character)."""
    chars = ''.join(secrets.choice(_CODE_ALPHABET) for _ in range(groups * group_len))
    return '-'.join(chars[i:i + group_len] for i in range(0, len(chars), group_len))


def normalize_code(code) -> str:
    """Upper-case, separators dropped, look-alikes mapped (o->0, i/l->1).

    Returns '' for anything that is not a code."""
    if not isinstance(code, str) or len(code) > 64:
        return ''
    out = []
    for ch in code.upper():
        if ch in '- \t':
            continue
        mapped = _CODE_MAP.get(ch)
        if mapped is None:
            return ''
        out.append(mapped)
    return ''.join(out)


def code_hash(code: str) -> str:
    return sha256_hex('code|' + normalize_code(code))


def known_browser(key: bytes, password_hash: str, browser_id: str, expires: int) -> str:
    """Cookie of a browser that logged in before: ``<id>.<expiry>.<signature>``.
    Signed with the password hash too, so a new password ends them all."""
    body = f'{browser_id}.{expires}'
    sig = hmac.new(key, f'{body}|{password_hash}'.encode('utf-8'), hashlib.sha256).hexdigest()
    return f'{body}.{sig}'


def known_browser_id(key: bytes, password_hash: str, value, now: int) -> str:
    """The id in a cookie this server issued and that has not expired, else ''."""
    if not isinstance(value, str) or len(value) > 200 or not value.isascii():
        return ''
    browser_id, _, rest = value.partition('.')
    expires, _, _sig = rest.partition('.')
    if not browser_id or not expires.isdigit() or int(expires) <= now:
        return ''
    if not same(value, known_browser(key, password_hash, browser_id, int(expires))):
        return ''
    return browser_id


def csrf_token(secret: bytes, session_id: str) -> str:
    """Stable for one web session, different for the next; stored nowhere."""
    return hmac.new(secret, b'csrf-v1|' + session_id.encode('utf-8'), hashlib.sha256).hexdigest()


def same(a, b) -> bool:
    """Constant-time string equality; False for anything that is not a string."""
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    return hmac.compare_digest(a.encode('utf-8', 'surrogatepass'), b.encode('utf-8', 'surrogatepass'))
