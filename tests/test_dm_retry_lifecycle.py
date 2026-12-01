"""R11: the DM retry lifecycle around a restart, and user cancel.

Marek's decisions (2026-11-28): a retry found still running at startup is
marked failed (state 'interrupted') with one more grace period for a late
ACK, and its contact gets the primary path back; cancel is API-only,
restores the path and leaves the DM 'failed' (state 'cancelled').
"""
import asyncio
import threading

import pytest

from tests.fakes import LOST, ack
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


class TestSwap:
    """The radio or its database is another one meanwhile: no further packet,
    nothing in the other file, and the DM ends in its own."""

    OTHER_RADIO = 'cd' * 32

    def swap(self, device, db, tmp_path):
        self.first = db.db_path
        device.dm._self_info = {'name': 'B', 'public_key': self.OTHER_RADIO}
        db.db_path = tmp_path / 'other.db'
        db._init_db()

    def back(self, device, db):
        device.dm._self_info = dict(device.mc.self_info)
        db.db_path = self.first

    def held(self, device, db, number=1, **contact_kw):
        """A DM whose retry task sits in its ``number``-th wait."""
        add_contact(device, db, **contact_kw)
        reached, gate = hold_wait(device, number)
        if number == 1:
            result = device.dm.send_dm(PUB, 'hello')
        else:
            result, _ = send(device)
        assert reached.wait(5)
        return result['id'], gate

    @staticmethod
    def radio_commands(device):
        return [c for c in device.commands.names() if c in (
            'send_msg', 'change_contact_path', 'reset_path')]

    def test_the_retry_stops_and_the_sweep_closes_it(self, device, db, tmp_path):
        dm_id, gate = self.held(device, db)
        self.swap(device, db, tmp_path)
        db.upsert_contact(PUB, 'Kosu', source='device')
        other = db.insert_dm_with_retry(
            dict(contact_pubkey=PUB, direction='out', content='x', timestamp=1),
            dict(boot_id=device.dm.direct.boot_id, code='ee' * 4, now=1))
        assert other == dm_id                      # same id, another DM
        events = db.event_cursor()
        gate.set()
        device.settle()

        assert self.radio_commands(device) == ['send_msg']
        assert db.read_events(events).events == []
        assert db.get_dm_retry(other)['state'] == 'active'
        assert device.dm._retry_tasks == {} and device.dm._pending_acks == {}
        device.receive(ack(code(device, 1)))       # heard on the other radio: nobody's
        assert db.get_dm_by_id(other)['delivery_status'] != 'delivered'

        self.back(device, db)
        assert db.get_dm_retry(dm_id)['state'] == 'active'
        assert device.loop.run(device.dm.direct.sweep()) == 1
        assert db.get_dm_retry(dm_id)['state'] == 'interrupted'
        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'failed'
        assert device.loop.run(device.dm.direct.sweep()) == 0

    def test_another_radio_on_the_same_file(self, device, db):
        dm_id, gate = self.held(device, db)
        device.dm._self_info = {'name': 'B', 'public_key': self.OTHER_RADIO}
        gate.set()
        device.settle()
        assert self.radio_commands(device) == ['send_msg']
        assert db.get_dm_retry(dm_id)['state'] == 'interrupted'
        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'failed'

    def test_a_rotated_path_is_left_alone_until_its_radio_is_back(self, device, db, tmp_path):
        dm_id, gate = self.held(device, db, number=6,
                                configured=[('aa', 1, True), ('bbcc', 2, False)])
        assert db.get_dm_retry(dm_id)['path_rotated'] == 1
        before = self.radio_commands(device)
        self.swap(device, db, tmp_path)
        gate.set()
        device.settle()
        assert self.radio_commands(device) == before
        self.back(device, db)
        device.loop.run(device.dm.direct.sweep())
        assert path_changes(device)[-1] == ('aa', 0)
        assert db.get_dm_retry(dm_id)['path_rotated'] == 0

    def test_connecting_another_radio_ends_them_at_once(self, device, db, tmp_path):
        dm_id, gate = self.held(device, db)
        task = device.dm._retry_tasks[dm_id]
        self.swap(device, db, tmp_path)

        async def drop():
            device.dm.direct.drop_foreign()
        device.loop.run(drop())
        assert task.cancelled() and device.dm.direct._homes == {}
        assert device.dm._pending_acks == {} and device.dm._retry_tasks == {}
        gate.set()
        device.settle()
        self.back(device, db)
        assert device.loop.run(device.dm.direct.sweep()) == 1

    def test_the_same_radio_on_a_new_connection_is_the_same(self, device, db):
        from app.services.direct import Home
        known = Home(object(), device.mc.self_info['public_key'], str(db.db_path))
        unknown = Home(object(), '', str(db.db_path))
        assert known.holds(device.dm, db) and not unknown.holds(device.dm, db)
        device.dm._self_info = {}
        assert not unknown.holds(device.dm, db)
        assert Home(device.mc, '', str(db.db_path)).holds(device.dm, db)


