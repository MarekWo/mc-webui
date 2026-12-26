"""gzip of API answers and static files (app/web/compress.py), and the brief contact list."""

import gzip
import json

import pytest

GZ = {'Accept-Encoding': 'gzip'}
BRIEF = '/api/contacts/cached?format=brief'


@pytest.fixture
def contacts(db):
    for i in range(40):
        db.upsert_contact(public_key=f'{i:064x}', name=f'Node {i}', type=2, source='advert',
                          adv_lat=52.0 + i / 100 if i else None, adv_lon=21.0 if i else None)


def test_json_is_gzipped_and_unchanged(client, contacts):
    plain, packed = client.get(BRIEF), client.get(BRIEF, headers=GZ)
    assert 'Content-Encoding' not in plain.headers
    assert packed.headers['Content-Encoding'] == 'gzip'
    assert int(packed.headers['Content-Length']) == len(packed.data) < len(plain.data) / 2
    assert json.loads(gzip.decompress(packed.data)) == plain.json
    for r in (plain, packed):
        assert 'Accept-Encoding' in r.headers['Vary']


def test_a_client_that_refuses_gzip_gets_none(client, contacts):
    r = client.get(BRIEF, headers={'Accept-Encoding': 'gzip;q=0'})
    assert 'Content-Encoding' not in r.headers and r.json['success']


def test_small_answers_stay_plain(client):
    assert 'Content-Encoding' not in client.get('/api/contacts/cached?format=count', headers=GZ).headers


def test_static_file_is_gzipped_and_revalidates(client):
    path = '/static/js/dm.js'
    plain = client.get(path)
    for _ in range(2):                      # the second one from the cache
        r = client.get(path, headers=GZ)
        assert r.headers['Content-Encoding'] == 'gzip'
        assert gzip.decompress(r.data) == plain.data
    again = client.get(path, headers={**GZ, 'If-None-Match': r.headers['ETag']})
    assert again.status_code == 304 and not again.data
    part = client.get(path, headers={**GZ, 'Range': 'bytes=0-9'})
    assert part.status_code == 206 and part.data == plain.data[:10]


def test_pages_with_the_csrf_token_are_never_gzipped(client):
    for page in ('/', '/dm?conversation=pk_abc'):
        r = client.get(page, headers=GZ)
        assert r.status_code == 200 and len(r.data) > 1024
        assert 'Content-Encoding' not in r.headers


def test_token_answers_are_never_gzipped(app):
    from flask import jsonify
    from app.web.compress import compress
    with app.test_request_context('/api/v1/auth/me', headers=GZ):
        assert 'Content-Encoding' not in compress(jsonify(x='a' * 5000)).headers


def test_images_are_left_alone(client):
    assert 'Content-Encoding' not in client.get('/static/favicon.ico', headers=GZ).headers


def test_brief_contacts_have_what_the_chat_pages_read(client, contacts):
    full = {c['public_key']: c for c in client.get('/api/contacts/cached?format=full').json['contacts']}
    brief = client.get(BRIEF).json
    assert brief['count'] == len(full) == 40
    for c in brief['contacts']:
        same = full[c['public_key']]
        assert all(same[k] == v for k, v in c.items())
        assert {'public_key', 'name', 'source', 'type_label'} <= set(c)
        assert ('adv_lat' in c) == ('adv_lon' in c) == (same['adv_lat'] is not None)
