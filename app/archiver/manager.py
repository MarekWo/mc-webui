"""
Background scheduler: contact cleanup, message retention, database backup.

The package keeps its 2.x name (app/archiver); the .msgs archiving it was
named for is gone (R19).
"""

import os
import logging
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from apscheduler.schedulers.background import BackgroundScheduler

from app.config import config

logger = logging.getLogger(__name__)

# Global scheduler instance
_scheduler: Optional['BackgroundScheduler'] = None

# Job IDs
CLEANUP_JOB_ID = 'daily_cleanup'
RETENTION_JOB_ID = 'daily_retention'
BACKUP_JOB_ID = 'daily_backup'

# Module-level references (set by set_flask_app / init_retention_schedule)
_db = None
_app = None


def _cron_trigger(**fields):
    # apscheduler is imported where a job is scheduled, not at module import:
    # routes.api imports this module, and importing the routes must not need
    # the scheduler package.
    from apscheduler.triggers.cron import CronTrigger
    return CronTrigger(**fields)


def set_flask_app(app):
    """Store Flask app so scheduled jobs can push app_context.

    Without this, _cleanup_job/_retention_job hit `current_app.db` from
    api.get_*_settings() and raise "Working outside of application context".
    """
    global _app
    _app = app


def _with_app_context(fn):
    """Decorator: push Flask app_context around scheduled jobs.

    APScheduler runs job functions in worker threads with no Flask context.
    Anything that reaches current_app (e.g. api.get_cleanup_settings -> _get_db)
    needs the context to be active.
    """
    @wraps(fn)
    def wrapper(*args, **kwargs):
        if _app is not None:
            with _app.app_context():
                return fn(*args, **kwargs)
        logger.warning(f"{fn.__name__}: no Flask app registered, running without context")
        return fn(*args, **kwargs)
    return wrapper


def get_local_timezone_name() -> str:
    """
    Get the local timezone name for display purposes.
    Uses TZ environment variable if set, otherwise detects from system.

    Returns:
        Timezone name (e.g., 'Europe/Warsaw', 'UTC', 'CET')
    """
    import os
    from datetime import datetime

    # First check TZ environment variable
    tz_env = os.environ.get('TZ')
    if tz_env:
        return tz_env

    # Fall back to system timezone detection
    try:
        # Try to get timezone name from datetime
        local_tz = datetime.now().astimezone().tzinfo
        if local_tz:
            tz_name = str(local_tz)
            # Clean up timezone name if needed
            if tz_name and tz_name != 'None':
                return tz_name
    except Exception:
        pass

    return 'local'


