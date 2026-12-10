"""
Contract of the non-/api routes: HTML pages, the two health checks the
Docker healthcheck and the host watchdog rely on, the i18n catalogue and
static files (v3 stage 2; tests/test_api_contract.py covers /api).

Run: python -m pytest tests/test_views_contract.py -v
"""

import pytest

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from app.config import config  # noqa: E402
from app.i18n import catalog_url  # noqa: E402

pytestmark = [pytest.mark.characterization]

PAGES = ['/', '/console', '/contacts/add', '/contacts/existing', '/contacts/manage',
         '/contacts/pending', '/dm', '/logs', '/path-analyzer', '/repeaters',
         '/repeaters/manage']

# The auth pages (R13) are covered by tests/test_auth_web.py.
AUTH_PAGES = {'/login', '/setup', '/logout', '/devices',
              '/auth/app-signin'}   # revision 8: tests/test_auth_app_signin.py

COVERED = set(PAGES) | AUTH_PAGES | {'/health', '/health/strict', '/i18n/<path:filename>',
                                     '/static/<path:filename>'}


def test_every_non_api_rule_is_covered(app):
    rules = {r.rule for r in app.url_map.iter_rules() if not r.rule.startswith('/api')}
    assert rules == COVERED


@pytest.mark.parametrize('path', PAGES)
def test_pages_render_without_a_device(client, path):
    response = client.get(path)
    assert response.status_code == 200
    assert response.mimetype == 'text/html'


@pytest.mark.parametrize('path', PAGES)
def test_pages_render_on_a_connected_device(device_client, path):
    assert device_client.get(path).status_code == 200


class TestHealth:
    def test_ok(self, client):
        response = client.get('/health')
        assert (response.status_code, response.get_data(as_text=True)) == (200, 'OK')

    def test_ble_permanent_failure_is_503(self, app, client):
        app.device_manager._ble_permanently_failed = True
        response = client.get('/health')
        assert (response.status_code, response.get_data(as_text=True)) == (
            503, 'BLE connection permanently failed')


class TestHealthStrict:
    def test_not_connected_is_ok(self, client):
        response = client.get('/health/strict')
        assert (response.status_code, response.get_json()) == (
            200, {'status': 'ok', 'reason': 'not_connected'})

    def test_ble_permanent_failure(self, app, client):
        app.device_manager._ble_permanently_failed = True
        response = client.get('/health/strict')
        assert (response.status_code, response.get_json()) == (
            503, {'status': 'fail', 'reason': 'ble_permanent_failure'})

    def test_connected_and_healthy(self, device, device_client):
        response = device_client.get('/health/strict')
        assert (response.status_code, response.get_json()) == (
            200, {'status': 'ok', 'consecutive_stats_failures': 0,
                  'seconds_since_last_rx': None})

    def test_consecutive_stats_failures(self, device, device_client):
        from app.routes.views import HEALTH_STRICT_MAX_STATS_FAILURES as limit
        device.dm._consecutive_stats_failures = limit
        response = device_client.get('/health/strict')
        assert (response.status_code, response.get_json()) == (
            503, {'status': 'fail', 'reason': 'consecutive_stats_failures', 'count': limit})

    @pytest.mark.parametrize('transport, expected', [('serial', 503), ('tcp', 503), ('ble', 200)])
    def test_rx_stale(self, device, device_client, monkeypatch, transport, expected):
        import time
        from app.routes.views import HEALTH_STRICT_MAX_RX_STALE_SEC as limit
        monkeypatch.setattr(config, 'MC_BLE_ADDRESS', 'AA:BB' if transport == 'ble' else '')
        monkeypatch.setattr(config, 'MC_TCP_HOST', '10.0.0.5' if transport == 'tcp' else '')
        device.dm._last_rx_at = time.time() - limit - 10
        response = device_client.get('/health/strict')
        assert response.status_code == expected
        if expected == 503:
            assert response.get_json()['reason'] == 'rx_stale'


class TestI18nAndStatic:
    @pytest.mark.parametrize('lang', ['en', 'pl'])
    def test_catalog_url_serves_javascript(self, client, lang):
        response = client.get(catalog_url(lang))
        assert response.status_code == 200
        assert response.mimetype in ('application/javascript', 'text/javascript')

    @pytest.mark.parametrize('path', ['/i18n/en.json', '/i18n/xx.12345678.js'])
    def test_bad_catalog_names_are_404(self, client, path):
        assert client.get(path).status_code == 404

    def test_static_file(self, client):
        response = client.get('/static/js/app.js')
        assert response.status_code == 200
        response.close()
