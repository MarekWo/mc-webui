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
