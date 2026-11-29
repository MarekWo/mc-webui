"""In-process publish/subscribe for domain events.

Delivery is synchronous, on the publisher's thread, in subscription order, so
an event is fully handled by the time publish() returns (the behaviour the web
UI's Socket.IO emits had before the bus existed). Bounded per-subscriber
queues for slow consumers (the plain WebSocket of ADR-003) come with R16 as a
subscription option; they do not change this API.

Rules a subscriber can rely on:
- the payload is the publisher's object, not a copy: do not mutate it;
- a subscriber that raises does not stop delivery to the others, nor reach
  the publisher. The error is reported on stderr, not through logging,
  because log records are themselves published as events.
"""

import sys
import threading
import traceback
from typing import Any, Callable, Iterable, Optional

Callback = Callable[[str, Any], None]

# Payload key (bool) of an event for owners only, e.g. a DM from a repeater:
# the Socket.IO bridge sends it to the owners' room and strips the key.
OWNER_ONLY = 'owner_only'


class Subscription:
    def __init__(self, bus: 'EventBus', callback: Callback, topics: Optional[frozenset]):
        self._bus = bus
        self.callback = callback
        self.topics = topics

    def wants(self, topic: str) -> bool:
        return self.topics is None or topic in self.topics

    def unsubscribe(self) -> None:
        self._bus._remove(self)


class EventBus:
    # No __len__ / __bool__ on purpose: callers guard with `if self.events:`,
    # and an empty bus must still be truthy.

    def __init__(self):
        self._lock = threading.Lock()
        self._subs = ()

    def subscribe(self, callback: Callback, topics: Optional[Iterable[str]] = None) -> Subscription:
        """callback(topic, payload) for every published topic, or only ``topics``."""
        sub = Subscription(self, callback, frozenset(topics) if topics is not None else None)
        with self._lock:
            self._subs = self._subs + (sub,)
        return sub

    def _remove(self, sub: Subscription) -> None:
        with self._lock:
            self._subs = tuple(s for s in self._subs if s is not sub)

    def publish(self, topic: str, payload: Any = None) -> None:
        subs = self._subs            # snapshot; no lock held while delivering
        for sub in subs:
            if not sub.wants(topic):
                continue
            try:
                sub.callback(topic, payload)
            except Exception:
                try:
                    sys.stderr.write(f"EventBus: subscriber {sub.callback!r} failed on {topic!r}\n")
                    traceback.print_exc(file=sys.stderr)
                except Exception:
                    pass
