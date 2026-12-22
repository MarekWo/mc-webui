"""The console-only capabilities as structured operations (R15, audit section 6).

One table: operation kind -> what it needs, what it calls, whether it can be
cancelled, whether its result is sensitive. /api/v1 (R16) starts operations
only through ``CapabilityCatalogue.start``, which validates first (a
ValueError creates no operation) and then submits to the registry, so a
request never waits on the radio.

Every kind transmits or changes the radio, so all are owner-only.
``sensitive`` results (CLI replies) are redacted before they are stored and
are never pushed over the WebSocket; the owner reads them with GET.
"""
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

from app.redact import redact_reply
from app.services.sends import RadioChanged, db_path, live_radio


def _str(params, name, required=True, max_len=200):
    value = params.get(name)
    if value is None:
        if required:
            raise ValueError(f'{name} is required')
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise ValueError(f'{name} must be a non-empty string')
    return value.strip()


def _bool_or_none(params, name):
    value = params.get(name)
    if value is not None and not isinstance(value, bool):
        raise ValueError(f'{name} must be true or false')
    return value


@dataclass(frozen=True)
class Capability:
    kind: str
    run: Callable[[Any, dict, Any], Any]          # (facade, validated params, op) -> result
    validate: Callable[[dict], dict]
    target: Callable[[dict], Optional[str]]
    cancellable: bool = False
    sensitive: bool = False
    owner_only: bool = True
    quick: bool = False                           # local command: the route may wait for it
    check: Optional[Callable[[Any, dict], None]] = None   # (facade, params): raises, sync
    exclusive: bool = False                       # one at a time per target


def _contact_params(p):
    return {'contact': _str(p, 'contact')}


def _flags_params(p):
    out = {'contact': _str(p, 'contact')}
    from app.domain.contacts import CONTACT_FLAG_FIELDS
    fields = {k: _bool_or_none(p, k) for k in CONTACT_FLAG_FIELDS if k in p}
    if not any(v is not None for v in fields.values()):
        raise ValueError('Give at least one flag: ' + ', '.join(CONTACT_FLAG_FIELDS))
    out['fields'] = fields
    return out


def _autoadd_params(p):
    out = {}
    if 'manual' in p:
        out['manual'] = _bool_or_none(p, 'manual')
    if 'types' in p:
        if not isinstance(p['types'], dict):
            raise ValueError('types must be an object')
        out['types'] = p['types']
    if 'overwrite_oldest' in p:
        out['overwrite_oldest'] = _bool_or_none(p, 'overwrite_oldest')
    if 'hop_limit' in p:
        out['hop_limit'] = p['hop_limit']
    if not out:
        raise ValueError('Nothing to change (manual, types, overwrite_oldest, hop_limit)')
    from app.domain.contacts import autoadd_to_config
    autoadd_to_config(0, 0, types=out.get('types'), overwrite_oldest=out.get('overwrite_oldest'),
                      hop_limit=out.get('hop_limit', 'unchanged'))      # validates
    return out


def _trace_params(p):
    from app.services.probes import parse_trace_path
    return {'path': parse_trace_path(_str(p, 'path'))}


def _discover_params(p):
    from app.services.probes import node_type_mask
    kind = _str(p, 'type', required=False)
    node_type_mask(kind)
    return {'type': kind}


def _cli_params(p):
    command = _str(p, 'command', max_len=160)
    if len(command) < 2:
        raise ValueError('command is too short')
    return {'command': command}


def _dm_params(p):
    value = p.get('dm_id')
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError('dm_id must be a positive integer')
    return {'dm_id': value}


def _device_cli(dm, p, op):
    result = dm.run_device_cli(p['command'])
    if not result.get('success'):
        from app.radio.commands import RadioRejected
        raise RadioRejected(result.get('error') or 'CLI command failed')
    return {'reply': redact_reply(result.get('reply', ''))}


def _repeater(kind, *args):
    def run(dm, p, op):
        return dm.repeaters.request(p['contact'], kind, *args,
                                    call=dm.repeater_admin.call(op))
    return run


def _dm_cancel(dm, p, op):
    dm.direct.cancel_retry(p['dm_id'])
    return {'dm_id': p['dm_id'], 'cancelled': True}


def _approve_params(p):
    from app.services.contact_admin import check_keys
    return {'public_keys': check_keys(p.get('public_keys'))}


