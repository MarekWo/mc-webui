"""Import rules of the v3 layout (docs/v3/audit.md section 12).

`app/domain` is pure: it may import only side-effect-free stdlib modules,
pycryptodome and itself. Imports inside functions count too.
"""
import ast
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / 'app'

DOMAIN_ALLOWED = {
    'hashlib', 'hmac', 'struct', 'typing', 're', 'json', 'dataclasses', 'enum',
    'collections', 'itertools', 'functools', 'math', 'base64', 'binascii',
    'urllib', '__future__', 'Crypto',
}


def imported_modules(source: str, package: str):
    """Absolute module names imported anywhere in ``source``."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                base = package.split('.')
                base = base[:len(base) - node.level + 1]
                yield '.'.join(base + ([node.module] if node.module else []))
            else:
                yield node.module


def domain_violations(source: str, package: str = 'app.domain'):
    bad = []
    for mod in imported_modules(source, package):
        top = mod.split('.')[0]
        if mod == 'app.domain' or mod.startswith('app.domain.'):
            continue
        if top in DOMAIN_ALLOWED:
            continue
        bad.append(mod)
    return bad


def domain_files():
    return sorted((APP / 'domain').rglob('*.py'))


@pytest.mark.parametrize('path', domain_files(), ids=lambda p: p.name)
def test_domain_is_pure(path):
    package = 'app.domain'
    assert domain_violations(path.read_text(encoding='utf-8'), package) == []


def test_checker_catches_bad_imports():
    src = (
        'import flask\n'
        'from app.database import Database\n'
        'from . import packets\n'
        'from ..routes import api\n'
        'def f():\n'
        '    import sqlite3\n'
        '    from meshcore import EventType\n'
    )
    assert domain_violations(src) == [
        'flask', 'app.database', 'app.routes', 'sqlite3', 'meshcore']
