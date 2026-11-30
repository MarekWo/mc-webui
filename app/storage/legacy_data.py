"""Refuse to start on a data directory 3.0 can no longer import (R19).

3.0 dropped the v1 ``.msgs`` import and the one-time v2.0 JSON imports
(``.webui_settings.json``, ``.read_status.json``); the 2.x releases keep
them. Starting 3.0 on such a directory would come up empty and quietly
leave that data behind, so create_app() stops first, before anything in
the directory is created, renamed or migrated.

Legacy means any of:

- a ``*.msgs`` file in the data directory while no database there holds a
  channel message or a DM (v1 data never imported);
- ``.read_status.json`` still in place (2.x renames it to ``.json.bak``
  once imported);
- ``.webui_settings.json`` still in place and no database there holds
  settings. With settings in the database it is only logged: 2.x skips the
  file for good then (and never renames it), so a healthy 2.x install may
  carry it and running 2.x again would not help (Marek, 2026-11-30).

No Flask and no meshcore here: the check runs before either is set up.
"""

import logging
import sqlite3
from pathlib import Path
from typing import Iterable, List, Optional

logger = logging.getLogger(__name__)

# The 2.x release to install first. Every 2.x release since the v2 move
# (2026-03) imports these files; the latest one is the safe advice.
UPGRADE_VIA = 'the latest 2.x release (2.19 or later)'

SETTINGS_FILE = '.webui_settings.json'
READ_STATUS_FILE = '.read_status.json'
# The app_settings key 2.x looks at: present = the settings file is skipped
SETTINGS_MARKER = 'manual_add_contacts'


class LegacyDataDirError(RuntimeError):
    """The data directory holds pre-3.0 data that only 2.x can import."""


def _has_messages(db_file: Path) -> Optional[bool]:
    """True/False whether the file holds a message; None if it cannot be read.

    Opened read-only: a refusal must leave the directory as it was.
    """
    try:
        conn = sqlite3.connect(f'file:{db_file.as_posix()}?mode=ro', uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        for table in ('channel_messages', 'direct_messages'):
            if table in tables and conn.execute(
                    f'SELECT 1 FROM {table} LIMIT 1').fetchone():
                return True
        return False
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _has_settings(db_file: Path) -> Optional[bool]:
    """True/False whether the file holds imported settings; None if unreadable."""
    try:
        conn = sqlite3.connect(f'file:{db_file.as_posix()}?mode=ro', uri=True, timeout=5)
    except sqlite3.Error:
        return None
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' "
                            "AND name = 'app_settings'").fetchone():
            return False
        return conn.execute('SELECT 1 FROM app_settings WHERE key = ?',
                            (SETTINGS_MARKER,)).fetchone() is not None
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _databases(data_dir: Path, db_files: Iterable) -> set:
    found = {p for p in data_dir.glob('*.db') if p.is_file()}
    found.update(Path(p) for p in db_files if Path(p).is_file())
    return found


def find_legacy_data(data_dir, db_files: Iterable = ()) -> List[str]:
    """Reasons (one line each) why ``data_dir`` needs 2.x first; [] if none.

    ``db_files``: extra database files to consult besides the ``*.db`` files
    of ``data_dir`` (an explicit MC_DB_PATH elsewhere).
    """
    data_dir = Path(data_dir)
    if not data_dir.is_dir():
        return []
    reasons = []

    msgs = sorted(p.name for p in data_dir.glob('*.msgs') if p.is_file())
    if msgs:
        candidates = _databases(data_dir, db_files)
        # An unreadable file counts as holding messages: the database layer
        # reports that problem itself, this check only guards v1 data.
        if not any(_has_messages(p) is not False for p in candidates):
            reasons.append(f"v1 message file(s) {', '.join(msgs)} and no messages in the "
                           f"database (the v1 history was never imported)")

    if (data_dir / SETTINGS_FILE).is_file():
        if any(_has_settings(p) is not False for p in _databases(data_dir, db_files)):
            logger.warning("%s in %s is ignored: the database already has settings. "
                           "Move the file away or rename it to .json.bak to silence this.",
                           SETTINGS_FILE, data_dir)
        else:
            reasons.append(f"{SETTINGS_FILE} (v2.0 settings, never imported)")
    if (data_dir / READ_STATUS_FILE).is_file():
        reasons.append(f"{READ_STATUS_FILE} (v2.0 read state, never imported)")
    return reasons


def legacy_data_message(data_dir, reasons: List[str]) -> str:
    lines = [f"Refusing to start: the data directory {data_dir} holds data that "
             f"mc-webui 3.0 no longer imports:"]
    lines += [f"  - {r}" for r in reasons]
    lines += [
        f"Install {UPGRADE_VIA} first and start it once with the radio connected: it moves "
        f"this data into the database (v1 messages only after the radio has connected, within "
        f"about a minute; the JSON files are renamed to .json.bak). Check that the history is "
        f"there, then upgrade to 3.0 again.",
        "Already ran 2.19 or later on this directory, or do not need that data? Move the "
        "listed file(s) out of the data directory (or rename a JSON file to .json.bak) "
        "and start again.",
    ]
    return '\n'.join(lines)


def check_data_dir(data_dir, db_files: Iterable = ()) -> None:
    """Raise LegacyDataDirError with the full message if the directory is legacy."""
    reasons = find_legacy_data(data_dir, db_files)
    if reasons:
        raise LegacyDataDirError(legacy_data_message(data_dir, reasons))
