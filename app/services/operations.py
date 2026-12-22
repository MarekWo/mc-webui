"""Long-running radio operations with ids (stage 3, R8; R15).

An operation is one call that may wait on the mesh for a long time (a trace,
a telemetry request, a repeater login, a CLI command). It gets an id at
start, and its state changes are published on the event bus:

- ``operation.started``, ``operation.progress``, ``operation.finished``
- payload: ``{id, kind, target, state, created_at, finished_at, error,
  error_type, cancellable}`` plus ``info`` for progress. Never the result or
  command text: those may hold passwords and the bus reaches clients (R16).

The 2.x routes use ``run()``: start and wait on the request thread, so their
timing and answers are unchanged. /api/v1 uses ``submit()`` and returns the
id at once (ADR-003 section 1); the result is read with ``result(id)``.

In memory only (Marek, 2026-11-29): finished operations are kept for an hour
and at most 500 of them; after a restart an id is unknown and the client
treats the operation as lost. Running operations are never dropped.
"""
import base64
import dataclasses
import itertools
import json
import logging
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional

logger = logging.getLogger(__name__)

RUNNING, SUCCEEDED, FAILED, CANCELLED = 'running', 'succeeded', 'failed', 'cancelled'

MAX_RESULT_BYTES = 64 * 1024
# A failed sensitive operation (a CLI command) may echo its command or reply
# in the error; it reaches GET and the WebSocket, so only the class is kept.
SENSITIVE_ERROR = 'failed (details are not kept for this operation)'


class OperationCancelled(Exception):
    """Raised inside an operation that was cancelled."""


class NotCancellable(ValueError):
    pass


class TooManyOperations(Exception):
    """Too many operations running (in total or of one kind)."""


