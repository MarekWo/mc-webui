"""GET /search (G3): full-text search in the messages the caller may read."""

from flask import current_app, jsonify, request

from app.api.v1 import api_v1_bp, dto
from app.auth.guard import current_role
from app.services.search import PageTokens, SearchService


@api_v1_bp.route('/search', methods=['GET'])
def search_messages():
    page = SearchService(
        lambda: current_app.db, chat_only=current_role() != 'owner',
        page_tokens=PageTokens(current_app.instance_keys.search_key)).page(
        request.args.get('q'), conversation=request.args.get('conversation'),
        before=request.args.get('before'), limit=request.args.get('limit'))
    return jsonify({'results': [{'message': dto.message(space, row),
                                 'snippet': {'text': s['text'], 'ranges': s['ranges']}}
                                for space, row, s in page['results']],
                    'next': page['next'], 'truncated': page['truncated']})
