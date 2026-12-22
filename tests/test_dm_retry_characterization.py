"""
Characterization of the DM send + retry engine (v3 stage 2, audit T7).

Freezes what DeviceManager.send_dm(), _dm_retry_task(), _on_ack(),
_on_path_update() and _confirm_delivery() do today, so stage 3 (R11) can
rebuild the engine as a service and see every behaviour it changes. Tests
marked pinned_bug assert behaviour docs/v3/audit.md calls wrong (D11 and
section 2 "The DM retry engine"); R11 is expected to flip those on purpose.

How it runs: a real DeviceManager on the fake radio of tests/fakes.py. The
retry task runs on a real event loop thread, exactly as in production; waits
for an ACK and asyncio.sleep() run on virtual time, so an unanswered wait
returns at once and only records its timeout. An ACK a test "sends" goes
through meshcore's real dispatcher, so _on_ack and the retry task's own wait
race the way they do on the radio (Python 3.11 asyncio.wait_for semantics).

Defaults pinned here (dm_retry_settings unset): direct_max_retries 3,
direct_flood_retries 1, flood_max_retries 3, direct_interval 30 s,
flood_interval 60 s, grace_period 60 s. The fake firmware suggests a 10 s
timeout, so every wait is max(10 * 1.2, interval) = the interval.

Run: python -m pytest tests/test_dm_retry_characterization.py -v
"""

import asyncio
import threading

import pytest

pytest.importorskip('meshcore', reason='app.device_manager needs the meshcore lib')

from app.device_manager import DeviceManager  # noqa: E402
from tests.fakes import LOST, ack, contact, msg_sent, path_update  # noqa: E402

pytestmark = [pytest.mark.characterization]

PUB = 'b1' * 32
OTHER = 'c2' * 32
TEXT = 'hello'


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------

def add_contact(device, db, *, out_path='', out_path_len=-1, hash_mode=0,
                configured=(), no_auto_flood=False, pubkey=PUB):
    """Contact on the device (mc.contacts) and in the DB, with configured paths.

    configured: [(path_hex, hash_size, is_primary), ...] in sort order.
    """
    c = device.mc.add(contact(pubkey, 'Kosu', out_path=out_path, out_path_len=out_path_len,
                              out_path_hash_mode=hash_mode))
    db.upsert_contact(pubkey, name='Kosu', source='device')
    for i, (path_hex, hash_size, primary) in enumerate(configured):
        db.add_contact_path(pubkey, path_hex, hash_size=hash_size, label=f'p{i}',
                            is_primary=primary)
    if no_auto_flood:
        db.set_contact_no_auto_flood(pubkey, True)
    return c


def send(device, pubkey=PUB, text=TEXT):
    """send_dm() from the test thread, as a Flask route calls it.

    Holds the retry task at its first wait until send_dm() has returned, so
    the task cannot finish (virtual time is instant) before send_dm stores it
    in _retry_tasks. On the radio the first wait lasts 30-60 s.
    """
    gate = threading.Event()
    scripted = device.dispatcher._answers.get(1)

    async def hold(wait):
        await asyncio.get_running_loop().run_in_executor(None, gate.wait, 5)
        return scripted(wait) if scripted else None

    device.dispatcher.answer(1, hold)
    result = device.dm.send_dm(pubkey, text)
    task = device.dm._retry_tasks.get(result.get('id'))
    gate.set()
    return result, task


def run(device, pubkey=PUB, text=TEXT):
    """Send, let the retry task run to its end, return (dm_id, task)."""
    result, task = send(device, pubkey, text)
    assert result['success'], result
    try:
        device.wait(task)
    except BaseException:
        pass  # cancelled / raised: the test inspects the task
    device.settle()
    return result['id'], task


def attempts(device):
    return [c.kwargs['attempt'] for c in device.commands.called('send_msg')]


def timeouts(device):
    return [w.timeout for w in device.dispatcher.waits]


def path_changes(device):
    return [(c.args[1], c.kwargs.get('path_hash_mode'))
            for c in device.commands.called('change_contact_path')]


