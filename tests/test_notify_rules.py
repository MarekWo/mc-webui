"""The notification decision (R17, app/domain/notify_rules.py).

Pins the semantics the browser had in app.js before R17 (badge at app.js
socket handler, popup in channelMessageWantsAttention), now made once on
the server.
"""
import ast
from pathlib import Path

from app.domain import notify_rules as nr
from app.domain.notify_rules import Decision, NotifyContext, evaluate

MENTIONS = {'id': 'p1', 'name': 'Mentions', 'match': 'any', 'rules': [{'type': 'mention'}]}
BOTH = {'id': 'p2', 'name': 'Both', 'match': 'all',
        'rules': [{'type': 'sender', 'value': 'Ala'}, {'type': 'text', 'value': 'Kraków'}]}
EMPTY = {'id': 'p3', 'name': 'Empty', 'match': 'any', 'rules': []}

CTX = NotifyContext(profiles={'p1': MENTIONS, 'p2': BOTH, 'p3': EMPTY},
                    channel_profiles={1: 'p1', 2: 'p2', 3: 'p3', 4: 'gone'},
                    muted=frozenset({5}))


def chan(idx, sender='Bob', content='hello', **kw):
    return dict(type='channel', channel_idx=idx, sender=sender, content=content, id=1, **kw)


def test_plain_channel_alerts():
    d = evaluate(chan(0), CTX, 'MarWoj')
    assert d == Decision('all') and d.alerts and d.counts


def test_own_message_neither_counts_nor_alerts():
    d = evaluate(chan(0, is_own=True), CTX, 'MarWoj')
    assert d.attention == 'own' and not d.alerts and not d.counts


def test_muted_counts_but_does_not_alert():
    d = evaluate(chan(5), CTX, 'MarWoj')
    assert d.attention == 'muted' and d.counts and not d.alerts


def test_mention_profile_passes_and_names_the_profile():
    d = evaluate(chan(1, content='hey marwoj, you there?'), CTX, 'MarWoj')
    assert d == Decision('profile', 'p1') and d.alerts


def test_mention_profile_fails_quietly():
    d = evaluate(chan(1, content='nothing for you'), CTX, 'MarWoj')
    assert d.attention == 'quiet' and not d.counts and not d.alerts


def test_mention_without_own_name_never_passes():
    assert evaluate(chan(1, content='marwoj'), CTX, '').attention == 'quiet'


def test_all_mode_needs_every_rule_and_folds_diacritics():
    assert evaluate(chan(2, sender='ala ma kota', content='w KRAKOWIE'), CTX, '').attention == 'profile'
    assert evaluate(chan(2, sender='Ola', content='krakow'), CTX, '').attention == 'quiet'


def test_profile_without_rules_passes_nothing():
    assert evaluate(chan(3, content='anything'), CTX, '').attention == 'quiet'


def test_unknown_profile_fails_open():
    assert evaluate(chan(4), CTX, '').attention == 'all'


def test_dm_always_alerts():
    d = evaluate({'type': 'dm', 'sender': 'Alice', 'content': 'x', 'id': 7}, CTX, '')
    assert d.attention == 'dm' and d.alerts and d.counts


def test_bad_channel_index_fails_open():
    assert evaluate(chan(None), CTX, '').attention == 'all'


def test_domain_module_imports_nothing_from_the_project_or_flask():
    tree = ast.parse(Path(nr.__file__).read_text(encoding='utf-8'))
    names = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    names += [n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module]
    assert not [m for m in names if m.startswith(('app', 'flask'))]
