"""
Tests for re-linking orphaned direct messages.

Hard-deleting a contact nulls contact_pubkey on its DMs. When the contact is
added again its DMs are linked back. Outgoing rows carry nothing that names
the recipient, and they used to be handed to whichever contact was added next.

Run: python -m pytest tests/test_dm_relink.py -v
"""

import json
import tempfile
from pathlib import Path

import pytest

from app.database import Database

ALICE = 'a1' * 32
BOB = 'b2' * 32


@pytest.fixture
def db():
    with tempfile.TemporaryDirectory() as tmp:
        yield Database(Path(tmp) / 'test.db')


def conversation(db, pubkey):
    return [(m['direction'], m['content']) for m in db.get_dm_messages(pubkey)]


def orphans(db):
    with db._connect() as conn:
        rows = conn.execute(
            "SELECT content FROM direct_messages WHERE contact_pubkey IS NULL ORDER BY id"
        ).fetchall()
    return [r['content'] for r in rows]


def talk_to(db, pubkey, name):
    """One received and one sent DM, stored the way DeviceManager stores them."""
    db.upsert_contact(pubkey, name=name)
    db.insert_direct_message(
        pubkey, 'in', f'from {name}', 100,
        raw_json=json.dumps({'pubkey_prefix': pubkey[:12], 'text': f'from {name}'}))
    db.insert_direct_message(pubkey, 'out', f'to {name}', 101)


def test_outgoing_dms_do_not_move_to_the_next_contact_added(db):
    """Regression: Alice's sent messages showed up under Bob."""
    talk_to(db, ALICE, 'Alice')
    db.hard_delete_contact(ALICE)

    db.upsert_contact(BOB, name='Bob')
    relinked = db.relink_orphaned_dms(BOB, name='Bob')

    assert relinked == 0
    assert conversation(db, BOB) == []
    assert orphans(db) == ['from Alice', 'to Alice']


def test_both_directions_come_back_when_the_same_contact_returns(db):
    talk_to(db, ALICE, 'Alice')
    db.hard_delete_contact(ALICE)

    db.upsert_contact(ALICE, name='Alice')
    db.relink_orphaned_dms(ALICE, name='Alice')

    assert conversation(db, ALICE) == [('in', 'from Alice'), ('out', 'to Alice')]
    assert orphans(db) == []


def test_each_contact_gets_only_its_own_messages_back(db):
    talk_to(db, ALICE, 'Alice')
    talk_to(db, BOB, 'Bob')
    db.hard_delete_contact(ALICE)
    db.hard_delete_contact(BOB)

    db.upsert_contact(BOB, name='Bob')
    db.relink_orphaned_dms(BOB)

    assert conversation(db, BOB) == [('in', 'from Bob'), ('out', 'to Bob')]
    assert orphans(db) == ['from Alice', 'to Alice']


def test_unattributable_orphan_stays_orphaned(db):
    """Rows orphaned before the delete started leaving a marker: nothing says
    whose they were, so nobody gets them."""
    db.upsert_contact(ALICE, name='Alice')
    db.insert_direct_message(ALICE, 'out', 'old orphan', 100)
    with db._connect() as conn:
        conn.execute("DELETE FROM contacts WHERE public_key = ?", (ALICE,))

    db.upsert_contact(ALICE, name='Alice')
    db.relink_orphaned_dms(ALICE, name='Alice')

    assert conversation(db, ALICE) == []
    assert orphans(db) == ['old orphan']
