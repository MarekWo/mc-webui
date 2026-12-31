"""B21: three more ready-made analyzers, added once to new and existing databases."""
from app.database import Database
from app.main import _migrate_db_to_pubkey

EU, PL, MARWOJ = NAMES = ['MeshCore Analyzer EU', 'Meshcore-Polska', 'MarWoj Analyzer']
RADIO, OTHER = '9cebbd27' + 'aa' * 28, '1f2e3d4c' + 'bb' * 28


def names(db):
    return {a['name'] for a in db.list_analyzers()}


def existing(db):
    """A database from before the presets: Letsmesh seeded, starred by the user."""
    letsmesh = db.create_analyzer(db.LETSMESH_ANALYZER_NAME, db.LETSMESH_ANALYZER_URL_TEMPLATE)
    db.set_default_analyzer(letsmesh)
    db.set_setting('analyzer_letsmesh_seeded', '1')
    return letsmesh


def test_a_new_database_gets_all_four_and_no_default(db):
    db.seed_default_analyzers()
    rows = {a['name']: a for a in db.list_analyzers()}
    assert set(rows) == {'Letsmesh Analyzer', *NAMES}
    assert not any(a['is_default'] or a['is_disabled'] for a in rows.values())
    assert [rows[n]['url_template'] for n in NAMES] == [
        'https://meshcore-analyzer.eu/#packets?packet={packetHash}',
        'https://analyzer.meshcore-polska.pl/#packets?packet={packetHash}',
        'https://analyzer.marwoj.net/#/packets/{packetHash}']


def test_an_existing_database_gets_them_and_its_clients_hear(db):
    letsmesh = existing(db)
    start = db.event_cursor()
    db.seed_default_analyzers()
    assert names(db) == {'Letsmesh Analyzer', *NAMES}
    assert [a['id'] for a in db.list_analyzers() if a['is_default']] == [letsmesh]
    assert [e['type'] for e in db.read_events(start).events] == ['analyzer.changed'] * 3


def test_a_deleted_letsmesh_does_not_come_back(db):
    db.delete_analyzer(existing(db))
    db.seed_default_analyzers()
    assert names(db) == set(NAMES)


def test_a_site_or_a_name_in_the_list_is_skipped(db):
    existing(db)
    off = db.create_analyzer('Mine', 'http://Analyzer.MarWoj.net:8080/other/{packetHash}')
    db.update_analyzer(off, is_disabled=True)
    db.create_analyzer(PL, 'https://mirror.example/{packetHash}')
    db.create_analyzer('Broken', 'https://[bad/{packetHash}')
    db.seed_default_analyzers()
    assert names(db) == {'Letsmesh Analyzer', 'Mine', PL, 'Broken', EU}


def test_deleted_ones_do_not_come_back(db):
    db.seed_default_analyzers()
    for row in db.list_analyzers():
        db.delete_analyzer(row['id'])
    db.seed_default_analyzers()
    assert names(db) == set()


def test_the_file_of_another_known_radio_gets_them_when_it_is_used(tmp_path):
    existing(theirs := Database(tmp_path / 'mc_1f2e3d4c.db'))
    theirs.set_device_info(OTHER, 'Tester')
    db = Database(tmp_path / 'mc_9cebbd27.db')
    db.set_device_info(RADIO, 'MarWoj')
    _migrate_db_to_pubkey(db, OTHER)
    assert db.db_path == tmp_path / 'mc_1f2e3d4c.db'
    assert names(db) == {'Letsmesh Analyzer', *NAMES}
