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
    """True when the firmware's 160-byte export buffer clipped the tree.

    A complete export always ends with the newline printChildRegions() writes
    after the last region, so a full-length reply without one lost its tail.
    """
    text = raw or ''
    return len(text) >= _REGION_TREE_MAX - 2 and not text.endswith('\n')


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


def parse_default_scope(reply):
    """`region default` reply → ('scope', name|None) or ('error', text)."""
    reply = (reply or '').strip()
    marker = 'default scope is'   # ` default scope is <name>` / `<null>`
    if marker in reply:
        name = reply.split(marker, 1)[1].strip()
        return 'scope', (None if name in ('<null>', '') else name.lstrip('#'))
    return 'error', reply or 'Empty reply'
