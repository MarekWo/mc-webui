"""
Unit tests for reading repeater CLI replies: the settings batch, and the
`region` tree behind Settings → Regions.

The firmware's reply text is the only capability signal available for a remote
repeater: FIRMWARE_VER_CODE stayed at 13 across v1.16 → v1.17, so it cannot
tell us whether a node knows a setting added in v1.17 (`cad`).

Run: python -m pytest tests/test_repeater_cli_replies.py -v
"""

import pytest

from app.domain.repeater_cli import (
    _parse_region_tree,
    _region_command,
    _region_descendants,
    _region_tree_truncated,
    _reply_is_unsupported,
    region_outcome,
    region_result,
    set_command,
)


# ================================================================
# Replies that mean "this node does not have that setting"
# ================================================================

@pytest.mark.parametrize('reply', [
    '??: cad',                            # unknown `get` field (any version)
    'unknown config: cad on',             # unknown `set` field
    'Error: unsupported',                 # v1.17 hardware refusal
    'Error: unsupported by this board',   # v1.16 wording, still recognised
    '  ??: radio.fem.rxgain  ',           # surrounding whitespace
    'ERROR: UNSUPPORTED',                 # case-insensitive
])
def test_unsupported_replies(reply):
    assert _reply_is_unsupported(reply) is True


# ================================================================
# Everything else — a value, a real failure, or nothing at all
# ================================================================

@pytest.mark.parametrize('reply', [
    '> on',
    '> 869.525,250.00,11,5',
    'OK',
    'OK - repeat is now ON',
    'Error, max 64',                      # a genuine rejection, not a capability gap
    'Error: failed to apply LoRa FEM RX gain',
    '',
    None,
])
def test_supported_or_failed_replies(reply):
    assert _reply_is_unsupported(reply) is False


# ================================================================
# Parsing the `region` tree (Settings → Regions)
# ================================================================
#
# The firmware prints one line per region: indent = nesting depth, `^` marks the
# home region and a trailing ` F` means flood is allowed. Names may legitimately
# be `F` or end in `^`, so the suffixes are stripped right-to-left.
# Captured live from MarWoj Mobile Observer (firmware 2.2.15).


def test_parse_live_capture():
    """The exact bytes a real repeater sent for a wildcard plus one region."""
    entries = _parse_region_tree('*^ F\n pl F\n')
    assert entries == [
        {'name': '*', 'depth': 0, 'parent': None, 'flood_allowed': True,
         'is_home': True, 'is_root': True},
        {'name': 'pl', 'depth': 1, 'parent': '*', 'flood_allowed': True,
         'is_home': False, 'is_root': False},
    ]


def test_missing_f_suffix_means_flood_denied():
    entries = _parse_region_tree('*^ F\n pl F\n kra\n')
    assert [(e['name'], e['flood_allowed']) for e in entries] == [
        ('*', True), ('pl', True), ('kra', False),
    ]


def test_nesting_assigns_parents_by_indent():
    raw = '* F\n pl F\n  kra^ F\n  waw\n de\n'
    entries = _parse_region_tree(raw)
    assert [(e['name'], e['depth'], e['parent']) for e in entries] == [
        ('*', 0, None),
        ('pl', 1, '*'),
        ('kra', 2, 'pl'),
        ('waw', 2, 'pl'),
        ('de', 1, '*'),      # back out to the root, not left under `pl`
    ]
    assert next(e for e in entries if e['name'] == 'kra')['is_home'] is True


def test_region_named_f_is_not_mistaken_for_the_flood_flag():
    """`F` is a legal region name, so ` F F` is the region F with flood allowed."""
    entries = _parse_region_tree('* F\n F F\n G\n')
    assert [(e['name'], e['flood_allowed']) for e in entries] == [
        ('*', True), ('F', True), ('G', False),
    ]


def test_hash_prefix_is_stripped():
    """`#name` marks an auto-derived scope key; the name the user sees has no `#`."""
    entries = _parse_region_tree('* F\n #pl F\n')
    assert entries[1]['name'] == 'pl'


def test_blank_lines_and_empty_input_are_ignored():
    assert _parse_region_tree('') == []
    assert _parse_region_tree('\n\n') == []
    assert len(_parse_region_tree('* F\n\n pl F\n')) == 2


# ---------------- truncation ----------------
# `exportTo(reply, 160)` silently clips a tree that does not fit. A complete
# export always ends in the newline the firmware writes after the last region.

def test_short_reply_is_not_truncated():
    assert _region_tree_truncated('*^ F\n pl F\n') is False


def test_full_length_reply_without_trailing_newline_is_truncated():
    raw = '* F\n' + ''.join(f' region{i:02d} F\n' for i in range(14))
    raw = raw[:159]                      # clipped mid-line, as the firmware would
    assert len(raw) >= 158
    assert _region_tree_truncated(raw) is True


def test_a_tree_cut_short_by_an_older_radio_is_truncated():
    assert _region_tree_truncated('*^ F\n pl F\n  kr') is True
    assert _region_tree_truncated('') is False


def test_a_full_buffer_may_have_lost_lines():
    raw = '* F\n' + ''.join(f' region{i:02d} F\n' for i in range(12)) + ' region013\n'
    assert len(raw) == 159 and _region_tree_truncated(raw) is True


