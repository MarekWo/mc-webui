"""
Background scheduler (contact cleanup, message retention, database backup)
"""

from app.archiver.manager import (
    start_scheduler,
    schedule_retention,
    init_retention_schedule
)

__all__ = [
    'start_scheduler',
    'schedule_retention',
    'init_retention_schedule'
]
