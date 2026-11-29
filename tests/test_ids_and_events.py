"""R12: stable ids (app/domain/ids.py), the channel-id backfill and the event log."""
import sqlite3

import pytest

from app.database import Database
from app.domain.ids import channel_id, conversation_for_channel, conversation_for_dm

PUBLIC = '8b3387e9c5cdea6ac9e5edbaa115cd72'


def test_channel_id_hides_the_key_and_is_stable():
    cid = channel_id(PUBLIC, 'Public')
    assert cid.startswith('k') and len(cid) == 17 and PUBLIC not in cid
    assert channel_id(PUBLIC, 'renamed') == cid
    assert channel_id(None, 'Public').startswith('n')
    assert channel_id(None, ' public ') == channel_id(None, 'Public')
    assert channel_id(None, None) is None


def test_conversation_ids():
    assert conversation_for_channel('kabc') == 'c:kabc'
    assert conversation_for_dm('AB' * 32) == 'd:' + 'ab' * 32
    assert conversation_for_dm('ab' * 6) is None      # a prefix is not a conversation


def test_backfill_runs_once_and_maps_slots(tmp_path):
    path = tmp_path / 'mc_00000000.db'
    db = Database(path)
    with db._connect() as conn:
        conn.execute("INSERT INTO channels (idx, name, secret) VALUES (0, 'Public', ?)", (PUBLIC,))
        conn.execute("INSERT INTO channel_messages (channel_idx, sender, content, timestamp) "
                     "VALUES (0, 'a', 'b', 1)")
        conn.execute("DELETE FROM sync_state WHERE key = 'channel_ids_backfilled'")
    db.close()
    Database(path).close()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT channel_id FROM channels").fetchone()[0] == channel_id(PUBLIC, 'Public')
        assert conn.execute("SELECT channel_id FROM channel_messages").fetchone()[0] == channel_id(PUBLIC, 'Public')
        log_id = conn.execute("SELECT value FROM sync_state WHERE key='log_id'").fetchone()[0]
    Database(path).close()
    with sqlite3.connect(path) as conn:
        assert conn.execute("SELECT value FROM sync_state WHERE key='log_id'").fetchone()[0] == log_id
