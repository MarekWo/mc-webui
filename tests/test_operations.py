"""R8: the in-process operation registry (app/services/operations.py)."""
import threading

import pytest

from app.services.operations import OperationRegistry


def recorder():
    events = []
    return events, lambda topic, payload: events.append((topic, payload))


def test_run_publishes_started_then_finished_and_returns_the_result():
    events, publish = recorder()
    reg = OperationRegistry(publish)
    assert reg.run('repeater.status', 'ab', lambda op: {'secret': 'x'}) == {'secret': 'x'}
    assert [t for t, _ in events] == ['operation.started', 'operation.finished']
    started, finished = events[0][1], events[1][1]
    assert started['id'] == finished['id'] and started['state'] == 'running'
    assert finished['state'] == 'succeeded' and finished['error'] is None
    assert 'result' not in finished and 'secret' not in str(events)


def test_failure_is_recorded_and_re_raised():
    events, publish = recorder()
    reg = OperationRegistry(publish)
    with pytest.raises(KeyError):
        reg.run('repeater.cli', 'ab', lambda op: {}['missing'])
    finished = events[-1][1]
    assert finished['state'] == 'failed' and finished['error_type'] == 'KeyError'
    assert reg.get(finished['id'])['state'] == 'failed'


def test_ids_are_unique_and_finished_ones_are_bounded():
    reg = OperationRegistry(keep_finished=3)
    ids = [reg.run('k', None, lambda op: op.id) for _ in range(10)]
    assert len(set(ids)) == 10
    assert [reg.get(i) is not None for i in ids] == [False] * 7 + [True] * 3


def test_running_operations_are_never_pruned():
    reg = OperationRegistry(keep_finished=0)
    release = threading.Event()
    op = reg.submit('k', None, lambda op: release.wait(5))
    for _ in range(5):
        reg.run('k', None, lambda op: None)
    assert [a['id'] for a in reg.active()] == [op.id]
    release.set()
    assert reg.wait(op.id, 5).state == 'succeeded'


def test_submit_and_wait():
    reg = OperationRegistry()
    op = reg.submit('k', 't', lambda op: 42)
    assert reg.wait(op.id, 5).result == 42


def test_concurrent_runs():
    events, publish = recorder()
    reg = OperationRegistry(publish)
    threads = [threading.Thread(target=reg.run, args=('k', None, lambda op: None)) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert len(events) == 40 and reg.active() == []


def test_progress_and_no_bus():
    reg = OperationRegistry()          # no publish: a no-op
    reg.run('k', None, lambda op: reg.progress(op, field='name', status='ok'))
    events, publish = recorder()
    reg = OperationRegistry(publish)
    reg.run('k', None, lambda op: reg.progress(op, field='name'))
    assert events[1][0] == 'operation.progress' and events[1][1]['info'] == {'field': 'name'}


def test_a_failing_subscriber_does_not_break_the_operation():
    def publish(topic, payload):
        raise RuntimeError('subscriber')
    assert OperationRegistry(publish).run('k', None, lambda op: 1) == 1


# ---------------------------------------------------------------- R15

from app.services.operations import (CANCELLED, NotCancellable, OperationCancelled,  # noqa: E402
                                     TooManyOperations, to_jsonable)


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def test_finished_operations_expire_after_an_hour():
    clock = Clock()
    reg = OperationRegistry(clock=clock)
    old = reg.run('k', None, lambda op: 1)
    first = reg.list()[0]['id']
    clock.t += 3601
    assert reg.get(first) is None and old == 1


def test_history_is_capped():
    reg = OperationRegistry(keep_finished=3)
    for _ in range(5):
        reg.run('k', None, lambda op: None)
    assert len(reg.list()) == 3


def test_result_only_through_result_and_only_when_succeeded():
    events = []
    reg = OperationRegistry(publish=lambda t, p: events.append(p))
    reg.run('k', 't', lambda op: {'data': b'\x01\x02', 'pair': (1, 2)})
    op_id = reg.list()[0]['id']
    assert reg.get(op_id).get('result') is None
    assert reg.result(op_id)['result'] == {'data': '0102', 'pair': [1, 2]}
    assert all('result' not in p for p in events)
    with pytest.raises(ValueError):
        reg.run('k', None, lambda op: (_ for _ in ()).throw(ValueError()))
    failed = reg.list()[0]
    assert failed['error'] == 'ValueError'              # never empty
    assert reg.result(failed['id'])['result'] is None


def test_cancel_runs_the_hook_and_finishes_cancelled():
    reg = OperationRegistry()
    gate = threading.Event()

    def body(op):
        op.on_cancel(gate.set)
        gate.wait(5)
        op.check_cancelled()
        return 'not reached'
    op = reg.submit('slow', None, body, cancellable=True)
    reg.cancel(op.id)
    reg.wait(op.id, 5)
    assert reg.get(op.id)['state'] == CANCELLED
    assert reg.cancel(op.id)['state'] == CANCELLED        # idempotent


def test_cancel_errors():
    reg = OperationRegistry()
    with pytest.raises(LookupError):
        reg.cancel('nope')
    gate = threading.Event()
    op = reg.submit('k', None, lambda op: gate.wait(5))
    with pytest.raises(NotCancellable):
        reg.cancel(op.id)
    gate.set()


def test_submit_caps():
    reg = OperationRegistry(max_running=2, max_per_kind=1)
    gate = threading.Event()
    reg.submit('a', None, lambda op: gate.wait(5))
    with pytest.raises(TooManyOperations):
        reg.submit('a', None, lambda op: None)
    reg.submit('b', None, lambda op: gate.wait(5))
    with pytest.raises(TooManyOperations):
        reg.submit('c', None, lambda op: None)
    reg.run('a', None, lambda op: None)                # run() is never capped (2.x)
    gate.set()


def test_journal_hook_only_for_submitted():
    seen = []
    reg = OperationRegistry()
    reg.on_finished = seen.append
    reg.run('k', None, lambda op: 1)
    op = reg.submit('k', 'x', lambda op: 2)
    reg.wait(op.id, 5)
    assert [p['id'] for p in seen] == [op.id] and 'result' not in seen[0]


def test_large_result_is_truncated():
    reg = OperationRegistry()
    reg.run('k', None, lambda op: 'x' * 100000)
    assert reg.result(reg.list()[0]['id'])['result'] == {'truncated': True}


def test_to_jsonable_handles_odd_values():
    import enum
    from dataclasses import dataclass

    class E(enum.Enum):
        A = 3

    @dataclass
    class D:
        x: int
    assert to_jsonable({1: {E.A, }, 'd': D(1), 'o': object}) == {'1': [3], 'd': {'x': 1}, 'o': str(object)}


def test_operation_cancelled_inside_run_is_cancelled_state():
    reg = OperationRegistry()
    with pytest.raises(OperationCancelled):
        reg.run('k', None, lambda op: (_ for _ in ()).throw(OperationCancelled()))
    assert reg.list()[0]['state'] == CANCELLED
