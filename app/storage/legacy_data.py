"""Refuse to start on a data directory 3.0 can no longer import (R19).

3.0 dropped the v1 ``.msgs`` import and the one-time v2.0 JSON imports
(``.webui_settings.json``, ``.read_status.json``); the 2.x releases keep
them. Starting 3.0 on such a directory would come up empty and quietly
leave that data behind, so create_app() stops first, before anything in
the directory is created, renamed or migrated.

Legacy means any of:

- a ``*.msgs`` file in the data directory while no database there holds a
  channel message or a DM (v1 data never imported);
- ``.webui_settings.json`` or ``.read_status.json`` still in place (2.x
  renames each to ``.json.bak`` once imported).

No Flask and no meshcore here: the check runs before either is set up.
"""

import sqlite3
from pathlib import Path
from typing import Iterable, List, Optional

# The 2.x release to install first. Every 2.x release since the v2 move
# (2026-03) imports these files; the latest one is the safe advice.
UPGRADE_VIA = 'the latest 2.x release (2.19 or later)'

LEGACY_JSON_FILES = ('.webui_settings.json', '.read_status.json')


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
        candidates = {p for p in data_dir.glob('*.db') if p.is_file()}
        candidates.update(Path(p) for p in db_files if Path(p).is_file())
        # An unreadable file counts as holding messages: the database layer
        # reports that problem itself, this check only guards v1 data.
        if not any(_has_messages(p) is not False for p in candidates):
            reasons.append(f"v1 message file(s) {', '.join(msgs)} and no messages in the "
                           f"database (the v1 history was never imported)")

    for name in LEGACY_JSON_FILES:
        if (data_dir / name).is_file():
            reasons.append(f"{name} (v2.0 settings/read state, never imported)")
    return reasons


def legacy_data_message(data_dir, reasons: List[str]) -> str:
    lines = [f"Refusing to start: the data directory {data_dir} holds data that "
             f"mc-webui 3.0 no longer imports:"]
    lines += [f"  - {r}" for r in reasons]
    lines += [
        f"Install {UPGRADE_VIA} first and start it once: it moves this data into the "
        f"database (and renames the JSON files to .json.bak). Then upgrade to 3.0 again.",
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
