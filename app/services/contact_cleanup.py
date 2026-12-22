"""Contact cleanup (T30): preview, delete by key, the settings of the nightly job.

The rules are in app/domain/contact_cleanup.py; here is what they need (the
contacts, which of them are on the radio, the own position) and the delete.
The delete takes keys, never filters: what the preview showed is what goes.
It looks at the exclusions again, for each contact right before it.

Contacts known only here are forgotten in batches, one transaction each, so
the single database writer stays free for messages in between, and without a
question to the radio per contact: its list is read once. Contacts on the
radio go one by one through ContactAdmin, with a pause that leaves the radio
to others.
"""
import logging
import math
import time
from typing import Callable, Dict, List, Optional

from app.domain.contact_cleanup import (ALL_TYPES, FILTERS, SCOPES, Facts, Filters, Selection,
                                        default_settings, holds, migrate_settings, select)
from app.geo import advert_position
from app.radio.commands import NotConnected, RadioError, RadioRejected, RadioTimeout
from app.services.contact_admin import MAX_NAME, check_key
from app.services.invalid import InvalidField
from app.services.sends import (DatabaseSwapped, Expected, RadioChanged, db_path, in_database,
                                live_radio)

logger = logging.getLogger(__name__)

SETTINGS = 'contact_cleanup'
OLD_SETTINGS = 'cleanup_settings'       # 2.x
MAX_KEYS = 10000
MAX_DAYS = 36500
MAX_KM = 20040                          # half way around the earth
BATCH = 100
BATCH_PAUSE = 0.2                       # seconds; a WebSocket client holds 1000 frames
RADIO_PAUSE = 0.2
MAX_TIMEOUTS = 5                        # in a row: the radio is not answering
MAX_FAILURES = 200                      # listed in the result (it is kept up to 64 kB)
STOPS = ('not_connected', 'radio_changed')


class OwnPositionUnknown(Exception):
    """A distance filter, and the radio has no position."""


# -- what a client sends -------------------------------------------------------------

def check_scope(value) -> str:
    if not isinstance(value, str) or value not in SCOPES:
        raise InvalidField('scope', 'invalid', f"scope must be one of {', '.join(SCOPES)}")
    return value


def check_filters(value) -> Filters:
    """Filters from a request; null, false and '' are off. InvalidField."""
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise InvalidField('filters', 'invalid', 'filters must be an object')
    out = {}
    for name, given in value.items():
        if name not in FILTERS:
            raise InvalidField(f'filters.{str(name)[:80]}', 'unknown',
                               f"no filter {str(name)[:80]!r} ({', '.join(FILTERS)})")
        if given is not None and given is not False and given != '':
            out[name] = _CHECKS[name](name, given)
    filters = Filters(**out)
    if not filters.selects():
        raise InvalidField('filters', 'no_filter', 'choose at least one filter')
    if filters.no_position and filters.farther_than_km:
        raise InvalidField('filters.no_position', 'exclusive',
                           'a contact without a position is at no distance')
    return filters


def _bad(name: str, message: str):
    raise InvalidField(f'filters.{name}', 'invalid', f'{name} must be {message}')


def _text(name, value) -> str:
    text = value.strip() if isinstance(value, str) else ''
    if not text or len(text) > MAX_NAME:
        _bad(name, f'1 to {MAX_NAME} characters')
    return text


def _types(name, value) -> tuple:
    if not isinstance(value, list) or not value or any(
            isinstance(t, bool) or t not in ALL_TYPES for t in value):
        _bad(name, 'a list of the types 1 to 4')
    return tuple(sorted(set(value)))


