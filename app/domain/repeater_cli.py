"""Repeater text-CLI replies and the `region` command language.

Pure parsing and command building for remote repeater administration, moved
verbatim from app/routes/api.py in stage 3 R1. The repeater service (R8)
will own the callers.
"""

from app.domain.regions import is_valid_region_name


# A field can be missing for two permanent, blameless reasons, and the firmware
# says which in the reply: `??:` (get) / `unknown config:` (set) mean this
# firmware build has no such setting, `Error: unsupported` means it has the
# setting but the hardware cannot do it. Neither is a failure worth a red badge,
# and neither can be predicted from FIRMWARE_VER_CODE — it stayed at 13 across
# v1.16→v1.17, so it cannot gate anything that release added (`cad`). The reply
# text is the only capability signal available for a remote repeater.
# Matched as prefixes, not whole sentences: v1.17 already shortened
# "Error: unsupported by this board" to "Error: unsupported".
_UNSUPPORTED_REPLY_PREFIXES = ('??:', 'unknown config:', 'error: unsupported')


def _reply_is_unsupported(reply):
    """True when the reply says the node has no such setting, rather than failing."""
    return (reply or '').strip().lower().startswith(_UNSUPPORTED_REPLY_PREFIXES)


def _settings_batch_fatal(result):
    """True when a repeater_cmd_wait failure will also hit every remaining field."""
    error = (result.get('error') or '').lower()
    return bool(result.get('busy')) or 'not connected' in error


# A repeater decides which flood-scoped packets it forwards from its own region
# map, edited over text CLI (`region ...`, helpers/CommonCLI.cpp). Two firmware
# details shape everything below.
#
# 1. Edits are RAM-only. `put`, `remove`, `allowf` and `denyf` mutate the map in
#    memory and are lost on reboot until `region save` writes it to flash, so
#    the UI stages edits behind an explicit Save. `region default` is the one
#    exception: the firmware calls saveRegions() itself, so it persists alone.
#
# 2. The bare `region` reply is an indented tree capped at 160 bytes by the
#    firmware (`exportTo(reply, 160)`), one line per region:
#
#        *^ F        <- wildcard root, `^` = home region, ` F` = flood allowed
#         pl F       <- one space of indent per level of nesting
#         kra        <- no ` F` suffix means flood denied
#
#    With enough regions that tree does not fit and the firmware truncates it
#    silently, so the parser reports truncation rather than pretending the tail
#    was never there.
#
# The binary AnonReqType.REGIONS request (device_manager.repeater_req_regions)
# is deliberately not used here: it answers with exportNamesTo(), a flat
# comma-separated list of *allowed* names only — no hierarchy, no deny flags and
# no home marker, which is most of what this screen shows.

_REGION_TREE_MAX = 160  # firmware's exportTo() buffer; see note above

# Actions that only touch the in-RAM map, so the UI must follow them with
# `save`. `set_default` and `clear_default` are absent: the firmware persists
# those itself.
_REGION_DIRTYING = frozenset({'add', 'remove', 'allow_flood', 'deny_flood', 'set_home', 'move'})


def _parse_region_line(line):
    """One line of the `region` tree → (depth, name, flood_allowed, is_home).

    Returns None for a blank line. Suffixes are stripped right-to-left because a
    region may legitimately be named `F` or end in `^`; the firmware has the
    same ambiguity and resolves it the same way.
    """
    stripped = line.lstrip(' ')
    if not stripped.strip():
        return None
    depth = len(line) - len(stripped)
    body = stripped.strip()
    flood_allowed = body.endswith(' F')
    if flood_allowed:
        body = body[:-2].rstrip()
    is_home = body.endswith('^')
    if is_home:
        body = body[:-1]
    if not body:
        return None
    # Stored names may carry the `#` that marks an auto-derived scope key. The
    # tree export strips it but `region get` does not, so strip it either way
    # and a name read here is the same string the user typed.
    return depth, body.lstrip('#'), flood_allowed, is_home


def _parse_region_tree(raw):
    """Parse a bare `region` reply into a flat list of entries with parents.

    Entries keep tree order and carry `depth` plus `parent` (the enclosing
    region's name, None at the root) so the UI can indent without re-deriving
    the hierarchy.
    """
    entries = []
    stack = []  # (depth, name) of the currently open ancestors
    for line in (raw or '').split('\n'):
        parsed = _parse_region_line(line)
        if not parsed:
            continue
        depth, name, flood_allowed, is_home = parsed
        while stack and stack[-1][0] >= depth:
            stack.pop()
        entries.append({
            'name': name,
            'depth': depth,
            'parent': stack[-1][1] if stack else None,
            'flood_allowed': flood_allowed,
            'is_home': is_home,
            'is_root': name == '*',
        })
        stack.append((depth, name))
    return entries


