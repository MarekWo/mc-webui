"""WSGI entry point for gunicorn (ADR-006: gthread, one worker).

    gunicorn -c gunicorn.conf.py app.wsgi:app

Never with --preload: create_app() starts the radio thread, which must live in
the worker process. `python -m app.main` (Werkzeug dev server) stays for
development.
"""

from app.main import create_app

app = create_app()