def _days(name, value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_DAYS:
        _bad(name, f'an integer from 1 to {MAX_DAYS}')
    return value


def _km(name, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) \
            or not math.isfinite(value) or not 0 < value <= MAX_KM:
        _bad(name, f'a number above 0, at most {MAX_KM}')
    return value


def _yes(name, value) -> bool:
    if value is not True:
        _bad(name, 'true or false')
    return True


_CHECKS = {'name_contains': _text, 'name_excludes': _text, 'types': _types,
           'not_heard_days': _days, 'farther_than_km': _km, 'no_position': _yes,
           'heard_one_day': _yes, 'same_name': _yes}


def check_delete(params: dict) -> dict:
    keys = params.get('public_keys')
    if not isinstance(keys, list) or not 1 <= len(keys) <= MAX_KEYS:
        raise ValueError(f'public_keys must be a list of 1 to {MAX_KEYS} public keys')
    return {'scope': check_scope(params.get('scope')),
            'public_keys': list(dict.fromkeys(check_key(k) for k in keys))}


class ContactCleanup:
    """``radio`` is the DeviceManager facade."""

    def __init__(self, radio, db):
        self._radio = radio
        self._db = db   # callable -> Database

    @property
    def _admin(self):
        return self._radio.contact_admin

    def _facts(self, keys: Optional[List[str]] = None) -> Facts:
        """With where each contact is now, as the contact list shows it."""
        facts = self._db().cleanup_facts(keys)
        live, pending = self._admin.live_keys(), self._admin.pending_keys()
        for n in facts.nodes:
            n.on_device = self._admin.is_on_device(
                {'public_key': n.public_key, 'source': 'device' if n.on_device else None},
                live, pending)
        return facts

    # -- preview -----------------------------------------------------------------

    def own_position(self):
        """(lat, lon) of the radio as last told, None without one."""
        import json
        row = self._db().get_device_info() or {}
        try:
            info = json.loads(row.get('self_info') or '{}')
        except (TypeError, ValueError):
            info = {}
        if not isinstance(info, dict):
            info = {}
        position = advert_position(info.get('adv_lat'), info.get('adv_lon'))
        return None if position[0] is None else position

    def preview(self, scope: str, filters: Filters) -> Dict:
        """What would go: {'selection': Selection, 'ignored': keys}. The radio
        is not asked."""
        own = self.own_position()
        if filters.farther_than_km and own is None:
            raise OwnPositionUnknown('the radio has no position, so no distance is known')
        facts = self._facts()
        return {'selection': select(facts, scope, filters, facts.now, own),
                'ignored': facts.ignored}

    # -- delete ------------------------------------------------------------------

    def check(self, scope: str) -> None:
        if scope != 'cache' and not getattr(self._radio, 'is_connected', False):
            raise NotConnected('the radio is not connected')

    def delete(self, scope: str, keys: List[str], op=None) -> Dict:
        """Delete these contacts, a database backup first. One that cannot be
        deleted is counted, never raised."""
        expect = getattr(op, 'expect', None) or Expected(
            radio=live_radio(self._radio), db_path=db_path(self._db()))
        self.check(scope)
        self._read_radio_list()
        run = _Run(keys, op, self._radio.operations)
        facts = self._facts()
        nodes = {n.public_key: n for n in facts.nodes}
        cached, on_radio = [], []
        for key in keys:
            node = nodes.get(key)
            why = ['not_found'] if node is None else holds(node, facts)
            if why:
                run.add(key, why[0], node)
            elif scope == 'cache' and node.on_device:
                run.add(key, 'on_device', node)
            elif scope == 'device' and not node.on_device:
                run.add(key, 'not_on_device', node)
            else:
                (on_radio if node.on_device else cached).append(node)
        backup = None
        if cached or on_radio:
            run.report('backup')
            if db_path(self._db()) != expect.db_path:
                raise RadioChanged('the radio changed meanwhile: nothing was deleted')
            backup = self._db().pre_cleanup_backup()
        run.report('delete')
        self._forget(cached, expect, run)
        self._remove(on_radio, scope, expect, run)
        result = run.result(backup.name if backup else None)
        logger.info(f"Contact cleanup ({scope}): {result['outcomes']}, backup {result['backup']}")
        return result

    def _read_radio_list(self) -> None:
        """Another app may have put a contact on the radio. Best effort: a
        contact forgotten here that is on it comes back with the next list."""
        if not getattr(self._radio, 'is_connected', False):
            return
        try:
            self._radio.contacts.device_contacts()
        except Exception as e:
            logger.warning(f'Contact list of the radio not read before a cleanup: {e}')

    def _forget(self, nodes, expect: Expected, run: '_Run') -> None:
        for i in range(0, len(nodes), BATCH):
            if i:
                time.sleep(BATCH_PAUSE)
            run.check()
            live = self._admin.live_keys() or ()
            part = [n for n in nodes[i:i + BATCH]]
            keys = [n.public_key for n in part if n.public_key not in live]
            db = self._db()
            try:
                outcomes = in_database(db, expect.db_path, db.forget_contacts, keys)
            except DatabaseSwapped:
                run.stop('radio_changed', nodes[i:])
                break
            for n in part:
                run.add(n.public_key, outcomes.get(n.public_key, 'on_device'), n)
            self._no_longer_pending([k for k in keys if outcomes[k] == 'deleted'])
            self._radio._publish('contacts.changed')
            run.report('delete')

    def _no_longer_pending(self, keys) -> None:
        for key in keys:
            self._admin._drop_pending(key)

    def _remove(self, nodes, scope: str, expect: Expected, run: '_Run') -> None:
        timeouts = 0
        for i, node in enumerate(nodes):
            if i:
                time.sleep(RADIO_PAUSE)
            run.check()
            outcome = self._remove_one(node.public_key, scope, expect)
            timeouts = timeouts + 1 if outcome == 'radio_timeout' else 0
            if outcome in STOPS or timeouts >= MAX_TIMEOUTS:
                run.stop(outcome, nodes[i:])
                run.report('delete')
                return
            run.add(node.public_key, outcome, node)
            run.report('delete')

    def _remove_one(self, key: str, scope: str, expect: Expected) -> str:
        try:
            facts = self._db().cleanup_facts([key])
            why = holds(facts.nodes[0], facts) if facts.nodes else ['not_found']
            if why:
                return why[0]
            self._admin.delete(key, scope, expect)
            return 'deleted'
        except NotConnected:
            return 'not_connected'
        except RadioChanged:
            return 'radio_changed'
        except RadioTimeout:
            return 'radio_timeout'
        except RadioRejected:
            return 'radio_rejected'
        except (RadioError, Exception) as e:
            logger.error(f'Cleanup of {key[:12]} failed: {e}')
            return 'failed'

    # -- the nightly job -----------------------------------------------------------

    def settings(self) -> dict:
        """{enabled, hour, scope, filters, paused}; what 2.x saved is read in
        today's form until it is saved again (migrate_settings)."""
        db = self._db()
        stored = db.get_setting_json(SETTINGS, None)
        if isinstance(stored, dict):
            return {**default_settings(), **stored}
        old = db.get_setting_json(OLD_SETTINGS, None)
        return migrate_settings(old) if isinstance(old, dict) else default_settings()

    def change_settings(self, change: dict, expect: Optional[Expected] = None) -> dict:
        """Change any of enabled, hour, scope and filters. ValueError."""
        unknown = sorted(set(change) - {'enabled', 'hour', 'scope', 'filters'})
        if unknown:
            raise ValueError(f'unknown field {str(unknown[0])[:80]} (enabled, hour, scope, filters)')
        new = dict(self.settings())
        if 'enabled' in change:
            if not isinstance(change['enabled'], bool):
                raise InvalidField('enabled', 'invalid', 'enabled must be true or false')
            new.update(enabled=change['enabled'], paused=False)
        if 'hour' in change:
            hour = change['hour']
            if isinstance(hour, bool) or not isinstance(hour, int) or not 0 <= hour <= 23:
                raise InvalidField('hour', 'invalid', 'hour must be an integer from 0 to 23')
            new['hour'] = hour
        if 'scope' in change:
            new['scope'] = check_scope(change['scope'])
        if 'filters' in change:
            new['filters'] = check_filters(change['filters']).public()
            new.pop('advert_days', None)            # the owner has seen the new filters
        if new['enabled'] and not new['filters'].get('not_heard_days'):
            # Nobody looks at a preview at night: without it, a contact heard
            # for the first time an hour ago could go
            raise InvalidField('filters.not_heard_days', 'required',
                               'the nightly cleanup needs a number of days without a sign')
        # The old settings are switched off with the first change: an older
        # version started again on this database must not go by them
        db = self._db()
        merge = {OLD_SETTINGS: {'enabled': False}} \
            if db.get_setting_json(OLD_SETTINGS, None) else None
        try:
            in_database(db, expect.db_path if expect else db_path(db), db.change_settings,
                        {SETTINGS: new}, merge)
        except DatabaseSwapped as e:
            raise RadioChanged('the radio changed meanwhile: nothing was changed') from e
        return new

    def nightly(self) -> Optional[Dict]:
        """The job: the same preview, the same delete. None when it is off."""
        settings = self.settings()
        if not settings['enabled']:
            return None
        filters = check_filters(settings['filters'])
        if settings.get('advert_days'):
            from dataclasses import replace
            filters = replace(filters, advert_days=settings['advert_days'])
        scope = check_scope(settings['scope'])
        self.check(scope)
        selection: Selection = self.preview(scope, filters)['selection']
        keys = [m.node.public_key for m in selection.matches]
        logger.info(f'Nightly contact cleanup ({scope}, {filters.public()}): {len(keys)} to '
                    f'delete, {selection.kept_back} kept back')
        if not keys:
            return {'deleted': 0, 'failed': 0, 'outcomes': {}, 'failures': [], 'backup': None}
        expect = Expected(radio=live_radio(self._radio), db_path=db_path(self._db()))

        def run(op):
            op.expect = expect
            return self.delete(scope, keys, op)
        return self._radio.operations.run('contacts.cleanup', None, run, cancellable=True,
                                          journal=True)


class _Run:
    """The outcomes of one delete, its progress and its cancel."""

    def __init__(self, keys: List[str], op, operations):
        self.total, self._op, self._operations = len(keys), op, operations
        self.outcomes: Dict[str, int] = {}
        self.failures: List[Dict] = []

    def check(self) -> None:
        if self._op is None:
            return
        self._op.check_cancelled()
        authorised: Optional[Callable] = self._op.authorised
        if authorised is not None and not authorised():
            raise PermissionError('no longer allowed to delete contacts')

    def add(self, key: str, outcome: str, node) -> None:
        self.outcomes[outcome] = self.outcomes.get(outcome, 0) + 1
        if outcome != 'deleted' and len(self.failures) < MAX_FAILURES:
            self.failures.append({'public_key': key, 'name': node.name if node else '',
                                  'outcome': outcome})

    def stop(self, outcome: str, nodes) -> None:
        """The rest gets this outcome, untried."""
        for n in nodes:
            self.add(n.public_key, outcome, n)

    def report(self, phase: str) -> None:
        if self._op is None:
            return
        done, deleted = sum(self.outcomes.values()), self.outcomes.get('deleted', 0)
        self._operations.progress(self._op, phase=phase, done=done, total=self.total,
                                  deleted=deleted, failed=done - deleted)

    def result(self, backup: Optional[str]) -> Dict:
        deleted = self.outcomes.get('deleted', 0)
        return {'deleted': deleted, 'failed': sum(self.outcomes.values()) - deleted,
                'outcomes': dict(self.outcomes), 'failures': self.failures, 'backup': backup}