class TestEarlyAck:
    """An ACK that comes before send_dm knows whose it is."""

    def test_before_the_row_is_there(self, device, db, monkeypatch):
        add_contact(device, db, out_path='a1b2', out_path_len=2)
        real = device.dm.execute

        def execute(coro, timeout=30):
            event = real(coro, timeout)
            device.receive(ack(code(device, 1)))
            return event
        monkeypatch.setattr(device.dm, 'execute', execute)
        start = db.event_cursor()
        dm_id = device.dm.send_dm(PUB, 'hello')['id']
        device.settle()

        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'delivered'
        assert db.get_dm_by_id(dm_id)['delivery_path'] == 'a1b2'
        assert db.get_dm_retry(dm_id)['state'] == 'delivered'
        assert db.get_ack_for_dm(code(device, 1))['dm_id'] == dm_id
        assert len(device.commands.called('send_msg')) == 1
        assert device.socketio.events('ack')[-1]['dm_id'] == dm_id
        assert device.dm._pending_acks == {} and device.dm.direct._homes == {}
        assert ('message.updated', str(dm_id)) in [
            (e['type'], e['id']) for e in db.read_events(start).events]

    def test_after_the_row_before_the_task(self, device, db, monkeypatch):
        add_contact(device, db)

        def meanwhile(*a):
            device.receive(ack(code(device, 1)))
            return False
        monkeypatch.setattr(device.dm.direct, '_confirm_early_ack', meanwhile)
        dm_id = device.dm.send_dm(PUB, 'hello')['id']
        device.settle()
        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'delivered'
        assert len(device.commands.called('send_msg')) == 1

    def test_an_old_ack_with_the_same_code_is_not_its(self, device, db):
        add_contact(device, db)
        device.receive(ack(code(device, 1)))           # nobody's, before the send
        dm_id = device.dm.send_dm(PUB, 'hello')['id']
        device.settle()
        assert db.get_ack_for_dm(code(device, 1))['dm_id'] is None
        assert db.get_dm_by_id(dm_id)['delivery_status'] == 'failed'

    def test_a_failed_confirm_starts_the_retry(self, device, db, monkeypatch):
        add_contact(device, db)
        real = device.dm.execute

        def execute(coro, timeout=30):
            event = real(coro, timeout)
            device.receive(ack(code(device, 1)))
            return event
        monkeypatch.setattr(device.dm, 'execute', execute)
        confirm = device.dm.direct.confirm

        async def failing(*a, **k):
            if k.get('claimed'):
                raise RuntimeError('disk full')
            return await confirm(*a, **k)
        monkeypatch.setattr(device.dm.direct, 'confirm', failing)
        dm_id = device.dm.send_dm(PUB, 'hello')['id']
        device.settle()
        assert len(device.commands.called('send_msg')) > 1
        assert db.get_dm_retry(dm_id)['state'] != 'active'
        assert device.dm._pending_acks == {} and device.dm.direct._homes == {}


class TestSameRadio:
    """What is cached of the radio is not the radio."""

    @pytest.mark.parametrize('change', ['setting', 'cli', 'unknown'])
    def test_a_settings_change_keeps_the_retry(self, device, db, change):
        dm_id, gate = TestSwap().held(device, db)
        device.commands.default('send_appstart', LOST)
        if change == 'setting':
            assert device.dm.set_param('tx', '10')['success']
            device.dm._self_info = None
        elif change == 'cli':
            device.dm._self_info = None
        else:
            device.dm.device.radio_key = ''        # a connection without an appstart reply
        gate.set()
        device.settle()
        assert len(device.commands.called('send_msg')) > 1
        assert db.get_dm_retry(dm_id)['state'] != 'interrupted'
