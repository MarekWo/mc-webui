"""GET /api/v1/sync?since=&limit= (R16): what changed since a cursor.

Without ``since`` (or with one this server cannot continue) the answer is
``resync_required`` with the head cursor: store it, re-read the resources,
then follow /sync from it. Viewers do not see owner-only event types; the
cursor still moves past them.
"""

from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp
from app.api.v1.errors import error
from app.auth.guard import current_role
from app.services.sync import DEFAULT_LIMIT, MAX_LIMIT, SyncService


@api_v1_bp.route('/sync', methods=['GET'])
def get_sync():
    raw = request.args.get('limit')
    try:
        limit = DEFAULT_LIMIT if raw in (None, '') else int(raw)
    except ValueError:
        limit = 0
    if not 1 <= limit <= MAX_LIMIT:
        return error('invalid_request', 400, f'limit must be an integer from 1 to {MAX_LIMIT}')
    service = SyncService(lambda: current_app.db)
    return jsonify(service.page(request.args.get('since'), limit, current_role()))