def _region_tree_truncated(raw):
    """True when the tree lost its tail, or may have.

    A complete export always ends with the newline printChildRegions() writes
    after the last region. Without one it was clipped: by the firmware's
    160-byte export buffer, or earlier by an own radio with shorter frames. A
    buffer that is full (159 bytes and the NUL) may also end at a line by chance.
    """
    text = raw or ''
    return bool(text.strip()) and (
        not text.endswith('\n') or len(text.encode('utf-8')) >= _REGION_TREE_MAX - 1)


def _region_descendants(entries, name):
    """Every region nested under `name`, at any depth."""
    children = {}
    for e in entries:
        children.setdefault(e.get('parent'), []).append(e['name'])
    found = set()
    stack = list(children.get(name, ()))
    while stack:
        current = stack.pop()
        if current in found:
            continue            # a pre-existing cycle must not spin here
        found.add(current)
        stack.extend(children.get(current, ()))
    return found


def _region_command(action, name, parent):
    """Region action → (CLI command text, None), or (None, error message)."""
    if action == 'save':
        return 'region save', None
    if action == 'clear_default':
        return 'region default <null>', None
    if not name:
        return None, 'Missing region name'
    # `*` is the wildcard root: it always exists, cannot be created or deleted,
    # and only its flood flag and home marker are editable.
    if name == '*':
        if action not in ('allow_flood', 'deny_flood', 'set_home'):
            return None, 'The wildcard region cannot be added, removed or made default'
    else:
        ok, err = is_valid_region_name(name)
        if not ok:
            return None, err
    if action == 'add':
        if parent and parent != '*':
            ok, err = is_valid_region_name(parent)
            if not ok:
                return None, f'Invalid parent: {err}'
            return f'region put {name} {parent}', None
        return f'region put {name}', None
    commands = {
        'remove':      f'region remove {name}',
        'allow_flood': f'region allowf {name}',
        'deny_flood':  f'region denyf {name}',
        'set_home':    f'region home {name}',
        'set_default': f'region default {name}',
    }
    cmd = commands.get(action)
    return (cmd, None) if cmd else (None, f'Unknown action: {action}')


# -- settings batches (moved from app/routes/api.py in R8) --------------------

# Settings section → ordered CLI-readable fields (`get <field>`), mirrored by
# SETTINGS_SECTIONS in repeater-manage.js. The admin password is write-only
# (`password <pw>`, no get), so it is POST-able but never part of a GET batch.
REPEATER_SETTINGS_FIELDS = {
    'basic':    ('name', 'guest.password'),
    'radio':    ('radio', 'tx', 'radio.rxgain'),
    'location': ('lat', 'lon'),
    'features': ('repeat', 'allow.read.only', 'multi.acks'),
    'network':  ('loop.detect', 'dutycycle'),
    'advert':   ('advert.interval', 'flood.advert.interval', 'flood.max',
                 'flood.max.unscoped', 'flood.max.advert'),
    'operator': ('owner.info',),
    'advanced': ('path.hash.mode', 'rxdelay', 'txdelay', 'direct.txdelay',
                 'int.thresh', 'agc.reset.interval', 'cad'),
}

# The firmware casts these to one byte before it looks at them: `flood.max 300`
# is stored as 44, with an OK. A number that fits it may still refuse.
_BYTE_FIELDS = {
    'flood.max': (0, 255), 'flood.max.unscoped': (0, 255), 'flood.max.advert': (0, 255),
    'path.hash.mode': (0, 255), 'multi.acks': (0, 255), 'int.thresh': (0, 255),
    'agc.reset.interval': (0, 1023), 'tx': (-128, 127),
}
MAX_OWNER_INFO = 119            # bytes; the rest is cut off without a word


def _unfit(field, value):
    """Why the node would store something else than ``value``, or None."""
    if field == 'owner.info' and len(value.encode('utf-8', 'replace')) > MAX_OWNER_INFO:
        return f'owner.info must be at most {MAX_OWNER_INFO} bytes'
    if field not in _BYTE_FIELDS:
        return None
    low, high = _BYTE_FIELDS[field]
    try:
        fits = low <= float(value) <= high
    except ValueError:
        fits = False            # atoi() would read it as 0
    return None if fits else f'{field} must be a number from {low} to {high}'


