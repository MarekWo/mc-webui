"""gzip for what the browser downloads: API answers, scripts and styles.

HTML pages stay uncompressed on purpose. They carry the session's CSRF token
and can echo a URL parameter (/dm?conversation=), and the size of a compressed
page like that gives the token away bit by bit (BREACH). /api/v1/auth hands
out tokens and codes, so it is left out too.
"""

import gzip
import threading
from collections import OrderedDict

from flask import request

MIN_BYTES = 1024            # below this the header costs what gzip saves
LEVEL = 5
TYPES = frozenset({'application/json', 'application/javascript', 'text/javascript', 'text/css',
                   'image/svg+xml', 'application/manifest+json'})
NEVER = ('/api/v1/auth/',)

# Files change only with a deploy: compress each once, not on every request.
MAX_FILES = 64
_files = OrderedDict()      # (path, etag) -> bytes
_files_lock = threading.Lock()


def _compress(response) -> bytes:
    etag = response.get_etag()[0]
    if request.endpoint != 'static' or not etag:
        return gzip.compress(response.get_data(), LEVEL, mtime=0)
    key = (request.path, etag)
    with _files_lock:
        if key in _files:
            _files.move_to_end(key)
            return _files[key]
    body = gzip.compress(response.get_data(), LEVEL, mtime=0)
    with _files_lock:
        _files[key] = body
        while len(_files) > MAX_FILES:
            _files.popitem(last=False)
    return body


def compress(response):
    """after_request: gzip the body when the client takes it and it pays off."""
    if (request.method != 'GET' or response.status_code != 200
            or response.mimetype not in TYPES or request.path.startswith(NEVER)
            or 'Content-Encoding' in response.headers):
        return response
    response.vary.add('Accept-Encoding')
    if not request.accept_encodings['gzip']:
        return response
    size = response.content_length
    if size is None and response.is_streamed and not response.direct_passthrough:
        return response         # a generator: leave it streaming
    if size is not None and size < MIN_BYTES:
        return response
    response.direct_passthrough = False     # a file: read it
    body = _compress(response)
    etag = response.get_etag()[0]
    response.set_data(body)                 # sets Content-Length as well
    response.headers['Content-Encoding'] = 'gzip'
    response.headers.pop('Accept-Ranges', None)
    if etag:
        # Same content, other bytes: weak. If-None-Match still matches it.
        response.set_etag(etag, weak=True)
    return response


def install(app) -> None:
    app.after_request(compress)
