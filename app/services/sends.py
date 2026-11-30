"""One client id, one packet (docs/v3/api-v1-gaps.md J1). Flask-free.

A client that lost the answer of a send repeats it with the same
``client_id`` and the same text:

- the first one went through: its message again, nothing is transmitted;
- still at it: ``SendInProgress`` (409);
- the radio never answered, or the server died meanwhile: RadioTimeout (504)
  again. The packet may be on air, so only the user decides to send it once
  more, with a new id;
- it was refused before anything went out: the id is free, it is sent now.

Ids are per caller (device or session) and per radio database, for a week.
"""

import hashlib
import re
import time
import uuid
from typing import Callable, Optional

from app.radio.commands import RadioTimeout

_CLIENT_ID = re.compile(r'[A-Za-z0-9._:-]{1,64}')
BOOT_ID = uuid.uuid4().hex


class SendInProgress(Exception):
    """The same client_id is being sent right now."""


class ClientIdReused(Exception):
    """The client_id was used for another text or conversation."""


class NotSent(Exception):
    """Wraps a failure after which nothing can be on air; ``cause`` is raised."""

    def __init__(self, cause: BaseException):
        super().__init__(str(cause))
        self.cause = cause


def check_client_id(value) -> Optional[str]:
    if value is None or value == '':
        return None
    if not isinstance(value, str) or not _CLIENT_ID.fullmatch(value):
        raise ValueError('client_id must be 1 to 64 characters of A-Z a-z 0-9 . _ : -')
    return value


def send_once(db, caller: str, client_id: Optional[str], conversation: str, text: str,
              send: Callable[[], str]):
    """(message id, True when this call sent it). ``send()`` returns the
    message id, raises NotSent when nothing went out, anything else when it
    may have."""
    if client_id is None:
        try:
            return send(), True
        except NotSent as e:
            raise e.cause
    digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
    mine, row = db.begin_send(caller, client_id, conversation, digest, BOOT_ID, int(time.time()))
    if not mine:
        if row['conversation'] != conversation or row['text_hash'] != digest:
            raise ClientIdReused('this client_id was used for another message')
        if row['state'] == 'sent':
            return row['message'], False
        if row['state'] == 'sending' and row['boot_id'] == BOOT_ID:
            raise SendInProgress('this client_id is being sent')
        raise RadioTimeout('the radio did not answer the first attempt; '
                           'the message may have gone out')
    try:
        message = send()
    except NotSent as e:
        db.finish_send(caller, client_id, None)
        raise e.cause
    except BaseException:
        db.finish_send(caller, client_id, 'unknown')
        raise
    db.finish_send(caller, client_id, 'sent', message)
    return message, True