@_with_app_context
def _cleanup_job():
    """
    Background job that runs daily to clean up contacts.
    Uses saved cleanup settings to filter and delete contacts.
    """
    logger.info("Running daily cleanup job...")

    try:
        # Import here to avoid circular imports
        from app.routes.api import (
            get_cleanup_settings,
            _filter_contacts_by_criteria
        )
        from flask import current_app
        dm = current_app.device_manager

        # Get cleanup settings
        settings = get_cleanup_settings()

        if not settings.get('enabled'):
            logger.info("Auto-cleanup is disabled, skipping")
            return

        # Get contacts using the same method as preview-cleanup
        logger.info("Fetching contacts from device...")
        try:
            success, contacts_detailed, error = True, dm.contacts.device_contacts(), ""
        except Exception as e:
            success, contacts_detailed, error = False, {}, str(e)
        logger.info(f"get_contacts_with_last_seen returned: success={success}, contacts_count={len(contacts_detailed)}, error={error}")

        if not success:
            logger.error(f"Failed to get contacts: {error}")
            return

        # Convert to list format (same as preview-cleanup endpoint)
        type_labels = {1: 'COM', 2: 'REP', 3: 'ROOM', 4: 'SENS'}
        contacts = []
        for public_key, details in contacts_detailed.items():
            contacts.append({
                'public_key': public_key,
                'name': details.get('adv_name', ''),
                'type': details.get('type'),
                'type_label': type_labels.get(details.get('type'), 'UNKNOWN'),
                'last_advert': details.get('last_advert'),
                'lastmod': details.get('lastmod'),
                'out_path_len': details.get('out_path_len', -1),
                'out_path': details.get('out_path', ''),
                'adv_lat': details.get('adv_lat'),
                'adv_lon': details.get('adv_lon')
            })

        logger.info(f"Converted {len(contacts)} contacts to list format")

        if not contacts:
            logger.info("No contacts found, nothing to clean up")
            return

        # Filter contacts using saved criteria
        criteria = {
            'types': settings.get('types', [1, 2, 3, 4]),
            'date_field': settings.get('date_field', 'last_advert'),
            'days': settings.get('days', 30),
            'name_filter': settings.get('name_filter', '')
        }
        logger.info(f"Filter criteria: types={criteria['types']}, date_field={criteria['date_field']}, days={criteria['days']}, name_filter='{criteria['name_filter']}'")

        # Filter contacts (this function internally excludes protected contacts)
        matching_contacts = _filter_contacts_by_criteria(contacts, criteria)

        if not matching_contacts:
            logger.info("No contacts match cleanup criteria")
            return

        logger.info(f"Found {len(matching_contacts)} contacts to clean up")

        # Delete matching contacts one by one (ContactsService.delete_by_selector)
        # Add delay between deletions to avoid overwhelming the bridge on slower hardware
        import time
        DELETE_DELAY = 0.5  # seconds between deletions
        MAX_RETRIES = 2     # retry failed deletions

        deleted_count = 0
        failed_contacts = []

        for i, contact in enumerate(matching_contacts):
            # Prefer public_key for deletion (more reliable than name)
            selector = contact.get('public_key') or contact.get('name', '')
            if not selector:
                continue

            contact_name = contact.get('name', selector)

            # Try deletion with retries
            for attempt in range(MAX_RETRIES + 1):
                try:
                    result = dm.contacts.delete_by_selector(selector)
                    success, message = result['success'], result.get('message', result.get('error', ''))
                    if success:
                        deleted_count += 1
                        logger.debug(f"Deleted contact: {contact_name}")
                        break
                    else:
                        if attempt < MAX_RETRIES:
                            logger.debug(f"Retry {attempt + 1} for {contact_name}: {message}")
                            time.sleep(DELETE_DELAY * 2)  # longer delay before retry
                        else:
                            logger.warning(f"Failed to delete contact {contact_name}: {message}")
                            failed_contacts.append(contact_name)
                except Exception as e:
                    if attempt < MAX_RETRIES and "Broken pipe" in str(e):
                        logger.debug(f"Retry {attempt + 1} for {contact_name} after Broken pipe")
                        time.sleep(DELETE_DELAY * 2)  # longer delay before retry
                    else:
                        logger.warning(f"Error deleting contact {contact_name}: {e}")
                        failed_contacts.append(contact_name)
                        break

            # Delay between deletions (skip after last one)
            if i < len(matching_contacts) - 1:
                time.sleep(DELETE_DELAY)

        if failed_contacts:
            logger.info(f"Cleanup job completed: deleted {deleted_count}/{len(matching_contacts)} contacts, {len(failed_contacts)} failed")
        else:
            logger.info(f"Cleanup job completed: deleted {deleted_count}/{len(matching_contacts)} contacts")

    except Exception as e:
        logger.error(f"Cleanup job failed: {e}", exc_info=True)


