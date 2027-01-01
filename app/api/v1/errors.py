"""Errors of /api/v1 (R16): one body shape and one exception-to-status table.

Every error is ``{"error": {"code": "...", "message": "..."}}``. Routes may
answer with ``error()`` directly; anything they raise is mapped by
``status_for``, which walks the exception's MRO, so a subclass inherits its
parent's answer unless it has its own row (``NotCancellable`` is a
``ValueError``, ``RepeaterBusy`` a ``RadioBusy``, ``NotConnected`` a
``RuntimeError``, ``RadioTimeout`` a ``TimeoutError``).

Unknown exceptions are a logged 500 ``internal_error`` whose message never
carries ``str(e)``. A mapped exception carries ``str(e)`` only when the app
raised it (the innermost frame is in an ``app.`` module): a ValueError from a
library (json, sqlite3, meshcore...) answers the fixed text of its code.
"""

import logging
import math
import re
from typing import Optional, Tuple

from flask import jsonify, request
from werkzeug.exceptions import HTTPException

from app.auth.service import AuthError
from app.radio.commands import NotConnected, RadioError, RadioRejected, RadioTimeout, WrongThread
from app.services.analyzers import AnalyzerExists
from app.services.invalid import InvalidField
from app.services.base import RadioBusy
from app.services.channels import (ChannelChanged, ChannelExists, KeyUnknown, NoFreeSlot,
                                   ProtectedChannel)
from app.services.conversations import RecipientUnknown
from app.services.contact_admin import (ContactExists, ContactHidden, ContactsFull,
                                        DuplicatePath, NotOnDevice, OnDevice, OwnKey,
                                        TooManyPaths)
from app.services.contact_cleanup import OwnPositionUnknown
from app.services.messaging import FirmwareTooOld, NotResendable
from app.services.notify_profiles import ProfileExists, TooManyProfiles
from app.services.observer_config import BrokerExists
from app.services.operations import NotCancellable, OperationCancelled, TooManyOperations
from app.services.paths import NoAdvertPath
from app.services.regions import RegionExists, RegionNotFound
from app.services.repeater_admin import AdminRequired, PasswordRequired, RepeaterExists
from app.services.repeaters import ContactNotFound, FloodUnsure, RegionMoveRefused, RepeaterBusy
from app.services.search import SearchBusy
from app.services.sends import (ClientIdReused, MessageGone, RadioChanged, RadioStarting,
                                ScopeTimeout, SendInProgress)
from app.services.rooms import LoginRequired, NotARoom, ReadOnly, RoomPasswordUnreadable

logger = logging.getLogger(__name__)

V1_PREFIX = '/api/v1/'
BUSY_RETRY_AFTER = 2

# AuthError codes that are not a plain 400
AUTH_STATUS = {
    'invalid_password': 401,
    'invalid_pairing_code': 401,
    'too_many_attempts': 429,
    'setup_required': 409,
    'password_managed_by_env': 409,
    'not_found': 404,
    'token_required': 403,
}

# class -> (status, code, message or None = str(e), retry_after)
# Looked up along type(e).__mro__: the most specific class wins.
EXCEPTIONS = {
    NotCancellable: (409, 'not_cancellable', None, 0),
    OperationCancelled: (409, 'cancelled', 'the operation was cancelled', 0),
    RegionExists: (409, 'conflict', None, 0),
    AnalyzerExists: (409, 'conflict', None, 0),
    BrokerExists: (409, 'conflict', None, 0),
    RegionMoveRefused: (409, 'conflict', None, 0),
    LoginRequired: (409, 'login_required', None, 0),
    AdminRequired: (409, 'admin_required', None, 0),
    PasswordRequired: (409, 'password_required', None, 0),
    RepeaterExists: (409, 'repeater_exists', None, 0),
    ReadOnly: (409, 'read_only', None, 0),
    RoomPasswordUnreadable: (409, 'password_unreadable', None, 0),
    ClientIdReused: (409, 'client_id_reused', None, 0),
    SendInProgress: (409, 'send_in_progress', None, 2),
    RadioChanged: (409, 'radio_changed', None, 0),
    MessageGone: (410, 'message_deleted', None, 0),
    NotResendable: (409, 'not_resendable', None, 0),
    FirmwareTooOld: (409, 'firmware_too_old', None, 0),
    ChannelExists: (409, 'channel_exists', None, 0),
    ChannelChanged: (409, 'channel_changed', None, 0),
    NoFreeSlot: (409, 'no_free_slot', None, 0),
    ProtectedChannel: (409, 'protected', None, 0),
    KeyUnknown: (409, 'key_unknown', None, 0),
    ContactExists: (409, 'contact_exists', None, 0),
    ContactsFull: (409, 'contacts_full', None, 0),
    ContactHidden: (409, 'contact_hidden', None, 0),
    OwnKey: (409, 'own_key', None, 0),
    NotOnDevice: (409, 'not_on_device', None, 0),
    OwnPositionUnknown: (409, 'own_position_unknown', None, 0),
    OnDevice: (409, 'on_device', None, 0),
    DuplicatePath: (409, 'duplicate_path', None, 0),
    TooManyPaths: (409, 'too_many_paths', None, 0),
    ProfileExists: (409, 'profile_exists', None, 0),
    TooManyProfiles: (409, 'too_many_profiles', None, 0),
    NotARoom: (404, 'not_found', None, 0),
    RepeaterBusy: (429, 'radio_busy', None, BUSY_RETRY_AFTER),
    RadioBusy: (429, 'radio_busy', None, BUSY_RETRY_AFTER),
    TooManyOperations: (429, 'too_many_operations', None, BUSY_RETRY_AFTER),
    SearchBusy: (429, 'busy', None, BUSY_RETRY_AFTER),
    NotConnected: (503, 'not_connected', 'the radio is not connected', 0),
    RadioStarting: (503, 'starting', None, 2),
    FloodUnsure: (504, 'flood_unsure', None, 0),
    ScopeTimeout: (504, 'scope_timeout',
                   'the radio did not answer the region command: nothing was sent', 0),
    RadioTimeout: (504, 'radio_timeout', 'the radio did not answer in time', 0),
    RadioRejected: (502, 'radio_rejected', None, 0),
    WrongThread: (500, 'internal_error', 'internal error', 0),
    RadioError: (500, 'radio_error', None, 0),
    ContactNotFound: (404, 'not_found', None, 0),
    RecipientUnknown: (404, 'recipient_unknown', None, 0),
    RegionNotFound: (404, 'not_found', None, 0),
    NoAdvertPath: (404, 'not_found', None, 0),
    # A stray KeyError / IndexError is a bug, not a missing resource.
    KeyError: (500, 'internal_error', 'internal error', 0),
    IndexError: (500, 'internal_error', 'internal error', 0),
    LookupError: (404, 'not_found', None, 0),
    # JSON nested too deeply to parse
    RecursionError: (400, 'invalid_request', 'invalid request', 0),
    ValueError: (400, 'invalid_request', None, 0),
}