def _approve(dm, p, op):
    return dm.contact_admin.approve(
        p['public_keys'], op, progress=lambda **info: dm.operations.progress(op, **info))


def _cleanup_params(p):
    from app.services.contact_cleanup import check_delete
    return check_delete(p)


def _cleanup(dm, p, op):
    return dm.contact_cleanup.delete(p['scope'], p['public_keys'], op)


def _no_params(p):
    return {}


def _settings_params(p):
    from app.domain.device import check_settings
    return check_settings(p)


def _advert_params(p):
    return {'flood': _bool_or_none(p, 'flood') or False}


def _stats(dm, p, op):
    from app.domain.device import stats_view
    dm.device_admin.refresh_stats(op.expect)
    return stats_view(dm.device.last_stats(dm.radio_key))


def _room_login_params(p):
    """public_key (64 hex), password (None = the saved one, '' = blank, a
    string as given: never stripped, never echoed in an error), save."""
    from app.storage.radio_db.rooms import room_key
    key = p.get('public_key')
    if not isinstance(key, str):
        raise ValueError('public_key is required')
    key = room_key(key)
    password = p.get('password')
    if password is not None and (not isinstance(password, str) or len(password) > 64):
        raise ValueError('password must be a string of at most 64 characters, or null')
    save = p.get('save', False)
    if not isinstance(save, bool):
        raise ValueError('save must be true or false')
    if save and not password:
        raise ValueError('save needs a password')
    return {'public_key': key, 'password': password, 'save': save}


# -- repeaters and room servers by key (G9) ------------------------------------------

def _remote_params(more=None):
    """public_key plus what ``more(params)`` returns. Errors never hold a value."""
    def validate(p):
        from app.services.contact_admin import check_key
        out = {'public_key': check_key(p.get('public_key'))}
        if more is not None:
            out.update(more(p))
        return out
    return validate


def _one_of(params, name, allowed):
    value = params.get(name)
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"{name} must be one of {', '.join(allowed)}")
    return value


def _remote_login(p):
    """password None = the saved one, '' = blank (the node knows us already)."""
    from app.domain.repeater_cli import check_password
    password, save = p.get('password'), p.get('save', False)
    if password is not None:
        check_password(password)
    if not isinstance(save, bool):
        raise ValueError('save must be true or false')
    if save and not password:
        raise ValueError('save needs a password')
    return {'password': password, 'save': save}


def _remote_neighbour(p):
    from app.domain.repeater_cli import neighbour_prefix_error
    prefix, everything = p.get('prefix'), p.get('all', False)
    if not isinstance(everything, bool):
        raise ValueError('all must be true or false')
    if prefix is not None and not isinstance(prefix, str):
        raise ValueError('prefix must be a string')
    prefix = (prefix or '').strip().lower()
    if bool(prefix) == everything:          # '' alone would remove every neighbour
        raise ValueError('give either prefix or all')
    error = neighbour_prefix_error(prefix)
    if error:
        raise ValueError(error)
    return {'prefix': prefix, 'all': everything}


def _remote_read(p):
    from app.domain.repeater_cli import SETTING_FIELDS
    fields = p.get('fields')
    if not isinstance(fields, list) or not fields or len(fields) > len(SETTING_FIELDS) \
            or any(not isinstance(f, str) or f not in SETTING_FIELDS for f in fields):
        raise ValueError('fields must be a list of settings: ' + ', '.join(SETTING_FIELDS))
    return {'fields': list(dict.fromkeys(fields))}


def _remote_write(p):
    from app.domain.repeater_cli import REPEATER_SETTINGS_WRITABLE, check_setting
    values = p.get('values')
    if not isinstance(values, dict) or not values or set(values) - REPEATER_SETTINGS_WRITABLE:
        raise ValueError('values must be an object of settings: '
                         + ', '.join(sorted(REPEATER_SETTINGS_WRITABLE)))
    for field, value in values.items():
        check_setting(field, value)
    return {'values': dict(values)}


def _remote_region(p):
    from app.domain.repeater_cli import REGION_ACTIONS, check_region_edit
    action = _one_of(p, 'action', REGION_ACTIONS)
    names = {}
    for name in ('name', 'parent'):
        value = p.get(name)
        if value is not None and not isinstance(value, str):
            raise ValueError(f'{name} must be a string')
        names[name] = (value or '').strip()
    command, parent, error = check_region_edit(action, names['name'], names['parent'])
    if error:
        raise ValueError(error)
    return {'action': action, 'name': names['name'], 'parent': parent, 'command': command}


