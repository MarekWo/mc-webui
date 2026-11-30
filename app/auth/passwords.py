"""Owner password hashing (ADR-003: Argon2id).

The stored string carries its scheme (``$argon2id$...``), so another scheme
(for instance stdlib scrypt on a platform where argon2-cffi will not build)
can be added later next to it without a migration.
"""

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

# Longer inputs are refused before hashing: Argon2 accepts anything, and an
# unbounded password is a cheap way to make the login endpoint burn CPU.
MAX_PASSWORD_BYTES = 1024
MIN_PASSWORD_LENGTH = 8

# OWASP's Argon2id profile (19 MiB, 2 passes, 1 lane): fits a Pi Zero.
_DEFAULT = dict(time_cost=2, memory_cost=19456, parallelism=1)
_hasher = PasswordHasher(**_DEFAULT)


def set_parameters(time_cost: int, memory_cost: int, parallelism: int = 1) -> None:
    """Swap the hashing cost (tests use a cheap profile)."""
    global _hasher
    _hasher = PasswordHasher(time_cost=time_cost, memory_cost=memory_cost,
                             parallelism=parallelism)


def reset_parameters() -> None:
    set_parameters(**_DEFAULT)


def _encodable(password: str) -> bool:
    """False for a lone surrogate, which JSON may carry."""
    try:
        password.encode('utf-8')
    except UnicodeEncodeError:
        return False
    return True


def validate(password) -> str:
    """The reason a new password is unacceptable, or '' when it is fine."""
    if not isinstance(password, str) or not password:
        return 'password_required'
    if len(password) < MIN_PASSWORD_LENGTH:
        return 'password_too_short'
    if not _encodable(password):
        return 'password_required'
    if len(password.encode('utf-8')) > MAX_PASSWORD_BYTES:
        return 'password_too_long'
    return ''


def hash_password(password: str) -> str:
    problem = validate(password)
    if problem:
        raise ValueError(problem)
    return _hasher.hash(password)


def verify(stored_hash: str, password) -> bool:
    """True when ``password`` matches; never raises on a mismatch."""
    if not stored_hash or not isinstance(password, str) or not password:
        return False
    if not _encodable(password):
        return False
    if len(password.encode('utf-8')) > MAX_PASSWORD_BYTES:
        return False
    try:
        return _hasher.verify(stored_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(stored_hash: str) -> bool:
    try:
        return _hasher.check_needs_rehash(stored_hash)
    except (InvalidHashError, ValueError):
        return True
