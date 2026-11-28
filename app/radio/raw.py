"""Raw companion frames the installed meshcore library has no wrapper for.

Services may not import meshcore (tests/test_layering.py); what needs its
EventType values lives here.
"""


def send_expect_ok(mc, payload: bytes):
    """Coroutine: write ``payload`` and wait for the OK or ERROR reply."""
    from meshcore.events import EventType
    return mc.commands.send(payload, [EventType.OK, EventType.ERROR])
