"""
Shared test doubles for the radio side of the app (v3 stage 2, audit T6).

The pieces:

- ``FakeCommands``: ``mc.commands``. Every command is an ``async`` method that
  records the call and returns a real ``meshcore`` ``Event``: OK by default,
  ``MSG_SENT`` with a fresh ack code for ``send_msg``, or whatever a test
  scripted, including ``ERROR`` events and raised exceptions.
- ``FakeDispatcher``: the library's real ``EventDispatcher`` (real
  subscription matching and handler scheduling) whose ``wait_for_event`` runs
  on virtual time. A wait that nothing answers returns ``None`` at once and
  moves the clock by its timeout. A wait that a test answers (``on_wait``)
  resolves through the real dispatcher and the real ``asyncio.wait_for``, so
  the interleaving with subscribed handlers is the one production gets.
- ``FakeMeshCore``: ``DeviceManager.mc``: commands, dispatcher, the contact
  dicts and the few ``MeshCore`` methods the app calls.
- ``FakeSocketIO``: records every emit.
- ``FakeClock``: virtual ``time.time()`` and ``asyncio.sleep()`` for one module
  (installed by replacing that module's ``time``/``asyncio`` names with proxies,
  so the event loop and the library keep the real ones).
- ``LoopThread``: a real event loop in a daemon thread, as ``DeviceManager``
  runs it, so the real ``execute()`` and ``run_coroutine_threadsafe`` work.
- ``DeviceHarness``: a real ``DeviceManager`` wired to all of the above, with
  its real event handlers subscribed.

Python version matters for the handler/waiter interleaving: ``asyncio.wait_for``
changed in 3.12. The suite runs on 3.11, the image's Python.
"""

import asyncio
import threading
import time as _real_time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from meshcore.events import Event, EventDispatcher, EventType

_real_sleep = asyncio.sleep

# ----------------------------------------------------------------------------
# Events
# ----------------------------------------------------------------------------

OK = Event(EventType.OK, {})
#: what the library returns when the firmware never answered
LOST = Event(EventType.ERROR, {'reason': 'no_event_received'})
#: what the library returns when the firmware refused (ERR_CODE_NOT_FOUND)
REFUSED = Event(EventType.ERROR, {'error_code': 2, 'code_string': 'ERR_CODE_NOT_FOUND'})


def ok(payload=None):
    return Event(EventType.OK, payload or {})


def error(reason='no_event_received', **payload):
    return Event(EventType.ERROR, {'reason': reason, **payload} if reason else payload)


def msg_sent(ack_hex: str, suggested_timeout: int = 10000, txt_type: int = 0):
    """Reply to send_msg / send_chan_msg as the library builds it (reader.py)."""
    return Event(EventType.MSG_SENT,
                 {'type': txt_type, 'expected_ack': bytes.fromhex(ack_hex),
                  'suggested_timeout': suggested_timeout},
                 {'type': txt_type, 'expected_ack': ack_hex})


def ack(code_hex: str, trip_time: int = 1200):
    """An ACK push as the library builds it: payload and attributes carry 'code'."""
    return Event(EventType.ACK, {'code': code_hex, 'trip_time': trip_time},
                 {'code': code_hex})


def path_update(public_key: str, **extra):
    """PATH_UPDATE push. meshcore 2.3.19 sends only the public key (reader.py);
    ``extra`` fields (path, path_len, path_hash_mode) exist only to exercise
    handler branches that the library never feeds today."""
    payload = {'public_key': public_key, **extra}
    return Event(EventType.PATH_UPDATE, payload, dict(payload))


def contact(public_key: str, name: str = 'Kosu', out_path: str = '',
            out_path_len: int = -1, out_path_hash_mode: int = 0, type: int = 1,
            **extra) -> dict:
    """A contact dict shaped like the entries of meshcore's mc.contacts."""
    return {
        'public_key': public_key, 'adv_name': name, 'type': type, 'flags': 0,
        'out_path': out_path, 'out_path_len': out_path_len,
        'out_path_hash_mode': out_path_hash_mode, 'last_advert': 1764000000,
        'adv_lat': 0.0, 'adv_lon': 0.0, 'lastmod': 1764000000, **extra,
    }