def status_attempts(device):
    return [(e['attempt'], e['max_attempts']) for e in device.socketio.events('dm_retry_status')]


def acks_rows(db):
    with db._connect() as conn:
        return [dict(r) for r in conn.execute(
            'SELECT expected_ack, route_type, dm_id FROM acks ORDER BY id')]


def code(device, n):
    """expected_ack of the n-th send_msg (1-based): attempt n-1."""
    return device.commands.ack_code(n)


# ================================================================
# send_dm(): the synchronous part
# ================================================================

class TestSendDm:
    def test_not_connected(self, device, db):
        device.dm._connected = False
        assert device.dm.send_dm(PUB, TEXT) == {'success': False, 'error': 'Device not connected',
                                                'error_kind': 'not_connected'}
        assert device.commands.calls == []

    def test_contact_not_on_device(self, device, db):
        result = device.dm.send_dm(PUB, TEXT)
        assert result == {'success': False,
                          'error': f'Contact not on device. Re-add {PUB[:12]}... via Contacts page.',
                          'error_kind': 'not_on_device'}
        assert device.commands.calls == []
        assert db.get_dm_by_id(1) is None

    def test_key_prefix_resolves_to_the_full_key(self, device, db):
        """Was pinned_bug new-dm-key-prefix (the prefix was stored and failed
        the contacts foreign key after the DM had gone out); fixed on dev
        (3668921): the prefix is resolved to the full key before sending."""
        add_contact(device, db)
        result, task = send(device, pubkey=PUB[:12])
        assert result['success'] is True
        assert attempts(device) == [0]
        assert db.get_dm_by_id(result['id'])['contact_pubkey'] == PUB
        device.wait(task)

    def test_error_reply_stores_nothing_and_reports_the_reason(self, device, db):
        add_contact(device, db)
        device.commands.reply('send_msg', LOST)
        result = device.dm.send_dm(PUB, TEXT)
        # since f23b79d the ERROR reason reaches the caller (was an empty detail)
        assert result == {'success': False,
                          'error': 'Device error sending DM: device not responding (timeout)',
                          'error_kind': 'timeout', 'timed_out': True}
        assert db.get_dm_by_id(1) is None
        assert device.dm._retry_tasks == {}

    def test_exception_is_returned_as_error(self, device, db):
        add_contact(device, db)
        device.commands.reply('send_msg', ConnectionError('link down'))
        assert device.dm.send_dm(PUB, TEXT) == {'success': False, 'error': 'link down',
                                                'error_kind': 'exception'}

    def test_happy_path_row_ack_mapping_and_task(self, device, db):
        add_contact(device, db)
        # hold the task at its first wait until the in-flight state is checked
        gate = threading.Event()

        async def hold(wait):
            await asyncio.get_running_loop().run_in_executor(None, gate.wait, 5)
        device.dispatcher.answer(1, hold)
        result = device.dm.send_dm(PUB, TEXT)
        task = device.dm._retry_tasks.get(result['id'])

        assert result == {'success': True, 'message': 'DM sent', 'id': 1,
                          'expected_ack': code(device, 1)}
        call = device.commands.called('send_msg')[0]
        assert call.args == (device.mc.contacts[PUB], TEXT)
        assert call.kwargs == {'timestamp': int(device.clock.START), 'attempt': 0}
        row = db.get_dm_by_id(1)
        assert row['direction'] == 'out'
        assert row['content'] == TEXT
        assert row['timestamp'] == int(device.clock.START)
        assert row['expected_ack'] == code(device, 1)
        assert row['delivery_status'] is None
        assert device.dm._pending_acks[code(device, 1)] == 1
        assert task is not None
        gate.set()
        device.wait(task)

    def test_no_expected_ack_means_no_initial_wait(self, device, db):
        add_contact(device, db)
        device.commands.reply('send_msg', _no_ack())
        dm_id, _ = run(device)
        # initial ACK wait skipped; flood retries still run (S1)
        assert attempts(device) == [0, 1, 2, 3]
        assert len(device.dispatcher.waits) == 3
        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'failed'


def _no_ack():
    from meshcore.events import Event, EventType
    return Event(EventType.MSG_SENT, {'type': 0, 'expected_ack': b'', 'suggested_timeout': 10000})


