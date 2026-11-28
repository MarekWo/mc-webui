"""
Tests for the restart backoff in the host watchdog (scripts/watchdog/watchdog.py).

When a TCP or BLE radio stops answering, restarting the container cannot
bring it back, and each restart throws away in-memory state. On 2026-11-28
the test server's Heltec V4 over WiFi went silent for 75 minutes and the
watchdog restarted the container 71 times. These tests replay that and check
that the restarts are now spaced out, that the streak survives a single clean
check, that it ends once the device is back, and that serial radios keep the
old quick restarts their USB reset depends on.

The watchdog lives outside the app package. These tests need the scripts/
folder next to tests/; they are skipped where it is not there (the image has
no scripts/watchdog, so mount it: -v <repo>/scripts:/app/scripts:ro).

Run: python -m pytest tests/test_watchdog.py -v
"""

import importlib.util
from pathlib import Path

import pytest

WATCHDOG_PATH = Path(__file__).resolve().parent.parent / 'scripts' / 'watchdog' / 'watchdog.py'

pytestmark = [
    pytest.mark.skipif(
        not WATCHDOG_PATH.exists(), reason='scripts/watchdog/watchdog.py is not available here'),
    # The watchdog is a Linux host service: it imports fcntl at module level.
    pytest.mark.skipif(
        importlib.util.find_spec('fcntl') is None, reason='the watchdog needs fcntl (Linux only)'),
]

STATUS = {'name': 'mc-webui', 'exists': True, 'status': 'running', 'health': 'healthy'}

NO_RESPONSE = "meshcore - ERROR - No response from meshcore node, disconnecting"
SELF_INFO_EMPTY = "app.device_manager - ERROR - Device connected but self_info is empty"
GAVE_UP = "app.device_manager - ERROR - Failed to connect after 10 attempts"
CONNECTED = "app.device_manager - INFO - Connected to device: MarWoj (key: 1a2b3c4d...)"


