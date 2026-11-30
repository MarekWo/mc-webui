"""Typed radio failures, and reading a meshcore reply as success or failure.

meshcore does not raise when a command fails: it returns an Event of type
ERROR, either a device ERR frame or {'reason': 'no_event_received'} when the
reply never came. check() turns that into an exception, so a caller that only
catches exceptions can no longer read a failure as success.

The three helpers below moved verbatim from app/device_manager.py in R3.
No meshcore import: events are read by duck typing, as before.
"""


class RadioError(Exception):
    """A radio command did not succeed."""


class NotConnected(RadioError, RuntimeError):
    """No running radio loop to send the command on."""


class RadioTimeout(RadioError, TimeoutError):
    """The reply never came (lost reply, or the bridge gave up waiting)."""

    def __init__(self, message: str = '', timeout=None):
        super().__init__(message)
        self.timeout = timeout


class RadioRejected(RadioError):
    """The device answered with an error."""

    def __init__(self, reason: str, code=None):
        super().__init__(reason)
        self.reason = reason
        self.code = code


class WrongThread(RadioError, RuntimeError):
    """A blocking bridge call was made on the radio loop's own thread."""


def _event_error_text(event) -> str:
    """Why a meshcore command failed, from the ERROR event it came back with.

    reader.py wraps a device ERROR frame as {error_code, code_string} (the
    string only for codes it knows, nothing at all for a bare one-byte frame);
    commands.py wraps client-side failures as {reason} or {error}.
    """
    payload = getattr(event, 'payload', None) or {}
    err = payload.get('code_string') or payload.get('reason') or payload.get('error')
    if not err and payload.get('error_code') is not None:
        err = f"error_code={payload['error_code']}"
    return err or 'unknown error'


def _event_failed(event) -> bool:
    """True when a command's reply is not a success.

    meshcore does not raise on a failed command: it returns an Event of type
    ERROR (a device ERR frame, or {'reason': 'no_event_received'} when the
    reply never came). A caller that only catches exceptions therefore reads
    every failure as success.
    """
    if event is None:
        return True
    return getattr(getattr(event, 'type', None), 'name', None) == 'ERROR'


def _reply_was_lost(event) -> bool:
    """True when the failure is a missing reply rather than a refusal."""
    if event is None:
        return True
    payload = getattr(event, 'payload', None) or {}
    return payload.get('reason') in ('no_event_received', 'timeout')


def failure_kind(event) -> str:
    """'device' when the radio itself refused (an ERR frame with a code), else
    'timeout': the reply was lost, or the library failed on the way, and the
    command may have been carried out."""
    payload = getattr(event, 'payload', None) or {}
    if _reply_was_lost(event) or payload.get('error_code') is None:
        return 'timeout'
    return 'device'


def check(event):
    """Return ``event`` if it is a success; raise RadioTimeout or RadioRejected."""
    if not _event_failed(event):
        return event
    if _reply_was_lost(event):
        raise RadioTimeout(_event_error_text(event) if event is not None else 'no reply')
    payload = getattr(event, 'payload', None) or {}
    raise RadioRejected(_event_error_text(event), payload.get('error_code'))
