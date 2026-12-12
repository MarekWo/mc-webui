"""Packet analyzer links (Settings > Analyzer): validation and writes.

Shared by the web routes (app/routes/api.py, /api/analyzers) and /api/v1
(revision 10), so both check and store the same way. No Flask here: failures
are exceptions (AnalyzerNotFound a LookupError, AnalyzerExists and bad input
ValueErrors); each API turns them into its own answer.
"""
import sqlite3
from typing import Dict, Optional

from app.services.invalid import InvalidField

PLACEHOLDER = '{packetHash}'


class AnalyzerNotFound(LookupError):
    pass


class AnalyzerExists(ValueError):
    field, reason = 'name', 'taken'


def _check_url(url_template: str) -> str:
    """The trimmed template (InvalidField). The frontend substitutes PLACEHOLDER."""
    url_template = url_template.strip()
    if not url_template:
        raise InvalidField('url_template', 'required', 'URL is required')
    if not (url_template.startswith('http://') or url_template.startswith('https://')):
        raise InvalidField('url_template', 'invalid_scheme',
                           'URL must start with http:// or https://')
    if PLACEHOLDER not in url_template:
        raise InvalidField('url_template', 'missing_placeholder',
                           f'URL must contain the {PLACEHOLDER} placeholder')
    return url_template


def get(db, analyzer_id: int) -> Dict:
    row = db.get_analyzer(analyzer_id)
    if row is None:
        raise AnalyzerNotFound('Analyzer not found')
    return row


def create(db, name: str, url_template: str) -> Dict:
    name = name.strip()
    if not name:
        raise InvalidField('name', 'required', 'Name is required')
    url_template = _check_url(url_template)
    try:
        aid = db.create_analyzer(name, url_template)
    except sqlite3.IntegrityError:
        raise AnalyzerExists(f'Analyzer "{name}" already exists') from None
    return db.get_analyzer(aid)


def update(db, analyzer_id: int, name: Optional[str] = None,
           url_template: Optional[str] = None, is_disabled: Optional[bool] = None) -> Dict:
    """None leaves a field unchanged."""
    get(db, analyzer_id)
    if name is not None:
        name = name.strip()
        if not name:
            raise InvalidField('name', 'required', 'Name cannot be empty')
    if url_template is not None:
        url_template = _check_url(url_template)
    try:
        db.update_analyzer(analyzer_id, name=name, url_template=url_template,
                           is_disabled=is_disabled)
    except sqlite3.IntegrityError:
        raise AnalyzerExists(f'Analyzer "{name}" already exists') from None
    return db.get_analyzer(analyzer_id)


def delete(db, analyzer_id: int) -> None:
    get(db, analyzer_id)
    db.delete_analyzer(analyzer_id)


def set_default(db, analyzer_id: Optional[int]) -> Optional[Dict]:
    """Mark one analyzer as the default (None clears the flag)."""
    if analyzer_id is not None:
        get(db, analyzer_id)
    db.set_default_analyzer(analyzer_id)
    return None if analyzer_id is None else db.get_analyzer(analyzer_id)
