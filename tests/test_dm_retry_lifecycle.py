"""R11: the DM retry lifecycle around a restart, and user cancel.

Marek's decisions (2026-11-28): a retry found still running at startup is
marked failed (state 'interrupted') with one more grace period for a late
ACK, and its contact gets the primary path back; cancel is API-only,
restores the path and leaves the DM 'failed' (state 'cancelled').
"""
import asyncio
import threading

import pytest

from tests.fakes import ack
from tests.test_dm_retry_characterization import (
    PUB, add_contact, code, path_changes, send,
)


def hold_wait(device, number):
    """Block the retry task inside its ``number``-th ACK wait until released."""
    gate = threading.Event()
    reached = threading.Event()

    async def hold(wait):
        reached.set()
        await asyncio.get_running_loop().run_in_executor(None, gate.wait, 5)
        return None
    device.dispatcher.answer(number, hold)
    return reached, gate


class TestSweep:
    def interrupted(self, device, db, **contact_kw):
        """A DM whose process went away mid-retry: the row stays 'active'."""
        add_contact(device, db, **contact_kw)
        result, task = send(device)
        task.cancel()                     # the old process goes away
        device.settle()
        dm_id = result['id']
        assert db.get_dm_retry(dm_id)['state'] == 'active'
        device.dm.direct.boot_id = 'a-new-process'
        device.socketio.clear()
        return dm_id

    def test_interrupted_retry_is_marked_failed(self, device, db):
        dm_id = self.interrupted(device, db)
        assert device.loop.run(device.dm.direct.sweep()) == 1

        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'failed'
        row = db.get_dm_retry(dm_id)
        assert row['state'] == 'interrupted' and row['accept_until'] > row['finished_at']
        [failed] = device.socketio.events('dm_retry_failed')
        assert failed['dm_id'] == dm_id and failed['expected_ack'] == code(device, 1)

    def test_a_late_ack_after_the_restart_still_confirms(self, device, db):
        dm_id = self.interrupted(device, db)
        device.loop.run(device.dm.direct.sweep())
        device.dm._pending_acks.clear()   # a new process knows only the database
        device.receive(ack(code(device, 1)))
        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'delivered'
        assert device.socketio.events('ack')[-1]['dm_id'] == dm_id

    def test_own_process_retries_are_left_alone(self, device, db):
        dm_id = self.interrupted(device, db)
        device.dm.direct.boot_id = db.get_dm_retry(dm_id)['boot_id']
        assert device.loop.run(device.dm.direct.sweep()) == 0
        assert db.get_dm_retry(dm_id)['state'] == 'active'

    def test_a_rotated_path_is_restored(self, device, db):
        dm_id = self.interrupted(device, db, configured=[('aa', 1, True), ('bbcc', 2, False)])
        with db._connect() as conn:
            conn.execute('UPDATE dm_retries SET path_rotated = 1 WHERE dm_id = ?', (dm_id,))
        device.commands.calls.clear()
        device.loop.run(device.dm.direct.sweep())
        assert path_changes(device) == [('aa', 0)]
        assert db.get_dm_retry(dm_id)['path_rotated'] == 0


class TestCancel:
    def test_cancel_mid_retry_restores_the_path_and_reads_failed(self, device, db):
        add_contact(device, db, configured=[('aa', 1, True), ('bbcc', 2, False)])
        reached, gate = hold_wait(device, 6)      # on the first configured path
        result, task = send(device)
        assert reached.wait(5)
        dm_id = result['id']

        assert device.dm.cancel_dm_retry(dm_id) == {
            'success': True, 'message': 'Retry cancelled', 'id': dm_id}
        gate.set()
        device.settle()

        assert task.cancelled()
        assert path_changes(device)[-1] == ('aa', 0)          # primary back
        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'failed'
        assert db.get_dm_retry(dm_id)['state'] == 'cancelled'
        assert [e['dm_id'] for e in device.socketio.events('dm_retry_failed')] == [dm_id]
        assert device.dm._retry_tasks == {}

    def test_nothing_to_cancel(self, device, db):
        assert device.dm.cancel_dm_retry(12345)['error_kind'] == 'not_found'

    def test_route(self, device_client, device, db):
        r = device_client.post('/api/dm/messages/12345/cancel_retry')
        assert r.status_code == 404
        device.dm._connected = False
        r = device_client.post('/api/dm/messages/12345/cancel_retry')
        assert r.status_code == 503