def test_numbers_that_would_wrap_are_refused():
    for field, value in (('flood.max', 300), ('flood.max', '-1'), ('tx', '200'),
                         ('int.thresh', '256'), ('agc.reset.interval', 1024),
                         ('multi.acks', 'on'), ('path.hash.mode', '1e3')):
        command, error = set_command(field, value)
        assert command is None and error.startswith(f'{field} must be a number')
    assert set_command('flood.max', 64) == ('set flood.max 64', None)
    assert set_command('tx', '-9') == ('set tx -9', None)
    assert set_command('dutycycle', '300') == ('set dutycycle 300', None)   # the node refuses it


def test_owner_info_is_counted_in_bytes():
    assert set_command('owner.info', 'x' * 119)[1] is None
    assert set_command('owner.info', 'x' * 120)[0] is None
    assert set_command('owner.info', 'ż' * 60)[1] == 'owner.info must be at most 119 bytes'


def test_home_or_default_of_another_region_is_no_success():
    got = region_result('set_home', 'region home pl', ' home is now pl-kra')
    assert not got['ok'] and 'pl-kra' in got['error']
    assert region_result('set_default', 'region default pl', ' default scope is now #pl')['ok']
    assert region_outcome('set_default', ' default scope is now pl-kra', 'pl') == 'failed'
    assert region_outcome('set_home', ' home is now #pl', 'pl') == 'applied'


def test_long_reply_that_ends_cleanly_is_not_truncated():
    raw = '* F\n' + ''.join(f' region{i:02d} F\n' for i in range(12)) + ' plkra F\n'
    assert len(raw) == 157 and raw.endswith('\n')
    assert _region_tree_truncated(raw) is False


# ================================================================
# Building region CLI commands
# ================================================================

@pytest.mark.parametrize('action, name, parent, expected', [
    ('add',           'pl',  '',    'region put pl'),
    ('add',           'kra', 'pl',  'region put kra pl'),
    ('add',           'pl',  '*',   'region put pl'),      # the root is implicit
    ('remove',        'pl',  '',    'region remove pl'),
    ('allow_flood',   'pl',  '',    'region allowf pl'),
    ('deny_flood',    'pl',  '',    'region denyf pl'),
    ('set_home',      'pl',  '',    'region home pl'),
    ('set_default',   'pl',  '',    'region default pl'),
    ('clear_default', '',    '',    'region default <null>'),
    ('save',          '',    '',    'region save'),
    ('allow_flood',   '*',   '',    'region allowf *'),
])
def test_region_command_builds(action, name, parent, expected):
    cmd, err = _region_command(action, name, parent)
    assert err is None
    assert cmd == expected


@pytest.mark.parametrize('action, name', [
    ('add',         'pl;reboot'),   # command separator
    ('add',         'ab cd'),       # a space would become the parent argument
    ('add',         'a' * 31),      # over the firmware's 30-byte field
    ('add',         ''),            # no name
    ('add',         '*'),           # the wildcard cannot be created
    ('remove',      '*'),           # nor deleted
    ('set_default', '*'),           # nor made the default scope
    ('bogus',       'pl'),          # unknown action
])
def test_region_command_rejects(action, name):
    cmd, err = _region_command(action, name, '')
    assert cmd is None
    assert err


# ================================================================
# Descendants — the cycle guard behind Settings → Regions → Move
# ================================================================
#
# `region put <name> <parent>` re-parents an existing region, and the firmware
# refuses only the direct self-parent case. Moving a region into one of its own
# descendants is accepted and detaches that branch from the wildcard root, so it
# disappears from the `region` listing entirely (printChildRegions recurses down
# from the root) while still occupying table slots. The UI can then no longer
# show it, let alone fix it — hence this guard, on both sides.

# The hierarchy captured from MarWoj Mobile Observer:
#   * / pl / pl-ma / {pl-krk, pl-kra}, pl / pl-sk
_LIVE_TREE = '*^ F\n pl F\n  pl-ma F\n   pl-krk F\n   pl-kra F\n  pl-sk F\n'


@pytest.mark.parametrize('name, expected', [
    ('pl',     {'pl-ma', 'pl-krk', 'pl-kra', 'pl-sk'}),
    ('pl-ma',  {'pl-krk', 'pl-kra'}),   # grandchildren count, not just children
    ('pl-krk', set()),                  # a leaf has none
    ('pl-sk',  set()),
    ('*',      {'pl', 'pl-ma', 'pl-krk', 'pl-kra', 'pl-sk'}),
    ('nope',   set()),                  # unknown name is simply childless
])
def test_region_descendants(name, expected):
    assert _region_descendants(_parse_region_tree(_LIVE_TREE), name) == expected


def test_descendants_terminates_on_a_pre_existing_cycle():
    """A map already holding a cycle must not spin the walk forever.

    Reachable in practice: a cycle made through the CLI survives in the table
    even though the tree stops showing it, so a later read can hand us one.
    """
    cyclic = [
        {'name': 'a', 'parent': 'b'},
        {'name': 'b', 'parent': 'a'},
        {'name': 'c', 'parent': None},
    ]
    assert _region_descendants(cyclic, 'a') == {'a', 'b'}


def test_moving_into_a_descendant_is_what_the_guard_catches():
    entries = _parse_region_tree(_LIVE_TREE)
    # pl-krk sits under pl-ma, so pl-ma must not be movable into it.
    assert 'pl-krk' in _region_descendants(entries, 'pl-ma')
    # Sideways between branches is fine.
    assert 'pl-sk' not in _region_descendants(entries, 'pl-ma')