# ================================================================
# Exhaustion in the four scenarios
# ================================================================

class TestScenariosToExhaustion:
    def test_s1_no_path_no_configured_paths_floods(self, device, db):
        add_contact(device, db)
        dm_id, _ = run(device)

        assert attempts(device) == [0, 1, 2, 3]
        assert timeouts(device) == [60, 60, 60, 60]
        assert [w.code for w in device.dispatcher.waits] == [code(device, n) for n in (1, 2, 3, 4)]
        assert 'reset_path' not in device.commands.names()
        assert status_attempts(device) == [(1, 4), (2, 4), (3, 4), (4, 4)]
        assert device.socketio.events('dm_retry_failed') == [
            {'dm_id': dm_id, 'expected_ack': code(device, 1), 'attempt': 4, 'max_attempts': 4}]
        row = db.get_dm_by_id(dm_id)
        assert row['delivery_status'] == 'failed'
        assert (row['delivery_attempt'], row['delivery_max_attempts'], row['delivery_path']) == (4, 4, '')
        # every attempt reuses the first timestamp (receiver dedup)
        assert {c.kwargs['timestamp'] for c in device.commands.called('send_msg')} == {
            int(device.clock.START)}

    def test_exhaustion_epilogue_grace_period_then_cleanup(self, device, db):
        add_contact(device, db)
        dm_id, _ = run(device)

        assert device.clock.sleeps == [60]           # grace period
        assert device.dm._pending_acks == {}          # cleaned after the grace period
        assert device.dm._retry_tasks == {}
        assert device.dm._retry_context == {}

    def test_s2_path_no_configured_paths_direct_then_flood(self, device, db):
        add_contact(device, db, out_path='a1b2', out_path_len=2)
        dm_id, _ = run(device)

        assert attempts(device) == [0, 1, 2, 3, 4]
        assert timeouts(device) == [30, 30, 30, 30, 60]
        assert device.commands.names() == ['send_msg'] * 4 + ['reset_path', 'send_msg']
        assert status_attempts(device) == [(n, 5) for n in range(1, 6)]
        row = db.get_dm_by_id(dm_id)
        assert (row['delivery_status'], row['delivery_attempt'], row['delivery_max_attempts']) == (
            'failed', 5, 5)

    def test_s2_no_auto_flood_skips_the_flood_fallback(self, device, db):
        add_contact(device, db, out_path='a1b2', out_path_len=2, no_auto_flood=True)
        dm_id, _ = run(device)

        assert attempts(device) == [0, 1, 2, 3]
        assert 'reset_path' not in device.commands.names()
        assert status_attempts(device)[-1] == (4, 4)

    def test_a_zero_hop_path_is_a_path(self, device, db):
        # live 2026-12-01: taken for "no path", it was tried direct every 60 s
        # and never flooded (2.x still does)
        add_contact(device, db, out_path='', out_path_len=0)
        run(device)
        assert timeouts(device) == [30, 30, 30, 30, 60]
        assert device.commands.names() == ['send_msg'] * 4 + ['reset_path', 'send_msg']

    def test_a_zero_hop_path_without_auto_flood_stays_direct(self, device, db):
        add_contact(device, db, out_path='', out_path_len=0, no_auto_flood=True)
        run(device)
        assert attempts(device) == [0, 1, 2, 3]
        assert 'reset_path' not in device.commands.names()

    def test_a_zero_hop_path_with_configured_paths(self, device, db):
        add_contact(device, db, out_path='', out_path_len=0, configured=[('aa', 1, True)])
        run(device)
        # 1 + 3 direct, 1 path x 3, 3 flood
        assert timeouts(device) == [30] * 7 + [60] * 3
        assert path_changes(device) == [('aa', 0), ('aa', 0)]   # rotation, then restore

    def test_s3_flood_first_then_rotation_then_restore_primary(self, device, db):
        add_contact(device, db, configured=[('aa', 1, True), ('bbcc', 2, False)])
        dm_id, _ = run(device)

        # 1 initial + 3 flood + 2 paths x 3 direct = 10
        assert attempts(device) == list(range(10))
        assert timeouts(device) == [60, 60, 60, 60] + [30] * 6
        assert path_changes(device) == [('aa', 0), ('bbcc', 1), ('aa', 0)]  # last = restore
        names = device.commands.names()
        assert names == (['send_msg'] * 4 + ['change_contact_path'] + ['send_msg'] * 3
                         + ['change_contact_path'] + ['send_msg'] * 3 + ['change_contact_path'])
        assert status_attempts(device)[-1] == (10, 10)
        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'failed'

    def test_s3_no_auto_flood_is_ignored(self, device, db):
        add_contact(device, db, configured=[('aa', 1, True)], no_auto_flood=True)
        run(device)
        assert attempts(device) == list(range(7))  # 1 + 3 flood + 1 path x 3

    def test_s4_direct_rotation_with_dedup_then_flood(self, device, db):
        # current device path 'a1' equals configured primary 'a1': skipped in the rotation
        add_contact(device, db, out_path='a1', out_path_len=1,
                    configured=[('a1', 1, True), ('d4e5', 2, False)])
        dm_id, _ = run(device)

        # 1 + 3 direct + (2 paths - 1 deduped) x 3 + 3 flood = 10
        assert attempts(device) == list(range(10))
        assert timeouts(device) == [30] * 7 + [60] * 3
        assert path_changes(device) == [('d4e5', 1), ('a1', 0)]  # rotation, then restore
        names = device.commands.names()
        assert names == (['send_msg'] * 4 + ['change_contact_path'] + ['send_msg'] * 3
                         + ['reset_path'] + ['send_msg'] * 3 + ['change_contact_path'])
        assert status_attempts(device)[-1] == (10, 10)

    def test_s4_no_auto_flood(self, device, db):
        add_contact(device, db, out_path='a1', out_path_len=1,
                    configured=[('a1', 1, True), ('d4e5', 2, False)], no_auto_flood=True)
        run(device)
        assert attempts(device) == list(range(7))
        assert 'reset_path' not in device.commands.names()

    def test_settings_come_from_the_database(self, device, db):
        db.set_setting_json('dm_retry_settings', {'flood_max_retries': 1, 'flood_interval': 90,
                                                  'grace_period': 5})
        add_contact(device, db)
        run(device)
        assert attempts(device) == [0, 1]
        assert timeouts(device) == [90, 90]
        assert device.clock.sleeps == [5]

    def test_suggested_timeout_longer_than_the_interval_wins(self, device, db):
        add_contact(device, db, out_path='a1', out_path_len=1, no_auto_flood=True)
        device.commands.default('send_msg', lambda call: msg_sent(
            device.commands.next_ack(), suggested_timeout=50000))
        run(device)
        assert timeouts(device) == [60.0] * 4   # 50 s * 1.2 > 30 s

    def test_retry_send_errors_still_count_as_attempts(self, device, db):
        add_contact(device, db)
        device.commands.reply('send_msg', msg_sent(device.commands.next_ack()),
                              LOST, ConnectionError('x'))
        dm_id, _ = run(device)
        assert attempts(device) == [0, 1, 2, 3]
        # attempts 1 and 2 failed to send: no wait for them
        assert len(device.dispatcher.waits) == 2
        assert status_attempts(device)[-1] == (4, 4)
        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'failed'