def to_jsonable(value, _depth=0):
    """Make a result JSON-safe: bytes as hex, tuples/sets as lists,
    dataclasses as dicts, anything else unknown as its string."""
    if _depth > 20:
        return str(value)
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    if isinstance(value, dict):
        return {str(k): to_jsonable(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_jsonable(v, _depth + 1) for v in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return to_jsonable(dataclasses.asdict(value), _depth + 1)
    if hasattr(value, 'value') and hasattr(value, 'name'):      # enums
        return to_jsonable(value.value, _depth + 1)
    return str(value)


@dataclass
class Operation:
    id: str
    kind: str
    target: Optional[str]
    state: str = RUNNING
    created_at: float = 0.0
    finished_at: Optional[float] = None
    result: Any = None
    error: Optional[str] = None
    error_type: Optional[str] = None
    cancellable: bool = False
    sensitive: bool = False
    journal: bool = False
    started_by: Optional[str] = None
    expect: Any = None              # app/services/sends.py Expected: what the request saw
    authorised: Any = None          # () -> bool: may whoever started it still do so
    cancel_requested: bool = False
    last_progress: Optional[dict] = None
    done: threading.Event = field(default_factory=threading.Event, repr=False)
    _cancel_hooks: List[Callable[[], Any]] = field(default_factory=list, repr=False)

    def public(self) -> dict:
        """What may leave the process: no result."""
        return {'id': self.id, 'kind': self.kind, 'target': self.target, 'state': self.state,
                'created_at': self.created_at, 'finished_at': self.finished_at,
                'error': self.error, 'error_type': self.error_type,
                'cancellable': self.cancellable}

    def on_cancel(self, hook: Callable[[], Any]) -> None:
        """Register what stops this operation's wait (e.g. a future's cancel).
        Runs at once when cancel was already requested."""
        self._cancel_hooks.append(hook)
        if self.cancel_requested:
            _call_quietly(hook)

    def check_cancelled(self) -> None:
        if self.cancel_requested:
            raise OperationCancelled(f'{self.kind} cancelled')


def _call_quietly(hook):
    try:
        hook()
    except Exception as e:
        logger.debug(f"cancel hook failed: {e}")


class OperationRegistry:

    def __init__(self, publish: Optional[Callable] = None, keep_finished: int = 500,
                 max_age: float = 3600.0, max_running: int = 16, max_per_kind: int = 4,
                 clock: Optional[Callable[[], float]] = None):
        self._publish = publish
        self._keep = keep_finished
        self._max_age = max_age
        self._max_running = max_running
        self._max_per_kind = max_per_kind
        self._clock = clock
        self._lock = threading.Lock()        # guards _ops; never held across fn or publish
        self._ops: 'OrderedDict[str, Operation]' = OrderedDict()
        self._seq = itertools.count(1)
        self.on_finished: Optional[Callable[[dict], Any]] = None

    def _now(self) -> float:
        return self._clock() if self._clock else time.time()

    # -- lifecycle -------------------------------------------------------

    def _start(self, kind, target, *, cancellable=False, sensitive=False, journal=False,
               started_by=None, limit=False, expect=None, exclusive=False,
               authorised=None) -> Operation:
        op = Operation(id=f'{next(self._seq)}-{uuid.uuid4().hex[:12]}', kind=kind,
                       target=target, created_at=self._now(), cancellable=cancellable,
                       sensitive=sensitive, journal=journal, started_by=started_by,
                       expect=expect, authorised=authorised)
        with self._lock:
            if limit:
                running = [o for o in self._ops.values() if o.state == RUNNING]
                if len(running) >= self._max_running:
                    raise TooManyOperations(f'{len(running)} operations are running')
                if sum(1 for o in running if o.kind == kind) >= self._max_per_kind:
                    raise TooManyOperations(f'too many {kind} operations are running')
                if exclusive and any(o.kind == kind and o.target == target for o in running):
                    raise TooManyOperations(f'a {kind} operation is running for this target')
            self._ops[op.id] = op
        self._emit('operation.started', op.public())
        return op

    def _finish(self, op: Operation, result=None, exc: Optional[BaseException] = None) -> None:
        # A cancelled wait surfaces as OperationCancelled, CancelledError, or
        # whatever the interrupted call raised once cancel was requested.
        cancelled = exc is not None and (
            isinstance(exc, OperationCancelled) or type(exc).__name__ == 'CancelledError'
            or op.cancel_requested)
        with self._lock:
            op.finished_at = self._now()
            if exc is None:
                op.state, op.result = SUCCEEDED, self._store_result(result)
            elif cancelled:
                op.state, op.error, op.error_type = CANCELLED, 'cancelled', 'OperationCancelled'
            else:
                text = SENSITIVE_ERROR if op.sensitive else (str(exc) or type(exc).__name__)
                op.state, op.error, op.error_type = FAILED, text, type(exc).__name__
            self._prune()
        op.done.set()
        public = op.public()
        self._emit('operation.finished', public)
        if op.journal and self.on_finished is not None:
            try:
                self.on_finished(public)
            except Exception as e:
                logger.warning(f"operation.finished journal failed: {e}")

    @staticmethod
    def _store_result(result):
        value = to_jsonable(result)
        try:
            if len(json.dumps(value)) > MAX_RESULT_BYTES:
                return {'truncated': True}
        except (TypeError, ValueError):
            return {'unserialisable': True}
        return value

    def _prune(self) -> None:
        now = self._now()
        finished = [i for i, o in self._ops.items() if o.state != RUNNING]
        old = {i for i in finished if now - (self._ops[i].finished_at or now) > self._max_age}
        extra = finished[:max(0, len(finished) - self._keep)]
        for op_id in old.union(extra):
            del self._ops[op_id]

    def _emit(self, topic: str, payload: dict) -> None:
        if self._publish is None:
            return
        try:
            self._publish(topic, payload)
        except Exception as e:
            logger.warning(f"Could not publish {topic}: {e}")

    # -- API -------------------------------------------------------------

    def run(self, kind: str, target: Optional[str], fn: Callable[[Operation], Any], *,
            cancellable: bool = False, sensitive: bool = False, journal: bool = False):
        """Run ``fn(op)`` on this thread as an operation; return its result or re-raise."""
        op = self._start(kind, target, cancellable=cancellable, sensitive=sensitive,
                         journal=journal)
        try:
            result = fn(op)
        except BaseException as e:
            self._finish(op, exc=e)
            raise
        self._finish(op, result=result)
        return result

    def submit(self, kind: str, target: Optional[str], fn: Callable[[Operation], Any], *,
               cancellable: bool = False, sensitive: bool = False, journal: bool = True,
               started_by: Optional[str] = None, expect=None,
               exclusive: bool = False,
               authorised: Optional[Callable[[], bool]] = None) -> Operation:
        """Start ``fn(op)`` on its own daemon thread; return the operation at
        once. Refuses with TooManyOperations past the caps; ``exclusive``: also
        while one of this kind runs for the same target."""
        op = self._start(kind, target, cancellable=cancellable, sensitive=sensitive,
                         journal=journal, started_by=started_by, limit=True, expect=expect,
                         exclusive=exclusive, authorised=authorised)

        def body():
            try:
                result = fn(op)
            except BaseException as e:
                self._finish(op, exc=e)
            else:
                self._finish(op, result=result)
        threading.Thread(target=body, name=f'op-{kind}', daemon=True).start()
        return op

    def wait(self, op_id: str, timeout: Optional[float] = None) -> Optional[Operation]:
        op = self._get(op_id)
        if op is not None:
            op.done.wait(timeout)
        return op

    def progress(self, op: Operation, **info) -> None:
        """Publish progress of a running operation (keep secrets out of ``info``)
        and keep the last one for who polls or comes back (T30)."""
        op.last_progress = info
        self._emit('operation.progress', {**op.public(), 'info': info})

    def cancel(self, op_id: str) -> dict:
        """Ask a running operation to stop. Unknown id -> LookupError; not
        cancellable -> NotCancellable; already finished -> its state as is."""
        op = self._get(op_id)
        if op is None:
            raise LookupError(f'No operation {op_id}')
        if op.state != RUNNING:
            return op.public()
        if not op.cancellable:
            raise NotCancellable(f'{op.kind} cannot be cancelled')
        op.cancel_requested = True
        for hook in list(op._cancel_hooks):
            _call_quietly(hook)
        return op.public()

    def _get(self, op_id: str) -> Optional[Operation]:
        with self._lock:
            self._prune()
            return self._ops.get(op_id)

    def get(self, op_id: str) -> Optional[dict]:
        op = self._get(op_id)
        return op.public() if op else None

    def operation(self, op_id: str) -> Optional[Operation]:
        """The live object (for the web layer: started_by, sensitive)."""
        return self._get(op_id)

    def result(self, op_id: str) -> Optional[dict]:
        """Public fields, the last progress and the result (None unless succeeded)."""
        op = self._get(op_id)
        if op is None:
            return None
        return {**op.public(), 'progress': op.last_progress,
                'result': op.result if op.state == SUCCEEDED else None}

    def list(self, kind: Optional[str] = None, state: Optional[str] = None) -> list:
        with self._lock:
            self._prune()
            ops = list(self._ops.values())
        ops.reverse()
        return [o.public() for o in ops
                if (kind is None or o.kind == kind) and (state is None or o.state == state)]

    def active(self) -> list:
        with self._lock:
            return [o.public() for o in self._ops.values() if o.state == RUNNING]