def schedule_cleanup(enabled: bool, hour: int = 1) -> bool:
    """
    Add or remove the cleanup job from the scheduler.

    Args:
        enabled: True to enable cleanup job, False to disable
        hour: Hour (0-23, local time) at which to run cleanup job

    Returns:
        True if successful, False otherwise
    """
    global _scheduler

    if _scheduler is None:
        logger.warning("Scheduler not initialized, cannot schedule cleanup")
        return False

    try:
        if enabled:
            # Validate hour
            if not isinstance(hour, int) or hour < 0 or hour > 23:
                hour = 1

            # Add cleanup job at specified hour (local time)
            trigger = _cron_trigger(hour=hour, minute=0)

            _scheduler.add_job(
                func=_cleanup_job,
                trigger=trigger,
                id=CLEANUP_JOB_ID,
                name='Daily Contact Cleanup',
                replace_existing=True
            )

            tz_name = get_local_timezone_name()
            logger.info(f"Cleanup job scheduled - will run daily at {hour:02d}:00 ({tz_name})")
        else:
            # Remove cleanup job if it exists
            try:
                _scheduler.remove_job(CLEANUP_JOB_ID)
                logger.info("Cleanup job removed from scheduler")
            except Exception:
                # Job might not exist, that's OK
                pass

        return True

    except Exception as e:
        logger.error(f"Error scheduling cleanup: {e}", exc_info=True)
        return False


def init_cleanup_schedule():
    """
    Initialize cleanup schedule from saved settings.
    Called at startup after scheduler is started.
    """
    try:
        # Import here to avoid circular imports
        from app.routes.api import get_cleanup_settings

        settings = get_cleanup_settings()

        if settings.get('enabled'):
            hour = settings.get('hour', 1)
            schedule_cleanup(enabled=True, hour=hour)
            tz_name = get_local_timezone_name()
            logger.info(f"Auto-cleanup enabled from saved settings (hour={hour:02d}:00 {tz_name})")
        else:
            logger.info("Auto-cleanup is disabled in saved settings")

    except Exception as e:
        logger.error(f"Error initializing cleanup schedule: {e}", exc_info=True)


@_with_app_context
def _retention_job():
    """Background job that runs daily to delete old messages from DB."""
    logger.info("Running daily retention job...")

    try:
        from app.routes.api import get_retention_settings

        settings = get_retention_settings()

        if not settings.get('enabled'):
            logger.info("Message retention is disabled, skipping")
            return

        if _db is None:
            logger.error("Database not available for retention job")
            return

        result = _db.cleanup_old_messages(
            days=settings.get('days', 90),
            include_dms=settings.get('include_dms', True),
            include_adverts=settings.get('include_adverts', True),
            days_dms=settings.get('days_dms'),
            days_adverts=settings.get('days_adverts'),
            include_diagnostics=settings.get('include_diagnostics', True),
            days_diagnostics=settings.get('days_diagnostics'),
            # event log window (R12); not in the Settings UI yet, default 30 days
            days_events=settings.get('days_events'),
        )

        total = sum(result.values())
        logger.info(f"Retention job completed: {total} rows deleted ({result})")

        # Reclaim free pages so the DB file actually shrinks. SQLite DELETE
        # only marks pages free; without VACUUM the file size never drops.
        # Threshold avoids a multi-second VACUUM on quiet days when nothing
        # meaningful was deleted.
        VACUUM_THRESHOLD = 1000
        if total >= VACUUM_THRESHOLD:
            try:
                stats = _db.vacuum()
                logger.info(
                    f"Post-retention VACUUM: {stats['size_before']:,} → "
                    f"{stats['size_after']:,} bytes (freed {stats['freed']:,} "
                    f"in {stats['elapsed_seconds']}s)"
                )
            except Exception as e:
                logger.warning(f"Post-retention VACUUM failed: {e}", exc_info=True)

    except Exception as e:
        logger.error(f"Retention job failed: {e}", exc_info=True)


def schedule_retention(enabled: bool, hour: int = 2) -> bool:
    """Add or remove the retention job from the scheduler."""
    global _scheduler

    if _scheduler is None:
        logger.warning("Scheduler not initialized, cannot schedule retention")
        return False

    try:
        if enabled:
            if not isinstance(hour, int) or hour < 0 or hour > 23:
                hour = 2

            trigger = _cron_trigger(hour=hour, minute=30)

            _scheduler.add_job(
                func=_retention_job,
                trigger=trigger,
                id=RETENTION_JOB_ID,
                name='Daily Message Retention',
                replace_existing=True
            )

            tz_name = get_local_timezone_name()
            logger.info(f"Retention job scheduled - will run daily at {hour:02d}:30 ({tz_name})")
        else:
            try:
                _scheduler.remove_job(RETENTION_JOB_ID)
                logger.info("Retention job removed from scheduler")
            except Exception:
                pass

        return True

    except Exception as e:
        logger.error(f"Error scheduling retention: {e}", exc_info=True)
        return False