def _confirm_param(p):
    confirm = p.get('confirm_name')
    if confirm is not None and (not isinstance(confirm, str) or len(confirm) > 100):
        raise ValueError('confirm_name must be a string')
    return {'confirm_name': confirm}


def _remote_action(p):
    from app.services.repeaters import REPEATER_ACTIONS
    return {'action': _one_of(p, 'action', tuple(REPEATER_ACTIONS)), **_confirm_param(p)}


def _remote_cli(p):
    from app.domain.repeater_cli import check_cli_text, cli_refusal
    command = check_cli_text(p.get('command'))
    refusal = cli_refusal(command)
    if refusal:
        raise ValueError(refusal)
    return {'command': command, **_confirm_param(p)}


def _remote_kinds():
    """Owner-only, one at a time per node and kind. ``sensitive``: the params
    or the result may hold a secret, or the kind sends CLI text (a reply names
    no command, a late one may be another command's)."""
    def kind(name, method, more=None, need=None, check=None, rooms=True, progress=False, **kw):
        def run(dm, p, op):
            extra = {'progress': lambda **info: dm.operations.progress(op, **info)} \
                if progress else {}
            return getattr(dm.repeater_admin, method)(p, op, **extra)

        def checked(dm, p):
            if check is not None:
                getattr(dm.repeater_admin, check)(p)
            else:
                dm.repeater_admin.check(p, need, rooms)
        return Capability(f'repeater.{name}', run, _remote_params(more),
                          lambda p: p['public_key'], check=checked, exclusive=True, **kw)
    secret = {'sensitive': True, 'need': 'admin'}
    return (
        kind('login', 'login', _remote_login, check='check_login', sensitive=True),
        kind('logout', 'logout', quick=True),
        kind('status', 'status', need='login', cancellable=True),
        kind('telemetry', 'telemetry', need='login', cancellable=True),
        kind('neighbours', 'neighbours', need='login', rooms=False, cancellable=True),
        kind('clock', 'clock', rooms=False, cancellable=True),   # anonymous (T18)
        kind('owner_info', 'owner_info', need='login', rooms=False, cancellable=True),
        kind('neighbour_remove', 'neighbour_remove', _remote_neighbour, rooms=False, **secret),
        kind('settings.read', 'read_settings', _remote_read, progress=True, cancellable=True,
             **secret),
        kind('settings.write', 'write_settings', _remote_write, check='check_write', progress=True,
             cancellable=True, sensitive=True),
        kind('regions.read', 'read_regions', cancellable=True, **secret),
        kind('regions.edit', 'edit_region', _remote_region, **secret),
        kind('regions.anonymous', 'regions_anonymous', rooms=False, cancellable=True),  # T19
        kind('action', 'action', _remote_action, check='check_action', sensitive=True),
        kind('cli', 'cli', _remote_cli, check='check_cli', sensitive=True),
    )


