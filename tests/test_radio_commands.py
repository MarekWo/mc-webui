"""app.radio.commands: reading meshcore replies, typed failures (R3)."""
import pytest

pytest.importorskip('meshcore')
from meshcore import EventType  # noqa: E402
from meshcore.events import Event  # noqa: E402

from app.radio.commands import (  # noqa: E402
    NotConnected, RadioError, RadioRejected, RadioTimeout, WrongThread,
    _event_error_text, _event_failed, _reply_was_lost, check,
)
from tests.fakes import LOST, OK, REFUSED  # noqa: E402

BARE = Event(EventType.ERROR, {'error_code': 7})
CLIENT = Event(EventType.ERROR, {'error': 'bad argument'})
TIMEOUT = Event(EventType.ERROR, {'reason': 'timeout'})


def test_ok_passes_through():
    assert check(OK) is OK
    assert not _event_failed(OK)


@pytest.mark.parametrize('event', [None, LOST, TIMEOUT], ids=['none', 'lost', 'timeout'])
def test_missing_reply_is_a_timeout(event):
    assert _event_failed(event) and _reply_was_lost(event)
    with pytest.raises(RadioTimeout):
        check(event)


@pytest.mark.parametrize('event, reason, code', [
    (REFUSED, 'ERR_CODE_NOT_FOUND', 2),
    (BARE, 'error_code=7', 7),
    (CLIENT, 'bad argument', None),
], ids=['code_string', 'bare_code', 'client_error'])
def test_device_error_is_a_rejection(event, reason, code):
    assert not _reply_was_lost(event)
    assert _event_error_text(event) == reason
    with pytest.raises(RadioRejected) as e:
        check(event)
    assert (e.value.reason, e.value.code) == (reason, code)


def test_hierarchy_keeps_old_except_clauses_working():
    assert issubclass(RadioTimeout, TimeoutError)
    assert issubclass(NotConnected, RuntimeError)
    assert issubclass(WrongThread, RuntimeError)
    for cls in (NotConnected, RadioTimeout, RadioRejected, WrongThread):
        assert issubclass(cls, RadioError)
