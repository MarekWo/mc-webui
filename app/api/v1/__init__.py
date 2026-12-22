"""/api/v1: the versioned, domain-level API (ADR-003). Thin adapters: parse,
authorise (the global guard already did), call a service, return JSON.

Errors are ``{"error": {"code": "...", "message": "..."}}`` with an HTTP
status from app/api/v1/errors.py (R16); the auth endpoints use the same shape.
"""

from flask import Blueprint

api_v1_bp = Blueprint('api_v1', __name__, url_prefix='/api/v1')

from app.api.v1 import errors  # noqa: E402
from app.api.v1 import radio_guard  # noqa: E402,F401
from app.api.v1 import auth  # noqa: E402,F401  (registers routes)
from app.api.v1 import server  # noqa: E402,F401
from app.api.v1 import sync  # noqa: E402,F401
from app.api.v1 import resources  # noqa: E402,F401
from app.api.v1 import sending  # noqa: E402,F401
from app.api.v1 import message_details  # noqa: E402,F401
from app.api.v1 import channels  # noqa: E402,F401
from app.api.v1 import contacts  # noqa: E402,F401
from app.api.v1 import contact_cleanup  # noqa: E402,F401  (revision 14)
from app.api.v1 import operations  # noqa: E402,F401
from app.api.v1 import ws  # noqa: E402,F401
from app.api.v1 import notifications  # noqa: E402,F401
from app.api.v1 import search  # noqa: E402,F401
from app.api.v1 import settings  # noqa: E402,F401
from app.api.v1 import rooms  # noqa: E402,F401
from app.api.v1 import repeaters  # noqa: E402,F401
from app.api.v1 import observer  # noqa: E402,F401  (revision 10)

errors.install_blueprint(api_v1_bp)