# ================================================================
# Delivery confirmation
# ================================================================

class TestDelivery:
    def test_ack_on_the_initial_wait(self, device, db):
        add_contact(device, db)
        device.dispatcher.ack_wait(1)
        dm_id, task = run(device)

        assert attempts(device) == [0]
        row = db.get_dm_by_id(dm_id)
        assert row['delivery_status'] == 'delivered'
        assert (row['delivery_attempt'], row['delivery_max_attempts'], row['delivery_path']) == (1, 4, '')
        assert acks_rows(db) == [{'expected_ack': code(device, 1), 'route_type': '', 'dm_id': dm_id}]
        assert device.dm._pending_acks == {}
        assert device.dm._retry_tasks == {}
        assert device.clock.sleeps == [3.0]   # FLOOD delivery: delayed path backfill

    def test_one_ack_is_handled_by_on_ack_and_by_the_waiting_task(self, device, db):
        """Both the subscribed _on_ack and the task's own wait see the same ACK.

        Until R11 both confirmed it: two 'ack' emits with different payloads.
        Now the first confirmation wins in the database and the second
        changes nothing, so the page hears about it once.
        """
        add_contact(device, db)
        device.dispatcher.ack_wait(1)
        dm_id, task = run(device)

        assert device.socketio.events('ack') == [
            {'expected_ack': code(device, 1), 'dm_id': dm_id, 'snr': None, 'rssi': None,
             'route_type': ''},
        ]
        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'delivered'
        assert device.socketio.events('dm_delivered_info') == [
            {'dm_id': dm_id, 'attempt': 1, 'max_attempts': 4, 'path': '', 'hash_size': 1}]
        # _retry_tasks holds the concurrent.futures.Future of
        # run_coroutine_threadsafe: _on_ack's cancel() marks it cancelled at
        # once, although the coroutine went on to confirm the delivery.
        assert task.cancelled()

    def test_ack_on_a_retry_reports_that_attempt(self, device, db):
        add_contact(device, db, out_path='a1b2', out_path_len=2, hash_mode=0)
        device.dispatcher.ack_wait(3)
        dm_id, _ = run(device)

        assert attempts(device) == [0, 1, 2]
        row = db.get_dm_by_id(dm_id)
        assert row['delivery_status'] == 'delivered'
        assert (row['delivery_attempt'], row['delivery_max_attempts'], row['delivery_path'],
                row['delivery_path_hash_size']) == (3, 5, 'a1b2', 1)
        # the ack row is stored under the retry's code; the emit carries the original one
        assert acks_rows(db) == [{'expected_ack': code(device, 3), 'route_type': '', 'dm_id': dm_id}]
        assert {e['expected_ack'] for e in device.socketio.events('ack')} == {code(device, 1)}

    def test_ack_during_rotation_restores_the_primary_path(self, device, db):
        add_contact(device, db, configured=[('aa', 1, True), ('bbcc', 2, False)])
        device.dispatcher.ack_wait(8)          # 1st try on the second configured path
        dm_id, _ = run(device)

        assert path_changes(device) == [('aa', 0), ('bbcc', 1), ('aa', 0)]
        row = db.get_dm_by_id(dm_id)
        assert (row['delivery_status'], row['delivery_attempt'], row['delivery_path'],
                row['delivery_path_hash_size']) == ('delivered', 8, 'bbcc', 2)

    def test_ack_for_an_earlier_code_cancels_the_task_and_writes_delivered(self, device, db):
        """The ACK for attempt 1 arrives while the task waits for attempt 2's code.

        Only _on_ack sees it. Was pinned_bug D11: delivery_status stayed NULL
        ('delivered' was written only by _confirm_delivery). R11: one
        confirmation function writes it, whoever confirms.
        """
        add_contact(device, db)
        device.dispatcher.answer(2, lambda w: ack(code(device, 1)))
        dm_id, task = run(device)

        assert task.cancelled() or task.result(0) is None
        row = db.get_dm_by_id(dm_id)
        assert row['delivery_status'] == 'delivered'
        assert (row['delivery_attempt'], row['delivery_max_attempts']) == (2, 4)
        assert acks_rows(db) == [{'expected_ack': code(device, 1), 'route_type': '', 'dm_id': dm_id}]
        assert device.socketio.events('dm_retry_failed') == []
        assert device.dm._pending_acks == {}

    def test_cancel_during_rotation_restores_the_primary_path(self, device, db):
        """A cancel (here: ACK of an earlier code via _on_ack) still restores.

        Was pinned_bug audit-2-no-finally (the contact stayed on the configured
        path it was switched to); R11 restores in a finally.
        """
        add_contact(device, db, configured=[('aa', 1, True), ('bbcc', 2, False)])
        device.dispatcher.answer(8, lambda w: ack(code(device, 1)))
        dm_id, task = run(device)

        assert task.cancelled()
        assert path_changes(device) == [('aa', 0), ('bbcc', 1), ('aa', 0)]
        assert db.get_dm_retry(dm_id)['path_rotated'] == 0

    def test_path_update_confirms_and_writes_delivered(self, device, db):
        """PATH_UPDATE for the contact while a DM is pending counts as delivery.

        meshcore 2.3.19 sends PATH_UPDATE with the public key only, so the
        'discovered path' is always empty: delivery info keeps the context's
        hash size, the path stays '' and a delayed backfill is scheduled.
        Was pinned_bug D11 (status left NULL, 'ack' carried the pending retry
        code instead of the DM's own); R11: one confirmation function.
        """
        add_contact(device, db)
        device.dispatcher.answer(2, lambda w: path_update(PUB))
        dm_id, task = run(device)

        assert task.cancelled() or task.result(0) is None
        assert acks_rows(db) == [{'expected_ack': code(device, 1), 'route_type': 'PATH_FLOOD',
                                  'dm_id': dm_id}]
        row = db.get_dm_by_id(dm_id)
        assert row['delivery_status'] == 'delivered'
        assert row['delivery_path'] == '' and row['delivery_path_hash_size'] == 1
        assert device.socketio.events('ack') == [
            {'expected_ack': code(device, 1), 'dm_id': dm_id, 'route_type': 'PATH_FLOOD'}]
        assert device.socketio.events('dm_retry_failed') == []
        assert device.mc.ensure_contacts_calls == [{'follow': True}]
        assert device.dm._pending_acks == {}

    def test_path_update_for_another_contact_does_not_confirm(self, device, db):
        add_contact(device, db)
        device.dispatcher.answer(2, lambda w: path_update(OTHER))
        dm_id, _ = run(device)
        assert attempts(device) == [0, 1, 2, 3]
        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'failed'

    def test_late_ack_in_the_grace_period_writes_delivered(self, device, db):
        """After exhaustion the codes stay registered for the grace period.

        A late ACK is stored with the dm_id, emitted, and turns 'failed' into
        'delivered'.
        """
        add_contact(device, db)

        async def late_ack(n, delay):
            await device.dispatcher.dispatch(ack(code(device, 2)))
            await device.dispatcher.settle()
        device.clock.on_sleep = late_ack
        dm_id, _ = run(device)

        # Was pinned_bug D11 ('failed' stayed next to the ack). Marek
        # 2026-11-28: a late ACK inside the grace period means delivered.
        row = db.get_dm_by_id(dm_id)
        assert row['delivery_status'] == 'delivered'
        assert db.get_dm_retry(dm_id)['state'] == 'delivered'
        assert acks_rows(db) == [{'expected_ack': code(device, 2), 'route_type': '', 'dm_id': dm_id}]
        assert device.socketio.events('ack')[-1]['expected_ack'] == code(device, 1)
        # the delivery info comes from the persisted retry row now
        assert [e['attempt'] for e in device.socketio.events('dm_delivered_info')] == [4]

    def test_ack_after_the_grace_period_is_stored_without_a_dm(self, device, db):
        add_contact(device, db)
        dm_id, _ = run(device)
        device.receive(ack(code(device, 2)))
        assert acks_rows(db) == [{'expected_ack': code(device, 2), 'route_type': '', 'dm_id': None}]
        assert device.socketio.events('ack')[-1] == {
            'expected_ack': code(device, 2), 'dm_id': None, 'snr': None, 'rssi': None,
            'route_type': ''}

    def test_duplicate_ack_is_ignored(self, device, db):
        add_contact(device, db)
        device.dispatcher.ack_wait(1)
        dm_id, _ = run(device)
        emits = len(device.socketio.emits)
        device.receive(ack(code(device, 1)))
        assert len(acks_rows(db)) == 1
        assert len(device.socketio.emits) == emits

    def test_flood_delivery_backfills_the_path_from_the_device(self, device, db):
        add_contact(device, db)

        def ack_and_learn_path(wait):
            # the firmware learns the route while the ACK comes back
            device.mc.contacts[PUB].update(out_path='c3d4', out_path_len=2, out_path_hash_mode=0)
            return ack(wait.code)
        device.dispatcher.answer(1, ack_and_learn_path)
        dm_id, _ = run(device)

        row = db.get_dm_by_id(dm_id)
        assert (row['delivery_path'], row['delivery_path_hash_size']) == ('c3d4', 1)
        assert device.socketio.events('dm_delivered_info')[-1] == {
            'dm_id': dm_id, 'attempt': 1, 'max_attempts': 4, 'path': 'c3d4', 'hash_size': 1}