def login_success(prefix: str, permissions: int = 0, acl_permissions: Optional[int] = 2,
                  server_timestamp: Optional[int] = 1764000000, fw_ver_level: int = 1):
    """LOGIN_SUCCESS as reader.py builds it. ``acl_permissions=None`` and
    ``server_timestamp=None`` model old firmware that sends neither."""
    payload = {'permissions': permissions, 'is_admin': (permissions & 1) == 1,
               'pubkey_prefix': prefix}
    if server_timestamp is not None:
        payload['server_timestamp'] = server_timestamp
    if acl_permissions is not None:
        payload['acl_permissions'] = acl_permissions
        payload['fw_ver_level'] = fw_ver_level
    return Event(EventType.LOGIN_SUCCESS, payload, {'pubkey_prefix': prefix})


def room_post(room_prefix: str, author_prefix: str, text: str,
              sender_timestamp: int = 1763999990, path_len: int = 1, snr: float = 5.25):
    """A stored room post pushed to us: CONTACT_MSG_RECV txt_type 2, the room
    as pubkey_prefix and the author's 4-byte key prefix as ``signature``."""
    payload = {'type': 'PRIV', 'SNR': snr, 'pubkey_prefix': room_prefix,
               'path_hash_mode': 0, 'path_len': path_len, 'txt_type': 2,
               'sender_timestamp': sender_timestamp, 'signature': author_prefix,
               'text': text}
    return Event(EventType.CONTACT_MSG_RECV, payload,
                 {'pubkey_prefix': room_prefix, 'txt_type': 2})


# ----------------------------------------------------------------------------
# Clock
# ----------------------------------------------------------------------------

class FakeClock:
    """Virtual time for one module's ``time.time()`` and ``asyncio.sleep()``.

    ``sleeps`` lists every virtual sleep; ``on_sleep(n, delay)`` (async, optional)
    runs inside the n-th sleep (1-based), e.g. to deliver a late event.
    """

    START = 1764000000.0  # 2025-11-24T16:00:00Z

    def __init__(self, start: float = START):
        self.now = float(start)
        self.sleeps: List[float] = []
        self.on_sleep: Optional[Callable] = None

    def time(self) -> float:
        return self.now

    def advance(self, seconds: Optional[float]):
        if seconds:
            self.now += float(seconds)

    async def sleep(self, delay, result=None):
        self.sleeps.append(delay)
        self.advance(delay)
        if self.on_sleep is not None:
            await self.on_sleep(len(self.sleeps), delay)
        await _real_sleep(0)
        return result

    def install(self, monkeypatch, module):
        """Give ``module`` this clock (its ``time`` and ``asyncio`` names only)."""
        monkeypatch.setattr(module, 'time', _TimeProxy(self), raising=False)
        monkeypatch.setattr(module, 'asyncio', _AsyncioProxy(self), raising=False)


class _TimeProxy:
    def __init__(self, clock):
        self._clock = clock

    def time(self):
        return self._clock.time()

    def __getattr__(self, name):
        return getattr(_real_time, name)


class _AsyncioProxy:
    def __init__(self, clock):
        self._clock = clock

    def sleep(self, delay, result=None):
        return self._clock.sleep(delay, result)

    def __getattr__(self, name):
        return getattr(asyncio, name)


# ----------------------------------------------------------------------------
# Dispatcher
# ----------------------------------------------------------------------------

@dataclass
class Wait:
    """One wait_for_event call."""
    number: int
    event_type: EventType
    attribute_filters: Dict[str, Any]
    timeout: Optional[float]
    result: Optional[Event] = None

    @property
    def code(self) -> Optional[str]:
        return (self.attribute_filters or {}).get('code')


