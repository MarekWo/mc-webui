"""gunicorn settings for mc-server (ADR-006, stack A).

One worker: the radio connection cannot be shared by two processes. 192
threads: each open WebSocket holds one for its life; app/web/connections.py
has the budget. The worker class is gthread that reads a request before it
gives it a thread (app/web/worker.py). No preload: the radio thread starts in the
worker. SIGTERM: the worker stops the radio and the databases itself, then
exits; gunicorn's own graceful wait would sit out every open WebSocket
(measured 11.9 s and no radio stop without this hook, 1.07 s with it).
"""

import os

bind = f"{os.environ.get('FLASK_HOST', '0.0.0.0')}:{os.environ.get('FLASK_PORT', '5000')}"
workers = 1
worker_class = 'app.web.worker.Worker'
threads = int(os.environ.get('MC_GUNICORN_THREADS', '192'))
preload_app = False
timeout = 120             # a radio call can take tens of seconds on a 2.x route
graceful_timeout = 8      # inside Docker's 10 s stop window
keepalive = 5
accesslog = None          # the app logs requests itself (werkzeug logger is quiet here)
errorlog = '-'
loglevel = os.environ.get('MC_LOG_LEVEL', 'info').lower()
forwarded_allow_ips = '*' if os.environ.get('MC_TRUST_PROXY', 'false').lower() == 'true' else '127.0.0.1'

# 0 = no limit of gunicorn's own (its default of 4094 refused update polls that
# list many read markers; it allows no other value above 8190). The worker
# bounds the whole head: MAX_HEAD, 64 KiB (app/web/worker.py).
limit_request_line = 0

# SCRIPT_NAME / PATH_INFO as request headers: no proxy of ours sends them
forwarder_headers = ''


def post_worker_init(worker):
    import signal
    import sys

    def on_sigterm(signum, frame):
        try:
            from app import main
            main.shutdown()           # radio, scheduler, both databases (bounded ~6 s)
        finally:
            sys.stdout.flush()
            sys.stderr.flush()
            os._exit(0)               # open WebSockets would keep the worker alive

    signal.signal(signal.SIGTERM, on_sigterm)
    signal.signal(signal.SIGINT, on_sigterm)