INTERNAL = (500, 'internal_error', 'internal error', 0)


def is_v1_path(path: str) -> bool:
    return path.startswith(V1_PREFIX) or path == V1_PREFIX.rstrip('/')


def _snake(name: str) -> str:
    return re.sub(r'[^a-z0-9]+', '_', name.lower()).strip('_') or 'error'


def raised_by_app(exc: BaseException) -> bool:
    """True when the innermost frame of the traceback is the app's own code
    (or there is none: built and handed over by the app)."""
    tb = exc.__traceback__
    if tb is None:
        return True
    while tb.tb_next is not None:
        tb = tb.tb_next
    return str(tb.tb_frame.f_globals.get('__name__', '')).startswith('app.')


def status_for(exc: BaseException) -> Tuple[int, str, str, float]:
    """(status, code, message, retry_after) for an exception."""
    if isinstance(exc, AuthError):
        return (AUTH_STATUS.get(exc.code, 400), exc.code, exc.code.replace('_', ' '),
                exc.retry_after)
    if isinstance(exc, HTTPException):
        status = exc.code or 500
        return status, _snake(exc.name or 'error'), (exc.description or exc.name or '').strip(), 0
    for cls in type(exc).__mro__:
        row = EXCEPTIONS.get(cls)
        if row is not None:
            status, code, message, retry = row
            if message is None:
                own = raised_by_app(exc)
                message = (str(exc) if own else '') or code.replace('_', ' ')
            return status, code, message, retry
    return INTERNAL


def error(code: str, status: int = None, message: str = None, retry_after: float = 0,
          **extra):
    """A JSON error response in the v1 shape; ``extra`` goes into ``error``."""
    body = {'code': code, 'message': message or code.replace('_', ' ')}
    body.update(extra)
    resp = jsonify({'error': body})
    resp.status_code = status or AUTH_STATUS.get(code, 400)
    if retry_after:
        resp.headers['Retry-After'] = str(max(1, math.ceil(retry_after)))
    return resp


def error_for(exc: BaseException):
    status, code, message, retry = status_for(exc)
    if status >= 500 and not isinstance(exc, HTTPException):
        logger.exception("%s %s failed", request.method, request.path)
    extra = {}
    if isinstance(exc, (InvalidField, AnalyzerExists, BrokerExists)):
        # revision 10: the field at fault and a stable reason
        extra = {'field': exc.field, 'reason': exc.reason}
    resp = error(code, status, message, retry, **extra)
    if isinstance(exc, HTTPException) and exc.code == 405 and getattr(exc, 'valid_methods', None):
        resp.headers['Allow'] = ', '.join(exc.valid_methods)
    return resp


def install_blueprint(blueprint) -> None:
    """The blueprint's handler for everything a v1 route raises."""

    @blueprint.errorhandler(Exception)
    def _v1_exception(exc):
        return error_for(exc)


def install_app(app) -> None:
    """App-level 400/404/405 for URLs under /api/v1/ that matched no route
    (a blueprint handler never sees those: a 400 is a WebSocket rule asked
    for without the upgrade); other paths keep Flask's answer."""

    def _app_http_error(exc: HTTPException):
        if is_v1_path(request.path):
            return error_for(exc)
        return exc

    app.register_error_handler(400, _app_http_error)     # e.g. plain HTTP on /api/v1/ws
    app.register_error_handler(404, _app_http_error)
    app.register_error_handler(405, _app_http_error)

    @app.errorhandler(413)
    def _too_large(exc):
        if request.path.startswith('/api/') and not is_v1_path(request.path):
            return jsonify({'success': False, 'error': 'request_entity_too_large'}), 413
        return _app_http_error(exc)


def refusal(code: str, status: int, retry_after: float = 0, required_role: Optional[str] = None):
    """A guard refusal in the v1 shape (app/auth/guard.py)."""
    extra = {'required_role': required_role} if required_role else {}
    return error(code, status, retry_after=retry_after, **extra)