# ================================================================
# Lifecycle gaps (D11, audit section 2)
# ================================================================

class TestLifecycle:
    def test_mc_gone_mid_retry_is_tolerated(self, device, db):
        """self.mc is None (a reconnect) from attempt 2 on: every send fails
        inside its try, so the remaining attempts are counted without waits
        and the DM ends 'failed' as usual."""
        add_contact(device, db)

        def drop_mc(wait):
            device.dm.mc = None
        device.dispatcher.answer(2, drop_mc)
        dm_id, task = run(device)

        assert task.result(0) is None
        assert len(device.dispatcher.waits) == 2
        assert status_attempts(device)[-1] == (4, 4)
        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'failed'

    def test_exception_in_the_epilogue_still_cleans_up(self, device, db, monkeypatch):
        """An exception escaping the task (here: the database is locked when
        'failed' is written) still releases the retry context and the task
        entry. Was pinned_bug audit-2-no-finally; R11 cleans up in a finally.
        The codes are released too (a late ACK is served by the persisted
        accept window), and no failure is announced: the status write failed."""
        import sqlite3
        add_contact(device, db)

        def locked(dm_id, status):
            raise sqlite3.OperationalError('database is locked')
        monkeypatch.setattr(db, 'update_dm_delivery_status', locked)
        dm_id, task = run(device)

        with pytest.raises(sqlite3.OperationalError):
            task.result(0)
        assert device.socketio.events('dm_retry_failed') == []
        assert dm_id not in device.dm._retry_context
        assert dm_id not in device.dm._retry_tasks
        assert device.dm._pending_acks == {}    # late ACKs: the database window
        assert device.clock.sleeps == []

    def test_restart_finds_in_flight_retries(self, device, db):
        """The retry state is persisted, so a new process finds what was running.

        Was pinned_bug D11 (state only in memory; the row kept
        delivery_status NULL for ever). R11: the next connect's sweep closes
        it, see tests/test_dm_retry_lifecycle.py.
        """
        add_contact(device, db)
        result, task = send(device)
        task.cancel()                       # the old process goes away
        device.settle()

        fresh = DeviceManager(device.config, db)
        assert fresh._retry_tasks == {}
        assert fresh.direct.boot_id != device.dm.direct.boot_id
        [left] = db.dm_retry_left_over(fresh.direct.boot_id)
        assert (left['dm_id'], left['state']) == (result['id'], 'active')

    def test_cancel_entry_point(self):
        """Baseline gap 'cancel of a running DM retry', closed in R11
        (behaviour in tests/test_dm_retry_lifecycle.py)."""
        public = {name for name in dir(DeviceManager) if not name.startswith('_')}
        assert {n for n in public if 'cancel' in n} == {'cancel_dm_retry'}

    def test_path_update_confirms_the_oldest_pending_dm_only(self, device, db):
        """Two DMs pending to one contact: one PATH_UPDATE confirms the first
        entry of _pending_acks (insertion order = the older DM) and stops,
        although the code comment says 'most recent'."""
        add_contact(device, db)
        older = db.insert_direct_message(PUB, 'out', 'one', 1, expected_ack='aa000001')
        newer = db.insert_direct_message(PUB, 'out', 'two', 2, expected_ack='aa000002')
        device.dm._pending_acks.update({'aa000001': older, 'aa000002': newer})

        device.receive(path_update(PUB))

        assert acks_rows(db) == [{'expected_ack': 'aa000001', 'route_type': 'PATH_FLOOD',
                                  'dm_id': older}]
        assert device.dm._pending_acks == {'aa000002': newer}
