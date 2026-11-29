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


# Modules that must not reach up into the web layer (R2: they publish on the
# event bus instead of calling Socket.IO or the route module).
NO_WEB = {
    'device_manager.py': ('app.routes', 'app.web', 'flask', 'flask_socketio'),
    'observer.py': ('app.routes', 'app.web', 'flask', 'flask_socketio'),
    'log_handler.py': ('app.routes', 'app.web', 'flask', 'flask_socketio'),
    'events/bus.py': ('app', 'flask', 'flask_socketio'),
    'radio/commands.py': ('app', 'flask', 'flask_socketio', 'meshcore'),
    'radio/gateway.py': ('app.routes', 'app.web', 'app.database', 'app.device_manager', 'flask', 'flask_socketio'),
}


def forbidden(source, package, prefixes):
    return [m for m in imported_modules(source, package)
            if any(m == p or m.startswith(p + '.') for p in prefixes)]


@pytest.mark.parametrize('rel', sorted(NO_WEB))
def test_core_modules_do_not_import_the_web_layer(rel):
    path = APP / rel
    package = 'app.' + '.'.join(Path(rel).parent.parts) if Path(rel).parent.parts else 'app'
    assert forbidden(path.read_text(encoding='utf-8'), package, NO_WEB[rel]) == []


# R4: one module opens database connections, so the test suite's fast-sqlite
# patch (conftest._fast_sqlite) and, later, the single writer (R6) see them all.
SQLITE_CONNECT_ALLOWED = {
    'storage/connection.py',
    'main.py',   # _resolve_db_path: read-only peek at candidate files at startup
    'storage/legacy_data.py',   # R19: read-only peek before any Database opens
}


def test_only_the_storage_layer_opens_sqlite_connections():
    offenders = []
    for path in APP.rglob('*.py'):
        rel = path.relative_to(APP).as_posix()
        if rel in SQLITE_CONNECT_ALLOWED:
            continue
        if 'sqlite3.connect(' in path.read_text(encoding='utf-8'):
            offenders.append(rel)
    assert offenders == []


# R7+: services sit under the web layer and above radio/storage/domain/events.
# They never import Flask (ADR-006 keeps ASGI open), the facade or the app
# factory, and never meshcore itself: radio-specific code lives in app/radio.
SERVICES_FORBIDDEN = ('flask', 'flask_socketio', 'flask_sock', 'werkzeug', 'app.routes',
                      'app.web', 'app.api', 'app.main', 'app.device_manager', 'meshcore')


def services_files():
    return sorted((APP / 'services').rglob('*.py'))


@pytest.mark.parametrize('path', services_files(), ids=lambda p: p.name)
def test_services_do_not_import_web_flask_or_meshcore(path):
    rel = path.relative_to(APP)
    package = 'app.' + '.'.join(rel.parent.parts)
    assert forbidden(path.read_text(encoding='utf-8'), package, SERVICES_FORBIDDEN) == []
