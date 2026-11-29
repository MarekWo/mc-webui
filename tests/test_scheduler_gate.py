"""MC_ARCHIVE_ENABLED=false keeps switching off every schedule (as in 2.x).

Message retention is on by default (90 days): starting it on an install
that ran with the flag off would delete its history.
"""
from types import SimpleNamespace

import pytest

from app.archiver import manager


@pytest.mark.parametrize('enabled', [True, False])
def test_the_flag_gates_the_whole_scheduler(monkeypatch, enabled):
    pytest.importorskip('apscheduler')
    started = []
    monkeypatch.setattr(manager, '_scheduler', None)
    monkeypatch.setattr(manager, 'config', SimpleNamespace(MC_ARCHIVE_ENABLED=enabled))
    monkeypatch.setattr('apscheduler.schedulers.background.BackgroundScheduler.start',
                        lambda self, *a, **k: started.append(1))
    monkeypatch.setattr(manager, 'init_cleanup_schedule', lambda: None)
    monkeypatch.setattr(manager, 'init_backup_schedule', lambda: None)
    manager.start_scheduler()
    assert bool(started) is enabled
    if not enabled:
        assert manager._scheduler is None
        assert manager.schedule_retention(enabled=True, hour=3) is False