REPEATER_SETTINGS_WRITABLE = frozenset(
    field for fields in REPEATER_SETTINGS_FIELDS.values() for field in fields
) | {'password'}


def read_get_reply(reply):
    """Classify a `get <field>` reply: ('value', v) | ('unsupported', r) | ('error', msg)."""
    reply = (reply or '').strip()
    if reply.startswith('>'):
        return 'value', reply[1:].strip()
    if _reply_is_unsupported(reply):
        return 'unsupported', reply
    return 'error', (f'Unexpected reply: {reply}' if reply else 'Empty reply')


def set_command(field, raw):
    """(command, error) for writing ``raw`` to ``field``; CR/LF become spaces."""
    value = str('' if raw is None else raw)
    value = value.replace('\r', ' ').replace('\n', ' ').strip()
    if not value and field != 'owner.info':
        return None, 'Empty value not allowed'
    unfit = _unfit(field, value)
    if unfit:
        return None, unfit
    return (f'password {value}' if field == 'password' else f'set {field} {value}'), None


def classify_set_reply(reply):
    """Per-field result of a `set`: ok | reboot_required | unsupported | failed."""
    reply = (reply or '').strip()
    low = reply.lower()
    if _reply_is_unsupported(reply):
        return {'status': 'unsupported', 'reply': reply}
    if 'reboot' in low:
        return {'status': 'reboot_required', 'reply': reply}
    if low.startswith('ok') or low.startswith('password now'):
        return {'status': 'ok', 'reply': reply}
    return {'status': 'failed', 'reply': reply, 'error': reply or 'Empty reply'}


def region_reply_ok(reply):
    """A region action took effect: not `Err...` and not empty."""
    reply = (reply or '').strip()
    return not (reply.lower().startswith('err') or not reply)


REGION_ACTIONS = ('add', 'remove', 'allow_flood', 'deny_flood', 'set_home', 'move',
                  'set_default', 'clear_default', 'save')


def check_region_edit(action, name, parent):
    """(command, parent, error) of a region edit. The command is None for a
    move, which reads the tree first (RepeaterService.move_region); its parent
    is '' for the root."""
    # A newline would split the CLI text into a second command, and a space
    # would shift the remainder into the next positional argument.
    if any(c in (name + parent) for c in '\r\n '):
        return None, parent, 'Invalid region name'
    if action != 'move':
        cmd, error = _region_command(action, name, parent)
        return cmd, parent, error
    if name == '*':
        return None, parent, 'The wildcard region cannot be moved'
    ok, err = is_valid_region_name(name)
    if not ok:
        return None, parent, err
    if not parent or parent == '*':
        return None, '', None   # '*' and '' both mean the wildcard root
    ok, err = is_valid_region_name(parent)
    return None, parent, None if ok else f'Invalid parent: {err}'


def _named_other(action, name, reply):
    """The region home or default was set to when it is not ``name``, or None.
    The firmware takes the start of a name for the region it begins."""
    said = {'set_home': 'home is now ', 'set_default': 'default scope is now '}.get(action)
    reply = (reply or '').strip()
    if said is None or not reply.startswith(said):
        return None
    got = reply[len(said):].strip()
    return None if got.lstrip('#') == (name or '').strip().lstrip('#') else got


def region_result(action, cmd, reply, elapsed_ms=None):
    """What a region command did, from its reply.

    The firmware answers `OK`, `OK - (flood allowed)`, ` home is now x` or
    ` default scope is now x`. Anything starting with `Err` is a refusal
    (`Err - not empty` for a region that still has children, `Err - unknown
    region`), and an empty reply means the command never ran. A refusal is the
    repeater enforcing its own rule, not a transport failure: callers read
    `ok`, and `dirty` (in RAM only, needs a `save`) stays false because
    nothing changed.
    """
    reply = (reply or '').strip()
    ok = region_reply_ok(reply)
    error = None if ok else (reply or 'Empty reply')
    other = _named_other(action, (cmd or '').rpartition(' ')[2], reply)
    if other is not None:
        ok, error = False, f'The repeater took another region: {other}'
    return {'ok': ok, 'action': action, 'command': cmd, 'reply': reply, 'error': error,
            'dirty': ok and action in _REGION_DIRTYING, 'elapsed_ms': elapsed_ms}


def reply_outcome(reply):
    """applied | refused | unsupported | failed (a reply nobody knows)."""
    low = (reply or '').strip().lower()
    if low.startswith('ok'):
        return 'applied'
    if low.startswith('unknown command') or _reply_is_unsupported(reply):
        return 'unsupported'
    return 'refused' if low.lstrip('(').startswith(('err', 'error')) else 'failed'