CAPABILITIES: Dict[str, Capability] = {c.kind: c for c in (
    Capability('path.trace', lambda dm, p, op: dm.probes.trace(p['path'], op), _trace_params,
               lambda p: p['path'], cancellable=True),
    Capability('node.ping', lambda dm, p, op: dm.probes.ping(p['contact'], op), _contact_params,
               lambda p: p['contact'], cancellable=True),
    Capability('mesh.discover', lambda dm, p, op: {'nodes': dm.probes.discover_nodes(p['type'], op)},
               _discover_params, lambda p: p['type'], cancellable=True),
    Capability('path.discover', lambda dm, p, op: dm.paths.discover(p['contact'], op, slot_wait=30),
               _contact_params, lambda p: p['contact'], cancellable=True),
    Capability('path.advert', lambda dm, p, op: dm.paths.advert(p['contact']), _contact_params,
               lambda p: p['contact'], quick=True),
    Capability('contact.telemetry',
               lambda dm, p, op: {'lpp': dm.telemetry.request(p['contact'], op, slot_wait=30)},
               _contact_params, lambda p: p['contact'], cancellable=True),
    Capability('contact.neighbours',
               lambda dm, p, op: dm.telemetry.neighbours(p['contact'], op, slot_wait=30),
               _contact_params, lambda p: p['contact'], cancellable=True),
    Capability('device.telemetry', lambda dm, p, op: dm.telemetry.self_telemetry(), _no_params,
               lambda p: None, quick=True),
    Capability('contact.flags', lambda dm, p, op: dm.paths.set_flags(p['contact'], **p['fields']),
               _flags_params, lambda p: p['contact'], quick=True),
    Capability('contacts.approve', _approve, _approve_params, lambda p: None, cancellable=True),
    Capability('contacts.cleanup', _cleanup, _cleanup_params, lambda p: None, cancellable=True,
               exclusive=True, check=lambda dm, p: dm.contact_cleanup.check(p['scope'])),
    Capability('device.stats', _stats, _no_params, lambda p: None, quick=True),
    Capability('device.configure',
               lambda dm, p, op: dm.device_admin.configure(p, op.expect), _settings_params,
               lambda p: None, quick=True, check=lambda dm, p: dm.device_admin.check(p)),
    Capability('device.advert', lambda dm, p, op: dm.device_admin.advert(p['flood'], op.expect),
               _advert_params, lambda p: None, quick=True),
    Capability('device.reboot', lambda dm, p, op: dm.device_admin.reboot(op.expect), _no_params,
               lambda p: None, quick=True),
    Capability('device.time', lambda dm, p, op: dm.device_admin.time(op.expect), _no_params,
               lambda p: None, quick=True),
    Capability('device.sync_clock', lambda dm, p, op: dm.device_admin.sync_clock(op.expect),
               _no_params, lambda p: None, quick=True),
    Capability('device.autoadd', lambda dm, p, op: dm.contacts.auto_add_policy(), _no_params,
               lambda p: None, quick=True),
    Capability('device.autoadd.set', lambda dm, p, op: dm.contacts.set_auto_add_policy(**p),
               _autoadd_params, lambda p: None, quick=True),
    Capability('device.cli', _device_cli, _cli_params, lambda p: None, sensitive=True, quick=True),
    Capability('repeater.mma', _repeater('mma', 3600, 0), _contact_params, lambda p: p['contact']),
    Capability('repeater.acl', _repeater('acl'), _contact_params, lambda p: p['contact']),
    Capability('repeater.owner', _repeater('owner'), _contact_params, lambda p: p['contact']),
    *_remote_kinds(),
    Capability('dm.cancel_retry', _dm_cancel, _dm_params, lambda p: str(p['dm_id']), quick=True),
    # R18: the password lives only in this closure's params; sensitive keeps
    # the error text (and result) out of the stored record and the WebSocket
    Capability('room.login',
               lambda dm, p, op: dm.rooms.login(p['public_key'], p['password'], p['save']),
               _room_login_params, lambda p: p['public_key'], sensitive=True),
)}


class CapabilityCatalogue:
    def __init__(self, facade):
        self._dm = facade

    @staticmethod
    def kinds() -> list:
        return sorted(CAPABILITIES)

    @staticmethod
    def describe() -> list:
        return [{'kind': c.kind, 'cancellable': c.cancellable, 'sensitive': c.sensitive,
                 'owner_only': c.owner_only, 'quick': c.quick} for c in
                (CAPABILITIES[k] for k in sorted(CAPABILITIES))]

    def start(self, kind: str, params: Optional[dict] = None, started_by: Optional[str] = None,
              expect=None, authorised=None):
        """Validate and submit; returns the Operation. Unknown kind ->
        LookupError; bad params -> ValueError; caps -> TooManyOperations;
        what ``check`` raises (LoginRequired...): nothing was started.
        ``expect`` (Expected): what the request saw. The operation fails with
        RadioChanged when the radio is another one by the time it runs; the
        kinds that change the radio check it again before each command.
        ``authorised``: () -> bool, whether whoever started it still may; the
        repeater.* kinds ask before each command."""
        cap = CAPABILITIES.get(kind)
        if cap is None:
            raise LookupError(f'Unknown operation kind {kind!r}')
        if params is not None and not isinstance(params, dict):
            raise ValueError('params must be an object')
        p = cap.validate(params or {})
        dm = self._dm
        if cap.check is not None:
            cap.check(dm, p)

        def run(op):
            if expect is not None and (live_radio(dm) not in ('', expect.radio)
                                       or db_path(dm.db) != expect.db_path):
                raise RadioChanged('the radio changed meanwhile: nothing was done')
            return cap.run(dm, p, op)
        return dm.operations.submit(kind, cap.target(p), run,
                                    cancellable=cap.cancellable, sensitive=cap.sensitive,
                                    started_by=started_by, expect=expect,
                                    exclusive=cap.exclusive, authorised=authorised)
