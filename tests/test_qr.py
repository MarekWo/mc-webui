"""QR codes drawn without Pillow (app/qr.py): the PNG holds exactly the
modules qrcode computed, and both endpoints serve one. Whether a phone reads it
was checked by hand with a decoder; there is none in the test image."""

import base64
import io

import png
import pytest
import qrcode

from app.qr import LOW, MEDIUM, qr_png

PNG_MAGIC = b'\x89PNG\r\n\x1a\n'
URI = 'mcwebui://pair?v=1&url=https%3A%2F%2Fmc.example.org&code=ABCDE-FGHIJ&fp=' + 'ab' * 32


def pixels(data):
    width, height, rows, info = png.Reader(bytes=data).read()
    top = 2 ** info['bitdepth'] - 1
    return width, height, [[v == 0 for v in row] if info['greyscale'] else pytest.fail('not grey')
                           for row in rows], top


@pytest.mark.parametrize('text', ['x', URI, '{"name": "zażółć", "key": "00ff"}'])
@pytest.mark.parametrize('box,border,level', [(8, 3, MEDIUM), (10, 4, LOW), (10, 4, MEDIUM)])
def test_png_matches_the_computed_matrix(text, box, border, level):
    data = qr_png(text, box_size=box, border=border, error_correction=level)
    assert data.startswith(PNG_MAGIC)
    qr = qrcode.QRCode(border=border, error_correction=level)
    qr.add_data(text)
    qr.make(fit=True)
    matrix = qr.get_matrix()             # border included
    width, height, dark, top = pixels(data)
    assert width == height == len(matrix) * box
    assert all(dark[y * box + dy][x * box + dx] == matrix[y][x]
               for y in range(len(matrix)) for x in range(len(matrix))
               for dy in (0, box - 1) for dx in (0, box - 1))


def test_no_pillow_needed():
    """Pillow must not creep back in through another requirement unnoticed:
    on arm/v7 it cannot load in our image."""
    import pathlib
    reqs = (pathlib.Path(__file__).parent.parent / 'requirements.txt').read_text(encoding='utf-8')
    assert not any(line.lower().startswith('pillow') for line in reqs.splitlines())


def test_channel_qr_endpoint(monkeypatch):
    pytest.importorskip('meshcore', reason='app.routes.api needs the meshcore lib')
    from flask import Flask
    from app.routes import api

    monkeypatch.setattr(api.cli, 'get_channels',
                        lambda: (True, [{'index': 3, 'name': '#test', 'key': '00' * 16}]))
    app = Flask(__name__)
    app.register_blueprint(api.api_bp)
    client = app.test_client()
    url = '/api/channels/3/qr'
    raw = client.get(url + '?format=png')
    assert raw.status_code == 200 and raw.mimetype == 'image/png'
    assert raw.data.startswith(PNG_MAGIC)
    body = client.get(url).get_json()
    prefix = 'data:image/png;base64,'
    assert body['qr_image'].startswith(prefix)
    png.Reader(file=io.BytesIO(base64.b64decode(body['qr_image'][len(prefix):]))).read()