def region_outcome(action, reply, name=None):
    """As reply_outcome, with what the firmware answers to each edit. Home and
    default count only for the region ``name`` that was asked for."""
    low = (reply or '').strip().lower()
    said = {'set_home': 'home is now ', 'set_default': 'default scope is now ',
            'clear_default': 'default scope is now <null>'}.get(action)
    if said is None:
        return reply_outcome(reply)
    if low.startswith(said.strip()) and _named_other(action, name, reply) is None:
        return 'applied'
    outcome = reply_outcome(reply)
    return 'failed' if outcome == 'applied' else outcome


def neighbour_prefix_error(prefix):
    """Why ``prefix`` is no neighbour prefix, or None.

    The firmware derives the byte count as len(hex) // 2, so an odd number of
    hex digits would silently drop half a byte and match a wider set than the
    caller asked for. '' matches every neighbour: callers decide about it.
    """
    if any(c not in '0123456789abcdefABCDEF' for c in prefix) or len(prefix) > 64:
        return 'Invalid pubkey prefix'
    if len(prefix) % 2:
        return 'Pubkey prefix needs an even number of hex digits'
    return None


def repeater_clock(data):
    """Unix seconds in the answer to a clock request; ValueError."""
    return int.from_bytes(bytes.fromhex((data or {}).get('data', '')[0:8]),
                          byteorder='little', signed=False)


def anonymous_regions(data):
    """(repeater clock, names) in the answer to the anonymous request 0x01:
    the clock u32, then the names of the regions the node forwards flood for,
    comma-separated ('*' when the wildcard allows flood), without '#'. The
    firmware leaves out names that do not fit, without saying so. ValueError
    when there is no clock."""
    raw = bytes.fromhex((data or {}).get('data', ''))
    if len(raw) < 4:
        raise ValueError('no clock in the answer')
    text = raw[4:].decode('utf-8', 'ignore').strip('\x00')
    names = [name.strip() for name in text.split(',')]
    return int.from_bytes(raw[:4], 'little', signed=False), [n for n in names if n]


# -- what /api/v1 checks before anything is sent (G9) -------------------------
# Limits of firmware 1.18 (NodePrefs, sendLogin, MAX_TEXT_LEN), in bytes

MAX_PASSWORD = 15
MAX_COMMAND = 160               # companion firmware code 13 and newer (frames of 176 bytes)
MAX_COMMAND_OLD = 159           # before: frames of 172 bytes, 13 of them not text
MAX_NODE_NAME = 31
SECRET_FIELDS = frozenset({'password', 'guest.password'})
SETTING_FIELDS = tuple(f for fields in REPEATER_SETTINGS_FIELDS.values() for f in fields)


def _has_control(text):
    return any(ord(c) < 32 or ord(c) == 127 for c in text)


def _utf8_len(text, name):
    try:
        return len(text.encode('utf-8'))
    except UnicodeEncodeError:
        raise ValueError(f'{name} is not valid text') from None


def check_password(value, name='password'):
    """A password a repeater can have; ValueError, never with the value in it.
    The firmware cuts longer ones off without a word, on setting and at login."""
    if not isinstance(value, str) or _has_control(value) or value != value.strip() \
            or _utf8_len(value, name) > MAX_PASSWORD:
        raise ValueError(f'{name} must be a string of at most {MAX_PASSWORD} bytes, without '
                         'blanks around it or control characters')
    return value


def max_command(firmware_code):
    """Bytes of CLI text one frame to the radio holds. A longer frame is cut
    off without a word, so an unknown radio counts as an old one."""
    new = isinstance(firmware_code, int) and firmware_code >= 13
    return MAX_COMMAND if new else MAX_COMMAND_OLD


def check_command_length(command, firmware_code):
    limit = max_command(firmware_code)
    if len(command.encode('utf-8')) > limit:
        raise ValueError(f'this radio sends at most {limit} bytes per command')


# What a remote node may not come back from: off for good, unreachable, or with
# another key. As the firmware matches: prefixes, case-sensitive (here not).
_LOCK_OUT = ('poweroff', 'shutdown', 'erase', 'start ota', 'clkreboot', 'tempradio', 'set radio ',
             'set freq ', 'set prv.key')


