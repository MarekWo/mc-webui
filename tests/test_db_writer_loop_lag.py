"""R6: a locked database no longer stalls the radio loop.

Another connection holds the write lock for about a second (a retention
delete or VACUUM elsewhere). Before R6 the channel-message handler wrote on
the loop and the whole loop waited; now the write waits on the writer
thread and the loop keeps running. (The R0 spike measured 3 s vs 6 ms.)
"""
import asyncio
import sqlite3
import time

import pytest

pytest.importorskip('meshcore')
from tests.test_receive_handlers_golden import channel_msg  # noqa: E402


def test_a_locked_database_does_not_stall_the_radio_loop(device, db):
    hold = sqlite3.connect(db.db_path, timeout=0, isolation_level=None)
    hold.execute('BEGIN IMMEDIATE')
    lags = []

    async def heartbeat():
        for _ in range(60):
            t = time.perf_counter()
            await asyncio.sleep(0.01)
            lags.append(time.perf_counter() - t - 0.01)

    loop = device.loop.loop
    beat = asyncio.run_coroutine_threadsafe(heartbeat(), loop)
    asyncio.run_coroutine_threadsafe(device.dispatcher.dispatch(channel_msg('Kosu: locked')), loop)
    try:
        beat.result(10)                       # ~0.6 s while the lock is held
    finally:
        hold.execute('ROLLBACK')
        hold.close()
    device.settle()

    assert max(lags) < 0.2, f'loop stalled {max(lags):.3f} s'
    assert [m['content'] for m in db.get_channel_messages(channel_idx=0)] == ['locked']
