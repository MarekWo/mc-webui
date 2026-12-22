"""T30: the pure rules of the contact cleanup (app/domain/contact_cleanup.py)."""
import dataclasses

import pytest

from app.domain.contact_cleanup import (DAY, FILTERS, HOLDS, Facts, Filters, Node, distance_km,
                                        hops_of, migrate_settings, select)

NOW = 1_766_000_000
KRAKOW, WARSAW = (50.06, 19.94), (52.23, 21.01)


def node(n, **kw):
    kw.setdefault('last_seen', NOW - 100 * DAY)
    kw.setdefault('type', 1)
    return Node(public_key=f'{n:02x}' * 32, name=kw.pop('name', f'N{n}'), **kw)


def picked(nodes, scope='all', own=KRAKOW, facts=None, **filters):
    found = select(facts or Facts(nodes=nodes), scope, Filters(**filters), NOW, own)
    return [m.node.name for m in found.matches]


def test_nothing_selected_never_means_everything():
    for filters in ({}, {'types': (1, 2, 3, 4)}):
        assert not Filters(**filters).selects()
        with pytest.raises(ValueError):
            picked([node(1)], **filters)
    assert Filters(types=(2,)).selects()


def test_scope():
    nodes = [node(1, on_device=True), node(2)]
    assert picked(nodes, 'device', not_heard_days=1) == ['N1']
    assert picked(nodes, 'cache', not_heard_days=1) == ['N2']
    assert picked(nodes, 'all', not_heard_days=1) == ['N1', 'N2']


def test_names_ignore_case():
    nodes = [node(1, name='Żółw RPT'), node(2, name='żółw'), node(3, name='')]
    assert picked(nodes, name_contains='ŻÓŁ') == ['Żółw RPT', 'żółw']
    assert picked(nodes, name_contains='żół', name_excludes='rpt') == ['żółw']
    assert picked(nodes, name_excludes='żółw') == ['']


def test_a_missing_or_future_date_is_not_inactivity():
    nodes = [node(1, last_seen=None), node(2, last_seen=NOW + DAY), node(3, last_seen=NOW - 30 * DAY),
             node(4, last_seen=NOW - 30 * DAY - 1)]
    assert picked(nodes, not_heard_days=30) == ['N4']


def test_distance_needs_both_positions():
    nodes = [node(1, position=WARSAW), node(2), node(3, position=KRAKOW)]
    assert 250 < distance_km(KRAKOW, WARSAW) < 256
    assert picked(nodes, farther_than_km=250) == ['N1']
    assert picked(nodes, farther_than_km=260) == []
    with pytest.raises(ValueError):
        picked(nodes, own=None, farther_than_km=1)
    assert picked(nodes, own=None, no_position=True) == ['N2']


def test_same_name_leaves_the_one_heard_last():
    nodes = [node(1, name='A', last_seen=NOW - 9), node(2, name=' A ', last_seen=NOW - 5),
             node(3, name='A', last_seen=NOW - 5), node(4, name='a'), node(5, name='', last_seen=1),
             node(6, name='', last_seen=2), node(7, name='A', last_seen=None)]
    found = select(Facts(nodes=nodes), 'all', Filters(same_name=True), NOW)
    assert [m.node.public_key[:2] for m in found.matches] == ['01']
    assert found.matches[0].newer.last_seen == NOW - 5


def test_same_name_looks_beyond_the_scope():
    nodes = [node(1, name='A', on_device=True), node(2, name='A', last_seen=NOW)]
    assert picked(nodes, 'device', same_name=True) == ['A']


def test_filters_are_joined_with_and():
    nodes = [node(1, type=2, position=WARSAW, one_day=True), node(2, type=1, position=WARSAW),
             node(3, type=2, position=WARSAW, last_seen=NOW)]
    assert picked(nodes, types=(2,), farther_than_km=100, not_heard_days=30) == ['N1']
    assert picked(nodes, heard_one_day=True) == ['N1']


