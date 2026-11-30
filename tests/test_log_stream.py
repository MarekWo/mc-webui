"""The live log stream goes to let-in viewers only (real Flask-SocketIO).

Run: python -m pytest tests/test_log_stream.py -v
"""

import logging

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from flask import Flask  # noqa: E402
from flask_socketio import SocketIO  # noqa: E402

from app import demo_guard  # noqa: E402
from app import main as main_module  # noqa: E402
from app.log_handler import MemoryLogHandler  # noqa: E402


def build(connect):
    app = Flask(__name__)
    socketio = SocketIO(app, async_mode='threading')
    socketio.on_event('connect', connect, namespace='/logs')
    return app, socketio, MemoryLogHandler(socketio=socketio)


def log(handler, text):
    handler.emit(logging.LogRecord('t', logging.INFO, __file__, 1, text, (), None))


def messages(client):
    return [e['args'][0]['message'] for e in client.get_received('/logs')
            if e['name'] == 'log_entry']


def test_a_viewer_gets_the_log(monkeypatch):
    monkeypatch.setattr(demo_guard, 'is_unlocked', lambda request: True)
    app, socketio, handler = build(main_module.handle_logs_connect)
    client = socketio.test_client(app, namespace='/logs')

    log(handler, 'hello')

    assert messages(client) == ['hello']


def test_nothing_reaches_a_client_before_it_is_let_in(monkeypatch):
    """A line logged while the connect handler still runs must not go out:
    the client is already in the namespace then, let in or not."""
    monkeypatch.setattr(demo_guard, 'is_unlocked', lambda request: True)

    def connect():
        log(handler, 'before the decision')
        return main_module.handle_logs_connect()

    app, socketio, handler = build(connect)
    client = socketio.test_client(app, namespace='/logs')
    log(handler, 'after')

    assert messages(client) == ['after']