@pytest.fixture
def wd(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location('mc_watchdog_under_test', WATCHDOG_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'LOG_FILE', str(tmp_path / 'watchdog.log'))
    return module


class FakeApp:
    """The container as the watchdog sees it: a log that grows over time.

    While the radio is down, each connection attempt fails about 20 s in, a
    few seconds apart, and after ten of them (about five minutes) the app
    gives up and goes quiet. Once the radio is back, the next attempt
    connects. A restart starts the attempts over.
    """

    def __init__(self, radio_down):
        self.radio_down = radio_down  # callable: t -> bool
        self.lines = []               # (t, text)
        self.restarts = []
        self.started_at = 0.0
        self.connected = False
        self.next_attempt_at = 0.0
        self.attempts = 0

    def advance(self, until):
        while not self.connected and self.attempts < 10 and self.next_attempt_at <= until:
            t = self.next_attempt_at
            self.attempts += 1
            if self.radio_down(t):
                self.lines.append((t + 20, NO_RESPONSE))
                self.lines.append((t + 20, SELF_INFO_EMPTY))
                if self.attempts == 10:
                    self.lines.append((t + 20, GAVE_UP))
                self.next_attempt_at = t + 25 + min(5 * self.attempts, 30)
            else:
                self.lines.append((t + 1, CONNECTED))
                self.connected = True

    def logs_since(self, now, since):
        assert since.endswith('s')
        start = now - int(since[:-1])
        self.advance(now)
        return '\n'.join(text for t, text in self.lines if start <= t <= now)

    def restart(self, now):
        self.restarts.append(now)
        self.started_at = now
        self.connected = False
        self.attempts = 0
        self.next_attempt_at = now


def drive(wd, monkeypatch, app, start, end, step=30, backoff=None):
    """Run the TCP check every `step` seconds from `start` to `end`."""
    backoff = backoff or wd.RestartBackoff()
    clock = {'now': start}

    monkeypatch.setattr(wd, 'get_recent_logs',
                        lambda name, since='2m': app.logs_since(clock['now'], since))
    monkeypatch.setattr(wd, 'get_container_logs', lambda name, lines=100: '')
    monkeypatch.setattr(wd, 'is_tcp_connection', lambda: True)
    monkeypatch.setattr(wd, 'is_ble_connection', lambda: False)
    monkeypatch.setattr(wd, 'count_recent_restarts', lambda name, minutes=8: 0)
    monkeypatch.setattr(wd.time, 'time', lambda: clock['now'])

    def fake_restart(name):
        app.restart(clock['now'])
        return True
    monkeypatch.setattr(wd, 'restart_container', fake_restart)

    t = start
    while t <= end:
        clock['now'] = t
        wd.check_network_device('mc-webui', STATUS, backoff=backoff, now=t)
        t += step
    return backoff


# ================================================================
# The delay schedule
# ================================================================

class TestDelaySchedule:
    def test_first_restarts_are_free_then_doubling_up_to_the_cap(self, wd):
        b = wd.RestartBackoff(free_restarts=3, base=120, maximum=900)
        assert [b.delay_after(n) for n in range(1, 9)] == [0, 0, 120, 240, 480, 900, 900, 900]

    def test_log_window_never_reaches_back_before_the_last_restart(self, wd):
        b = wd.RestartBackoff()
        assert b.log_window(1000) == '120s'
        b.record_restart(1000)
        assert b.log_window(1030) == '31s'
        assert b.log_window(1500) == '120s'


# ================================================================
# The policy, one check at a time
# ================================================================

class TestObserve:
    def test_healthy_device_never_restarts(self, wd):
        b = wd.RestartBackoff()
        assert b.observe(0, unresponsive=False, connected=True) == 'ok'
        assert b.streak == 0

    def test_first_failure_restarts_at_once(self, wd):
        b = wd.RestartBackoff()
        assert b.observe(0, unresponsive=True, connected=False) == 'restart'

    def test_failure_inside_the_delay_is_skipped(self, wd):
        b = wd.RestartBackoff(free_restarts=1, base=120)
        b.record_restart(0)
        assert b.observe(60, unresponsive=True, connected=False) == 'skip'
        assert b.observe(120, unresponsive=True, connected=False) == 'restart'

    def test_one_clean_check_does_not_end_the_streak(self, wd):
        b = wd.RestartBackoff(free_restarts=1, base=120)
        b.record_restart(0)
        assert b.observe(30, unresponsive=False, connected=False) == 'ok'
        assert b.observe(60, unresponsive=True, connected=False) == 'skip'
        assert b.streak == 1

    def test_quiet_app_without_a_connection_counts_as_down(self, wd):
        # the app gave up its attempts and logs nothing, the radio is still gone
        b = wd.RestartBackoff(free_restarts=1, base=120, quiet_down=300)
        b.record_restart(0)
        assert b.observe(200, unresponsive=False, connected=False) == 'ok'
        assert b.observe(300, unresponsive=False, connected=False) == 'restart'

    def test_connection_then_quiet_period_ends_the_streak(self, wd):
        b = wd.RestartBackoff(free_restarts=1, base=120, recovery=300)
        b.record_restart(0)
        assert b.observe(30, unresponsive=False, connected=True) == 'ok'
        assert b.observe(320, unresponsive=False, connected=False) == 'ok'
        assert b.observe(330, unresponsive=False, connected=False) == 'recovered'
        assert b.streak == 0
        assert b.observe(360, unresponsive=True, connected=False) == 'restart'

    def test_failure_after_a_connection_keeps_the_streak(self, wd):
        b = wd.RestartBackoff(free_restarts=1, base=120, recovery=300)
        b.record_restart(0)
        b.observe(30, unresponsive=False, connected=True)
        assert b.observe(60, unresponsive=True, connected=False) == 'skip'
        assert b.streak == 1


# ================================================================
# Replays through check_network_device
# ================================================================

class TestReplay:
    def test_75_minute_outage_restarts_a_handful_of_times(self, wd, monkeypatch):
        # radio gone from t=0 for 75 minutes, checks every 30 s
        app = FakeApp(radio_down=lambda t: t < 75 * 60)
        drive(wd, monkeypatch, app, start=30, end=75 * 60)
        assert app.restarts, 'the watchdog should still try'
        assert len(app.restarts) <= 12  # 71 before the backoff
        gaps = [b - a for a, b in zip(app.restarts, app.restarts[1:])]
        assert max(gaps) <= 900 + 60  # never waits much past the cap

    def test_skipped_restarts_are_logged_with_the_next_attempt(self, wd, monkeypatch, tmp_path):
        app = FakeApp(radio_down=lambda t: True)
        drive(wd, monkeypatch, app, start=30, end=20 * 60)
        text = (tmp_path / 'watchdog.log').read_text()
        assert 'skipping restart (backoff), next attempt at' in text

    def test_device_back_ends_the_streak_and_restarts_stop(self, wd, monkeypatch):
        app = FakeApp(radio_down=lambda t: t < 30 * 60)
        backoff = drive(wd, monkeypatch, app, start=30, end=90 * 60)
        restarts_during_outage = len(app.restarts)
        assert restarts_during_outage >= 1
        assert all(t < 45 * 60 for t in app.restarts), 'no restarts once the radio answers'
        assert backoff.streak == 0

    @pytest.mark.parametrize('step', [29, 30, 31, 37])
    def test_connected_app_is_never_restarted_whatever_the_check_phase(self, wd, monkeypatch, step):
        # The failed attempt and the connection after it sit seconds apart in
        # the log window; whenever the checks land, a connected app stays up.
        for back_at in range(4 * 60, 20 * 60, 23):
            app = FakeApp(radio_down=lambda t, b=back_at: t < b)
            backoff = drive(wd, monkeypatch, app, start=30, end=40 * 60, step=step)
            first_connect = next(t for t, text in app.lines if text == CONNECTED)
            assert all(r < first_connect for r in app.restarts), (back_at, app.restarts)
            assert backoff.streak == 0, back_at

    def test_app_left_quiet_by_the_outage_is_still_restarted(self, wd, monkeypatch):
        # The app gives up after ten attempts and stops logging. With the radio
        # back but nobody reconnecting, the watchdog must still restart it.
        app = FakeApp(radio_down=lambda t: t < 40 * 60)
        backoff = drive(wd, monkeypatch, app, start=30, end=120 * 60)
        assert app.connected
        assert backoff.streak == 0


# ================================================================
# Serial radios: unchanged
# ================================================================

class TestSerialUnchanged:
    def test_serial_bypasses_the_backoff(self, wd, monkeypatch):
        calls = []
        monkeypatch.setattr(wd, 'is_tcp_connection', lambda: False)
        monkeypatch.setattr(wd, 'is_ble_connection', lambda: False)
        monkeypatch.setattr(wd, 'get_container_status', lambda name: dict(STATUS))
        monkeypatch.setattr(wd, 'check_device_unresponsive', lambda name: True)
        monkeypatch.setattr(wd, 'check_network_device',
                            lambda *a, **k: pytest.fail('serial must not use the backoff'))
        monkeypatch.setattr(wd, 'handle_unresponsive_device',
                            lambda name, status, backoff=None: calls.append(backoff))
        for _ in range(6):
            wd.check_containers()
        assert calls == [None] * 6

    def test_tcp_goes_through_the_backoff(self, wd, monkeypatch):
        calls = []
        monkeypatch.setattr(wd, 'is_tcp_connection', lambda: True)
        monkeypatch.setattr(wd, 'get_container_status', lambda name: dict(STATUS))
        monkeypatch.setattr(wd, 'check_network_device', lambda name, status: calls.append(name))
        wd.check_containers()
        assert calls == ['mc-webui']


def test_patterns_match_what_the_app_logs(wd):
    assert wd.logs_show_unresponsive(SELF_INFO_EMPTY)
    assert wd.logs_show_unresponsive(GAVE_UP)
    assert not wd.logs_show_unresponsive(CONNECTED)
    assert wd.logs_show_connected(CONNECTED)
    assert wd.logs_show_unresponsive("x Failed to get battery: \n" * 5)
    assert not wd.logs_show_unresponsive("x Failed to get battery: \n" * 4)