class FakeDispatcher(EventDispatcher):
    """meshcore's EventDispatcher with wait_for_event on virtual time.

    ``on_wait(wait)`` (sync or async, optional) runs inside every wait after its
    subscription exists. It may return events (or one event) to dispatch;
    those go through the real queue, so subscribed handlers (``_on_ack`` ...)
    run exactly as they do in production. ``answer(n, fn)`` scripts one wait.
    """

    #: real seconds to wait for a dispatched event that does not match
    SETTLE_TIMEOUT = 0.5

    def __init__(self, clock: FakeClock):
        super().__init__()
        self.clock = clock
        self.waits: List[Wait] = []
        self.on_wait: Optional[Callable] = None
        self._answers: Dict[int, Callable] = {}
        self.dispatched: List[Event] = []

    def answer(self, number: int, fn: Callable):
        """Run ``fn(wait)`` inside the ``number``-th wait (1-based); it returns events."""
        self._answers[number] = fn

    def ack_wait(self, number: int, **ack_kwargs):
        """The ``number``-th wait gets the ACK it is waiting for."""
        self.answer(number, lambda w: ack(w.code, **ack_kwargs))

    async def dispatch(self, event: Event):
        self.dispatched.append(event)
        await super().dispatch(event)

    async def wait_for_event(self, event_type, attribute_filters=None, timeout=None):
        wait = Wait(len(self.waits) + 1, event_type, dict(attribute_filters or {}), timeout)
        self.waits.append(wait)
        future = asyncio.get_running_loop().create_future()

        def event_handler(event):
            if not future.done():
                future.set_result(event)

        subscription = self.subscribe(event_type, event_handler, attribute_filters)
        try:
            before = len(self.dispatched)
            for fn in (self._answers.get(wait.number), self.on_wait):
                if fn is None:
                    continue
                produced = fn(wait)
                if asyncio.iscoroutine(produced):
                    produced = await produced
                if isinstance(produced, Event):
                    produced = [produced]
                for event in produced or ():
                    await self.dispatch(event)
            if future.done() or len(self.dispatched) > before:
                try:
                    # The real wait_for, so a handler racing this waiter
                    # interleaves as it does in production.
                    wait.result = await asyncio.wait_for(future, self.SETTLE_TIMEOUT)
                    return wait.result
                except asyncio.TimeoutError:
                    pass
            self.clock.advance(timeout)
            return None
        finally:
            subscription.unsubscribe()

    async def settle(self):
        """Wait until queued events and the handlers they started are done."""
        if self.queue is not None:
            await self.queue.join()
        while self._background_tasks:
            await asyncio.gather(*list(self._background_tasks), return_exceptions=True)


# ----------------------------------------------------------------------------
# Commands and MeshCore
# ----------------------------------------------------------------------------

@dataclass
class Call:
    name: str
    args: tuple
    kwargs: dict = field(default_factory=dict)


#: setters of the library that send APP_START before their own command
APPSTART_SETTERS = {
    'set_telemetry_mode_base': 'telemetry_mode_base', 'set_telemetry_mode_loc': 'telemetry_mode_loc',
    'set_telemetry_mode_env': 'telemetry_mode_env', 'set_advert_loc_policy': 'adv_loc_policy',
    'set_manual_add_contacts': 'manual_add_contacts', 'set_multi_acks': 'multi_acks'}


