"""app.events.bus: synchronous in-process publish/subscribe (R2)."""
import threading

from app.events.bus import EventBus


def recorder():
    got = []
    return got, lambda topic, payload: got.append((topic, payload))


def test_delivers_in_subscription_order_with_the_same_payload():
    bus = EventBus()
    order = []
    bus.subscribe(lambda t, p: order.append(('a', t, p)))
    bus.subscribe(lambda t, p: order.append(('b', t, p)))
    payload = {'x': 1}
    bus.publish('ev', payload)
    assert order == [('a', 'ev', payload), ('b', 'ev', payload)]
    assert order[0][2] is payload


def test_topic_filter():
    bus = EventBus()
    got, cb = recorder()
    bus.subscribe(cb, topics=['wanted'])
    bus.publish('other', 1)
    bus.publish('wanted', 2)
    assert got == [('wanted', 2)]


def test_unsubscribe():
    bus = EventBus()
    got, cb = recorder()
    sub = bus.subscribe(cb)
    bus.publish('a')
    sub.unsubscribe()
    bus.publish('b')
    assert got == [('a', None)]


def test_a_failing_subscriber_does_not_stop_the_others(capsys):
    bus = EventBus()
    got, cb = recorder()

    def boom(topic, payload):
        raise RuntimeError('subscriber broke')
    bus.subscribe(boom)
    bus.subscribe(cb)
    bus.publish('ev', 1)          # must not raise
    assert got == [('ev', 1)]
    assert 'subscriber broke' in capsys.readouterr().err


def test_publish_from_another_thread_runs_on_that_thread():
    bus = EventBus()
    seen = []
    bus.subscribe(lambda t, p: seen.append(threading.current_thread().name))
    t = threading.Thread(target=bus.publish, args=('ev',), name='publisher')
    t.start()
    t.join()
    assert seen == ['publisher']


def test_publish_during_delivery():
    bus = EventBus()
    got, cb = recorder()

    def relay(topic, payload):
        if topic == 'first':
            bus.publish('second', payload)
    bus.subscribe(relay)
    bus.subscribe(cb)
    bus.publish('first', 1)
    assert got == [('second', 1), ('first', 1)]


def test_subscribing_during_delivery_takes_effect_next_time():
    bus = EventBus()
    got, cb = recorder()
    bus.subscribe(lambda t, p: bus.subscribe(cb) if t == 'one' else None)
    bus.publish('one')
    assert got == []
    bus.publish('two')
    assert got == [('two', None)]


def test_an_empty_bus_is_truthy():
    assert EventBus()
