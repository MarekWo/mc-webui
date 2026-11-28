"""Long-running radio operations with ids (stage 3, R8; grows into R15).

An operation is one call that may wait on the mesh for a long time (a
repeater login, a CLI command, a status request). It gets an id at start,
and its state changes are published on the event bus:

- ``operation.started``, ``operation.progress``, ``operation.finished``
- payload: ``{id, kind, target, state, created_at, finished_at, error,
  error_type}`` plus ``info`` for progress. Never the result or command
  text: those may hold passwords (``password <pw>``, ``get guest.password``)
  and the bus will be forwarded to clients (R16).

The 2.x routes use ``run()``: start and wait on the request thread, so their
timing and answers are unchanged. /api/v1 will use ``submit()`` and return
the id at once (ADR-003 section 1).

In memory only. Running operations are never dropped (the repeater lock
bounds how many can run); finished ones are kept up to ``keep_finished``.
"""
import itertools
import logging
import threading
import time
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

RUNNING, SUCCEEDED, FAILED = 'running', 'succeeded', 'failed'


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
    done: threading.Event = field(default_factory=threading.Event, repr=False)

    def public(self) -> dict:
        """What may leave the process: no result."""
        return {'id': self.id, 'kind': self.kind, 'target': self.target, 'state': self.state,
                'created_at': self.created_at, 'finished_at': self.finished_at,
                'error': self.error, 'error_type': self.error_type}


class OperationRegistry:

    def __init__(self, publish: Optional[Callable] = None, keep_finished: int = 100):
        self._publish = publish
        self._keep = keep_finished
        self._lock = threading.Lock()        # guards _ops; never held across fn or publish
        self._ops: 'OrderedDict[str, Operation]' = OrderedDict()
        self._seq = itertools.count(1)

    # -- lifecycle -------------------------------------------------------

    def _start(self, kind: str, target: Optional[str]) -> Operation:
        op = Operation(id=f'{next(self._seq)}-{uuid.uuid4().hex[:12]}', kind=kind,
                       target=target, created_at=time.time())
        with self._lock:
            self._ops[op.id] = op
        self._emit('operation.started', op.public())
        return op

    def _finish(self, op: Operation, result=None, exc: Optional[BaseException] = None) -> None:
        with self._lock:
            op.finished_at = time.time()
            if exc is None:
                op.state, op.result = SUCCEEDED, result
            else:
                op.state, op.error, op.error_type = FAILED, str(exc), type(exc).__name__
            self._prune()
        op.done.set()
        self._emit('operation.finished', op.public())

    def _prune(self) -> None:
        finished = [i for i, o in self._ops.items() if o.state != RUNNING]
        for op_id in finished[:max(0, len(finished) - self._keep)]:
            del self._ops[op_id]

    def _emit(self, topic: str, payload: dict) -> None:
        if self._publish is None:
            return
        try:
            self._publish(topic, payload)
        except Exception as e:
            logger.warning(f"Could not publish {topic}: {e}")

    # -- API -------------------------------------------------------------

    def run(self, kind: str, target: Optional[str], fn: Callable[[Operation], Any]):
        """Run ``fn(op)`` on this thread as an operation; return its result or re-raise."""
        op = self._start(kind, target)
        try:
            result = fn(op)
        except BaseException as e:
            self._finish(op, exc=e)
            raise
        self._finish(op, result=result)
        return result

    def submit(self, kind: str, target: Optional[str], fn: Callable[[Operation], Any]) -> Operation:
        """Start ``fn(op)`` on its own daemon thread; return the operation at once."""
        op = self._start(kind, target)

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
        """Publish progress of a running operation (keep secrets out of ``info``)."""
        self._emit('operation.progress', {**op.public(), 'info': info})

    def _get(self, op_id: str) -> Optional[Operation]:
        with self._lock:
            return self._ops.get(op_id)

    def get(self, op_id: str) -> Optional[dict]:
        op = self._get(op_id)
        return op.public() if op else None

    def active(self) -> list:
        with self._lock:
            return [o.public() for o in self._ops.values() if o.state == RUNNING]