class FakeCommands:
    """``mc.commands``: async commands with scripted replies.

    ``reply(name, *replies)`` queues replies for the next calls of ``name``
    (then the default comes back). A reply is an Event, an exception instance
    (raised), or a callable ``(call) -> Event``. ``default(name, reply)``
    changes the reply once the queue is empty.
    """

    def __init__(self):
        self.calls: List[Call] = []
        self._queued: Dict[str, list] = {}
        self._defaults: Dict[str, Any] = {}
        self._acks = 0
        # the library's lock of the *_sync requests, for raw ones of the app
        self._mesh_request_lock = asyncio.Lock()

    def next_ack(self) -> str:
        self._acks += 1
        return f'a0{self._acks:06x}'

    def ack_code(self, n: int) -> str:
        """The expected_ack the n-th send_msg (1-based) gets by default."""
        return f'a0{n:06x}'

    def reply(self, name: str, *replies):
        self._queued.setdefault(name, []).extend(replies)

    def default(self, name: str, reply):
        self._defaults[name] = reply

    def called(self, name: str) -> List[Call]:
        return [c for c in self.calls if c.name == name]

    def names(self) -> List[str]:
        return [c.name for c in self.calls]

    def _builtin_default(self, call: Call):
        if call.name == 'send_msg':
            return msg_sent(self.next_ack())
        return OK

    def __getattr__(self, name):
        if name.startswith('_'):
            raise AttributeError(name)

        async def command(*args, **kwargs):
            call = Call(name, args, kwargs)
            self.calls.append(call)
            if name in APPSTART_SETTERS:
                # As the library does; the reply of it plays no part here
                self.calls.append(Call('send_appstart', ()))
            queued = self._queued.get(name)
            if queued:
                reply = queued.pop(0)
            elif name in self._defaults:
                reply = self._defaults[name]
            else:
                reply = self._builtin_default
            if isinstance(reply, BaseException):
                raise reply
            if callable(reply) and not isinstance(reply, Event):
                reply = reply(call)
            return reply
        command.__name__ = name
        return command


class FakeMeshCore:
    """Stands in for ``meshcore.MeshCore`` as ``DeviceManager.mc``."""

    def __init__(self, clock: FakeClock):
        self.commands = FakeCommands()
        self.dispatcher = FakeDispatcher(clock)
        self.contacts: Dict[str, dict] = {}
        self.pending_contacts: Dict[str, dict] = {}
        self.self_info: Dict[str, Any] = {}
        self.ensure_contacts_calls: List[dict] = []
        self.contacts_dirty = False   # read by DeviceManager._on_advertisement

    def subscribe(self, event_type, callback, attribute_filters=None):
        return self.dispatcher.subscribe(event_type, callback, attribute_filters)

    def wait_for_event(self, event_type, attribute_filters=None, timeout=None):
        return self.dispatcher.wait_for_event(event_type, attribute_filters, timeout)

    def get_contact_by_key_prefix(self, prefix: str):
        prefix = (prefix or '').lower()
        for key, value in self.contacts.items():
            if key.lower().startswith(prefix):
                return value
        return None

    def get_contact_by_name(self, name: str):
        for value in self.contacts.values():
            if value.get('adv_name') == name:
                return value
        return None

    async def ensure_contacts(self, follow: bool = False):
        self.ensure_contacts_calls.append({'follow': follow})
        return True

    def add(self, c: dict) -> dict:
        self.contacts[c['public_key']] = c
        return c


# ----------------------------------------------------------------------------
# Socket.IO
# ----------------------------------------------------------------------------

@dataclass
class Emit:
    event: str
    data: Any
    namespace: Optional[str]
    kwargs: dict


def bus_for(socketio):
    """An EventBus wired as in create_app(), forwarding to ``socketio``
    (anything with emit(event, data, namespace=None))."""
    from app.events.bus import EventBus
    from app.web.wiring import wire_event_subscribers
    return wire_event_subscribers(EventBus(), socketio)


class FakeSocketIO:
    def __init__(self):
        self.emits: List[Emit] = []
        self._lock = threading.Lock()

    def emit(self, event, data=None, namespace=None, **kwargs):
        with self._lock:
            self.emits.append(Emit(event, data, namespace, kwargs))

    def events(self, name: Optional[str] = None) -> List[Any]:
        """Payloads of every emit called ``name`` (all emits' names if None)."""
        with self._lock:
            if name is None:
                return [e.event for e in self.emits]
            return [e.data for e in self.emits if e.event == name]

    def clear(self):
        with self._lock:
            self.emits.clear()


# ----------------------------------------------------------------------------
# Loop
# ----------------------------------------------------------------------------