def init_retention_schedule(db=None):
    """Initialize retention schedule from saved settings. Call at startup."""
    global _db

    if db is not None:
        _db = db

    try:
        from app.routes.api import get_retention_settings

        settings = get_retention_settings()

        if settings.get('enabled'):
            hour = settings.get('hour', 2)
            schedule_retention(enabled=True, hour=hour)
            tz_name = get_local_timezone_name()
            logger.info(f"Message retention enabled from saved settings (hour={hour:02d}:30 {tz_name})")
        else:
            logger.info("Message retention is disabled in saved settings")

    except Exception as e:
        logger.error(f"Error initializing retention schedule: {e}", exc_info=True)


def start_scheduler():
    """
    Create and start the background scheduler, then add the contact cleanup
    and database backup jobs (message retention is added by
    init_retention_schedule). The v1 nightly .msgs archive job is gone (R19):
    it copied a file nothing has written since v2.
    """
    global _scheduler

    # Kept after R19 although the archive job is gone: with this off, 2.x ran
    # no schedule at all. Dropping the gate would start message retention
    # (on by default, 90 days) on such an install and delete its history.
    if not config.MC_ARCHIVE_ENABLED:
        logger.info("MC_ARCHIVE_ENABLED=false: no cleanup, retention or backup schedules")
        return

    if _scheduler is not None:
        logger.warning("Scheduler already initialized")
        return

    try:
        from apscheduler.schedulers.background import BackgroundScheduler
        _scheduler = BackgroundScheduler(
            daemon=True
            # No timezone specified = uses system local timezone
        )
        _scheduler.start()
        logger.info(f"Scheduler started ({get_local_timezone_name()})")

        # Initialize cleanup schedule from saved settings
        init_cleanup_schedule()

        # Initialize backup schedule
        init_backup_schedule()

    except Exception as e:
        logger.error(f"Failed to start scheduler: {e}", exc_info=True)


def init_backup_schedule():
    """Initialize daily backup job from config."""
    global _scheduler

    if _scheduler is None:
        return

    if not config.MC_BACKUP_ENABLED:
        logger.info("Backup is disabled in configuration")
        return

    try:
        backup_hour = config.MC_BACKUP_HOUR
        trigger = _cron_trigger(hour=backup_hour, minute=0)
        backup_dir = Path(config.MC_CONFIG_DIR) / 'backups'

        _scheduler.add_job(
            func=_backup_job,
            trigger=trigger,
            id=BACKUP_JOB_ID,
            name='Daily Database Backup',
            replace_existing=True,
            args=[backup_dir]
        )
        logger.info(f"Backup schedule initialized: daily at {backup_hour:02d}:00")
    except Exception as e:
        logger.error(f"Error scheduling backup: {e}", exc_info=True)


@_with_app_context
def _backup_job(backup_dir):
    """Execute daily backup and cleanup old backups."""
    global _db
    if _db is None:
        logger.warning("No database reference for backup")
        return

    try:
        backup_path = _db.create_backup(backup_dir)
        logger.info(f"Daily backup completed: {backup_path}")

        removed = _db.cleanup_old_backups(backup_dir, config.MC_BACKUP_RETENTION_DAYS)
        if removed > 0:
            logger.info(f"Cleaned up {removed} old backup(s)")
    except Exception as e:
        logger.error(f"Backup job failed: {e}", exc_info=True)


def stop_scheduler():
    """
    Stop the background scheduler.
    Called during application shutdown.
    """
    global _scheduler

    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
            logger.info("Scheduler stopped")
        except Exception as e:
            logger.error(f"Error stopping scheduler: {e}")
        finally:
            _scheduler = None
