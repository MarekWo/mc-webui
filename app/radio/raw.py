"""Raw companion frames the installed meshcore library has no wrapper for.

Services may not import meshcore (tests/test_layering.py); what needs its
EventType values lives here.
"""


def send_expect_ok(mc, payload: bytes):
    """Coroutine: write ``payload`` and wait for the OK or ERROR reply."""
    from meshcore.events import EventType
    return mc.commands.send(payload, [EventType.OK, EventType.ERROR])


def wait_for(mc, event_name: str, **kwargs):
    """Coroutine: ``mc.wait_for_event(EventType.<event_name>, ...)``."""
    from meshcore.events import EventType
    return mc.wait_for_event(getattr(EventType, event_name), **kwargs)


def wait_for_dispatcher(mc, event_name: str, **kwargs):
    """Coroutine: ``mc.dispatcher.wait_for_event(EventType.<event_name>, ...)``."""
    from meshcore.events import EventType
    return mc.dispatcher.wait_for_event(getattr(EventType, event_name), **kwargs)