def _firmware_text(command):
    """A command as the node's firmware reads it: without leading blanks and
    the optional two-byte prefix (`XX|`)."""
    raw = command.encode('utf-8').lstrip(b' ')
    while raw[2:3] == b'|':
        raw = raw[3:].lstrip(b' ')
    return b' '.join(raw.split()).decode('utf-8', 'replace').lower()


def cli_refusal(command):
    """Why a command is never sent, or None."""
    words = _firmware_text(command).split(' ')
    if len(words) > 1 and words[0].startswith('region') and words[1] == 'load':
        # Every later command would be read as a line of the list
        return 'region load swallows every command that follows it: use regions.edit'
    return None


def cli_needs_name(command):
    return (_firmware_text(command) + ' ').startswith(_LOCK_OUT)


_NOT_NUMBERS = ('name', 'owner.info', 'password', 'guest.password')


def _not_finite(text):
    parts = text.lower().replace(',', ' ').split()
    return any(p.lstrip('+-').startswith(('nan', 'inf')) for p in parts)


def check_cli_text(value, name='command'):
    """One command as the radio takes it; ValueError, without the text in it."""
    text = value.strip() if isinstance(value, str) else ''
    if not text or _has_control(text) or _utf8_len(text, name) > MAX_COMMAND:
        raise ValueError(f'{name} must be 1 to {MAX_COMMAND} bytes of text in one line')
    return text


def check_setting(field, value):
    """The command that writes a setting; ValueError, never with the value in it."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError(f'{field} must be a string or a number')
    text = str(value)
    if (isinstance(value, float) and value - value != 0) or (
            field not in _NOT_NUMBERS and _not_finite(text)):
        raise ValueError(f'{field} must be finite')
    if _has_control(text):
        raise ValueError(f'{field} must not hold control characters')
    if field in SECRET_FIELDS:
        check_password(text, field)
    if field == 'name' and _utf8_len(text.strip(), field) > MAX_NODE_NAME:
        raise ValueError(f'name must be at most {MAX_NODE_NAME} bytes')
    if not text.strip() and field != 'owner.info':
        raise ValueError(f'{field} must not be empty')
    cmd, error = set_command(field, text)
    if error:
        raise ValueError(error)
    if _utf8_len(cmd, field) > MAX_COMMAND:
        raise ValueError(f'{field} is too long')
    return cmd


def applied_status(field, value, reply):
    """(status, error code) of one `set` from its reply. A reply names no
    command, but the one to `password` repeats the password, which must be ours."""
    reply = (reply or '').strip()
    echoed = reply.lower().startswith('password now')
    if field == 'password' and echoed:
        ours = reply.partition(':')[2].strip() == str(value).strip()
        return ('applied', None) if ours else ('failed', 'unexpected_reply')
    if echoed or (field == 'password' and reply.lower().startswith('ok')):
        return 'failed', 'unexpected_reply'
    status = classify_set_reply(reply)['status']
    if status == 'failed':
        return status, 'refused' if reply else 'empty_reply'
    return ('applied' if status == 'ok' else status), None


def status_view(data, room=False):
    """A status answer as /api/v1 names it. A room server's ends with its
    post counters, where the library reads the receive air time."""
    d = data or {}

    def num(key):
        v = d.get(key)
        return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    tail = num('rx_airtime')
    posts = int(tail) if room and tail is not None else None
    return {
        'battery_mv': num('bat'), 'tx_queue_len': num('tx_queue_len'),
        'noise_floor': num('noise_floor'), 'last_rssi': num('last_rssi'),
        'last_snr': num('last_snr'), 'packets_recv': num('nb_recv'),
        'packets_sent': num('nb_sent'), 'tx_air_secs': num('airtime'),
        'rx_air_secs': None if room else tail, 'uptime_secs': num('uptime'),
        'sent_flood': num('sent_flood'), 'sent_direct': num('sent_direct'),
        'recv_flood': num('recv_flood'), 'recv_direct': num('recv_direct'),
        'flood_dups': num('flood_dups'), 'direct_dups': num('direct_dups'),
        'error_flags': num('full_evts'), 'recv_errors': None if room else num('recv_errors'),
        'posts': None if posts is None else posts & 0xFFFF,
        'post_pushes': None if posts is None else posts >> 16,
    }


def parse_default_scope(reply):
    """`region default` reply → ('scope', name|None) or ('error', text)."""
    reply = (reply or '').strip()
    marker = 'default scope is'   # ` default scope is <name>` / `<null>`
    if marker in reply:
        name = reply.split(marker, 1)[1].strip()
        return 'scope', (None if name in ('<null>', '') else name.lstrip('#'))
    return 'error', reply or 'Empty reply'
