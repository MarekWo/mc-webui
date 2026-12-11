"""Revision 9 of /api/v1: the sign-on hardening (tests/test_auth_app_signin.py),
the battery's own time (tests/test_api_v1_device.py) and the favourite flag of
direct conversations."""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.api.v1.server import API_REVISION  # noqa: E402

V1 = '/api/v1'


def test_revision(make_app):
    body = make_app().test_client().get(f'{V1}/server').get_json()
    assert API_REVISION >= 9 and body['api_revision'] == API_REVISION


@pytest.mark.parametrize('flags, favourite', [(0, False), (1, True), (3, True), (2, False)])
def test_direct_conversation_shows_the_contacts_favourite_flag(make_app, db, flags, favourite):
    pk = 'c1' * 32
    db.upsert_contact(pk, 'Kosu', type=1, flags=flags)
    db.insert_direct_message(pk, 'in', 'hello', 1000)
    client = make_app(auth='off').test_client()
    convs = client.get(f'{V1}/conversations').get_json()['conversations']
    assert [c['favorite'] for c in convs if c['kind'] == 'direct'] == [favourite]
    one = client.get(f'{V1}/conversations/d:{pk}').get_json()['conversation']
    assert one['favorite'] is favourite