def test_active_filters_are_the_reasons_in_order():
    everything = Filters(name_contains='a', name_excludes='b', types=(1,), not_heard_days=1,
                         farther_than_km=1, no_position=True, heard_one_day=True, same_name=True,
                         advert_days=3)
    assert tuple(everything.active()) == FILTERS
    assert set(everything.public()) == set(FILTERS)


def test_kept_back_and_why():
    nodes = [node(1, protected=True), node(2), node(3), node(4, type=2), node(5, type=3), node(6),
             node(7, type=1), node(8), node(4 + 0x40, type=2), node(9, favourite=True), node(10)]
    key = {n.name: n.public_key for n in nodes}
    facts = Facts(nodes=nodes, with_messages=frozenset({key['N1'], key['N2']}),
                  with_paths=frozenset({key['N10'], key['N2']}), my_repeaters=frozenset({key['N3']}), rooms=frozenset({key['N5']}),
                  blocked=frozenset({key['N6']}), hops=hops_of([('0407', 1), ('0505' '4444', 2)]))
    found = select(facts, 'all', Filters(not_heard_days=1), NOW)
    # N7 is a chat: it forwards nothing, so a hop that looks like it is another node
    assert [m.node.name for m in found.matches] == ['N7', 'N8']
    assert found.kept_back == 9
    assert found.kept_reasons == dict(zip(HOLDS, (1, 1, 2, 2, 1, 3, 1, 1)))


def test_hops_of_paths():
    assert hops_of([('A1b2', 1), ('c3d4e5f6', 2), ('', 1), ('aabbccdd', 3)]) == {
        'a1', 'b2', 'c3d4', 'e5f6', 'aabbcc'}


# -- the nightly settings of 2.x --------------------------------------------------------

OLD = {'enabled': True, 'types': [2, 1], 'date_field': 'last_advert', 'days': 14,
       'name_filter': ' rpt ', 'hour': 0}


def test_a_job_by_last_advert_goes_on_and_keeps_its_old_condition():
    new = migrate_settings(OLD)
    assert new == {'enabled': True, 'hour': 0, 'scope': 'device', 'paused': False, 'advert_days': 14,
                   'filters': {'types': [2, 1], 'not_heard_days': 14, 'name_contains': 'rpt'}}


@pytest.mark.parametrize('change', [
    {'date_field': 'lastmod'}, {'days': 0}, {'days': 'x'}, {'days': True}, {'types': []},
    {'types': None}, {'date_field': 'other'}])
def test_a_job_that_cannot_be_carried_over_is_paused(change):
    new = migrate_settings({**OLD, **change})
    assert new['enabled'] is False and new['paused'] is True
    off = migrate_settings({**OLD, **change, 'enabled': False})
    assert off['enabled'] is False and off['paused'] is False


def test_the_migrated_job_deletes_nothing_the_old_one_kept():
    """Old rule: radio contacts, last_advert missing or older than N days."""
    ages = (None, NOW + 400 * DAY, NOW - 1, NOW - 13 * DAY, NOW - 15 * DAY, 5)
    nodes = [node(16 * i + j, on_device=True, last_seen=seen, last_advert=advert)
             for i, seen in enumerate(ages) for j, advert in enumerate(ages)]
    new = migrate_settings({**OLD, 'types': [1], 'name_filter': ''})
    filters = Filters(types=(1,), not_heard_days=new['filters']['not_heard_days'],
                      advert_days=new['advert_days'])
    old = {n.public_key for n in nodes if not n.last_advert or NOW - n.last_advert > 14 * DAY}
    now = {m.node.public_key for m in select(Facts(nodes=nodes), 'device', filters, NOW).matches}
    assert now and now < old
    without = dataclasses.replace(filters, advert_days=0)
    assert not {m.node.public_key
                for m in select(Facts(nodes=nodes), 'device', without, NOW).matches} <= old