class LoopThread:
    """A real asyncio loop in a daemon thread, the way DeviceManager runs it."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True,
                                        name='test-device-loop')
        self._thread.start()

    def run(self, coro, timeout: float = 10):
        """Run ``coro`` on the loop and return its result (blocks the test)."""
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def settle(self, keep=lambda: (), timeout: float = 10):
        """Wait until every task on the loop except those in ``keep`` is done."""
        async def _settle():
            me = asyncio.current_task()
            while True:
                others = [t for t in asyncio.all_tasks()
                          if t is not me and t not in keep() and not t.done()]
                if not others:
                    return
                await asyncio.wait(others, timeout=timeout)
        return self.run(_settle(), timeout)

    def close(self):
        async def _cancel_all():
            me = asyncio.current_task()
            tasks = [t for t in asyncio.all_tasks() if t is not me]
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            self.run(_cancel_all(), timeout=5)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self._thread.join(timeout=5)
            self.loop.close()


# ----------------------------------------------------------------------------
# DeviceManager harness
# ----------------------------------------------------------------------------

SELF_PUBKEY = '9cebbd27' + '00' * 28
DEVICE_NAME = 'MarWoj'


def service_modules():
    """Every app.services module that uses ``time`` or ``asyncio`` (they get the fake clock)."""
    import importlib
    import pkgutil
    import app.services
    found = []
    for info in pkgutil.iter_modules(app.services.__path__):
        module = importlib.import_module(f'app.services.{info.name}')
        if hasattr(module, 'time') or hasattr(module, 'asyncio'):
            found.append(module)
    return found


class DeviceHarness:
    """A real DeviceManager on a fake radio, connected, handlers subscribed.

    ``receive(event)`` delivers a push from the "firmware" through the real
    dispatcher and waits until every handler and task it started is done.
    """

    def __init__(self, db, monkeypatch, config=None):
        import app.device_manager as dm_module
        from app.config import Config

        self.db = db
        self.clock = FakeClock()
        self.clock.install(monkeypatch, dm_module)
        import app.radio.gateway as gateway_module
        self.clock.install(monkeypatch, gateway_module)   # reconnect/liveness moved there (R3)
        for module in service_modules():                   # R7+: services keep their own time/asyncio
            self.clock.install(monkeypatch, module)
        self.socketio = FakeSocketIO()
        self.bus = bus_for(self.socketio)
        self.mc = FakeMeshCore(self.clock)
        self.mc.self_info = {'name': DEVICE_NAME, 'public_key': SELF_PUBKEY}
        self.loop = LoopThread()
        self.config = config or Config({'MC_DEVICE_NAME': 'auto'})
        self.dm = dm_module.DeviceManager(self.config, db, self.bus)
        self.dm.mc = self.mc
        self.dm._loop = self.loop.loop
        self.dm._connected = True
        self.dm._device_name = DEVICE_NAME
        self.dm._self_info = dict(self.mc.self_info)
        self.loop.run(self.mc.dispatcher.start())
        self.loop.run(self.dm._subscribe_events())

    # -- shortcuts ---------------------------------------------------------

    @property
    def commands(self) -> FakeCommands:
        return self.mc.commands

    @property
    def dispatcher(self) -> FakeDispatcher:
        return self.mc.dispatcher

    def receive(self, *events: Event):
        async def _deliver():
            for event in events:
                await self.dispatcher.dispatch(event)
            await self.dispatcher.settle()
        self.loop.run(_deliver())
        self.settle()

    def settle(self):
        """Wait for every task on the loop (handlers, retry tasks, backfills)."""
        self.loop.settle(keep=lambda: {self.dispatcher._task})

    def wait(self, future, timeout: float = 10):
        """Result of a concurrent future from run_coroutine_threadsafe (e.g. a retry task)."""
        return future.result(timeout)

    def close(self):
        try:
            self.loop.run(self.dispatcher.stop(), timeout=5)
        except Exception:
            pass
        self.loop.close()
