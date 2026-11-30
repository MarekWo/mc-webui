"""
HTTP contract snapshot of the /api routes the web UI calls (v3 stage 2, T11).

For every case: the status code and the *shape* of the response (keys and value
types, see tests/shapes.py), in two states:

- ``not connected``: the app on a never-started DeviceManager (as ``client``)
- ``connected``: the same app on the fake radio of tests/fakes.py (as
  ``device_client``), commands answered OK / MSG_SENT unless _seed_device or a
  case setup scripts a realistic reply

The expected answers live in tests/snapshots/api_contract.json, keyed
``"METHOD /api/rule [state]"`` (plus ``" #variant"`` where a rule has several
cases). Values are never stored, so timestamps and ids do not make the
snapshot host- or Docker-specific; the build info is fixed per test because
/api/check-update branches on it. The network (``requests``), the observer's
MQTT reload thread is stubbed.

A failure means the HTTP contract the page relies on changed. That may be
intended (stage 3 rebuilds /api on services), but it has to be a decision.

Regenerate after an intended change (on the host; the Docker recipe mounts
the tree read-only):

    MC_UPDATE_SNAPSHOTS=1 uv run --no-project --python 3.11 \\
        --with-requirements requirements-dev.txt python -m pytest -q tests/test_api_contract.py

and review the diff of tests/snapshots/api_contract.json like code. Running a
subset (``-k``) in update mode rewrites only the cases that ran.

Every /api rule must either have a case here or a reason in ``NOT_PINNED``;
``test_every_api_rule_is_pinned_or_excused`` enforces it.
"""

import json
import os
import re
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Optional, Tuple

import pytest

from tests.conftest import signed_in_client

pytest.importorskip('meshcore', reason='app.main needs the meshcore lib')

from tests.shapes import response_shape  # noqa: E402

pytestmark = pytest.mark.characterization

SNAPSHOT_FILE = Path(__file__).parent / 'snapshots' / 'api_contract.json'
UPDATE = os.environ.get('MC_UPDATE_SNAPSHOTS') == '1'

NC = 'not connected'
ON = 'connected'
BOTH = (NC, ON)

# ----------------------------------------------------------------------------
# Seed data (the same in every test; each test gets a fresh database)
# ----------------------------------------------------------------------------

CONTACT = 'c1' * 32          # chat contact, on the device
CACHED = 'c2' * 32           # chat contact, cache only (not on the device)
REPEATER = 'c3' * 32         # repeater, on the device, in My Repeaters
PENDING = 'c4' * 32          # pending contact (manual approval)
NEW_KEY = 'c5' * 32          # a key nothing knows yet
PUBLIC_SECRET = '8b3387e9c5cdea6ac9e5edbaa115cd72'
TEST_SECRET = '5c' * 16


def _seed(db) -> dict:
    """Fill the database; returns the ids the case paths refer to."""
    now = int(time.time())
    db.upsert_channel(0, 'Public', PUBLIC_SECRET)
    db.upsert_channel(3, '#test', TEST_SECRET)
    db.upsert_contact(CONTACT, 'Kosu', type=1, last_advert=now - 60,
                      adv_lat=52.2, adv_lon=21.0, source='device')
    db.upsert_contact(CACHED, 'Cached', type=1, last_advert=now - 120,
                      adv_lat=52.1, adv_lon=21.1, source='advert')
    db.upsert_contact(REPEATER, 'Rpt', type=2, last_advert=now - 30,
                      adv_lat=52.3, adv_lon=21.2, source='device')
    msg_id = db.insert_channel_message(0, 'Kosu', 'hello world', now - 50,
                                       sender_timestamp=now - 51, snr=5.5, path_len=1,
                                       pkt_payload='aa' * 16)
    own_msg_id = db.insert_channel_message(0, 'MarWoj', 'hello back', now - 40,
                                           sender_timestamp=now - 40, is_own=True,
                                           pkt_payload='bb' * 16)
    db.insert_channel_message(3, 'Kosu', 'on test', now - 45, snr=4.0, path_len=0)
    # three days back: /api/archives lists past dates only (never empty, even at midnight)
    db.insert_channel_message(3, 'Kosu', 'archived', now - 3 * 86400, snr=4.0, path_len=0)
    db.insert_echo('bb' * 16, path='c3', snr=6.0, direction='incoming', cm_id=own_msg_id)
    db.insert_echo('aa' * 16, path='c3', snr=5.5, direction='incoming', cm_id=msg_id)
    db.insert_direct_message(CONTACT, 'in', 'hi there', now - 30,
                             sender_timestamp=now - 31, snr=7.0, path_len=1)
    db.insert_direct_message(CONTACT, 'out', 'hi back', now - 20, expected_ack='a0000001')
    path_id = db.add_contact_path(CONTACT, 'c3', hash_size=1, label='via Rpt', is_primary=True)
    db.insert_advertisement(CONTACT, 'Kosu', type=1, lat=52.2, lon=21.0,
                            timestamp=now - 60, snr=5.0)
    region_id = db.create_region('#pl', 'ab' * 16)
    db.set_channel_scope(3, region_id)
    analyzer_id = db.create_analyzer('Mine', 'https://example.invalid/{packetHash}')
    broker_id = db.create_observer_broker('Broker', 'mqtt.invalid', 1883)
    db.add_repeater(REPEATER)
    db.mark_read('chan_0', now - 100)
    db.mark_read(f'dm_pk_{CONTACT}', now - 25)
    db.upsert_channel(4, '#quiet', '4e' * 16)
    db.set_channel_muted(4, True)
    db.set_channel_favorite(0, True)
    db.set_contact_protected(REPEATER, True)
    db.set_name_blocked('Troll', True)
    profile_id = _seed_profile(db)
    db.set_channel_notify(3, False, profile_id)
    return {
        'contact': CONTACT, 'cached': CACHED, 'repeater': REPEATER, 'pending': PENDING,
        'new_key': NEW_KEY, 'msg_id': msg_id, 'own_msg_id': own_msg_id,
        'path_id': path_id, 'region_id': region_id, 'analyzer_id': analyzer_id,
        'broker_id': broker_id, 'profile_id': profile_id, 'now': now,
    }


def _seed_profile(db) -> str:
    from app.notify_profiles import SETTING_KEY
    profile = {'id': 'p1', 'name': 'Mentions', 'match': 'any', 'rules': [{'type': 'mention'}]}
    db.set_setting_json(SETTING_KEY, [profile])
    return profile['id']


SELF_INFO = {
    'adv_type': 1, 'tx_power': 22, 'max_tx_power': 22, 'adv_lat': 52.2, 'adv_lon': 21.0,
    'adv_loc_policy': 0, 'radio_freq': 869.525, 'radio_bw': 250.0, 'radio_sf': 11,
    'radio_cr': 5,
}


def _seed_device(device):
    """What the fake radio holds and answers, beyond the harness defaults."""
    from meshcore.events import Event, EventType
    from tests.fakes import contact
    device.mc.add(contact(CONTACT, 'Kosu'))
    device.mc.add(contact(REPEATER, 'Rpt', type=2))
    device.mc.pending_contacts[PENDING] = contact(PENDING, 'Newbie')
    # Gaps in tests/fakes.py (see the T11 report): the real MeshCore has both.
    device.mc.contacts_dirty = False
    device.mc.wait_for_event = device.dispatcher.wait_for_event
    device.dm._self_info.update(SELF_INFO)
    device.dm._fw_ver_code = 13          # 1.16+: raw resend supported
    cmd = device.commands
    cmd.default('get_path_hash_mode', lambda call: 0)       # the lib returns an int
    # An empty slot, as the firmware answers it (a bare OK is a failed read)
    cmd.default('get_channel', lambda call: Event(EventType.CHANNEL_INFO, {
        'channel_idx': call.args[0], 'channel_name': '', 'channel_secret': bytes(16)}))
    cmd.default('get_bat', Event(EventType.BATTERY, {'level': 4100}))
    cmd.default('get_stats_core', Event(EventType.STATS_CORE, {
        'battery_mv': 4100, 'uptime_secs': 3600, 'errors': 0, 'queue_len': 0}))
    cmd.default('get_stats_radio', Event(EventType.STATS_RADIO, {
        'noise_floor': -110, 'last_rssi': -80, 'last_snr': 10.5,
        'tx_air_secs': 12, 'rx_air_secs': 34}))
    cmd.default('get_stats_packets', Event(EventType.STATS_PACKETS, {
        'recv': 100, 'sent': 50, 'flood_tx': 10, 'direct_tx': 40,
        'flood_rx': 60, 'direct_rx': 40}))


# -- per-case setups (ctx: db, device or None, ids, app, monkeypatch) --------

def _raw_packet(ctx):
    """The own message carries the wire snapshot raw resend needs."""
    ctx.db.update_message_raw_packet(ctx.ids['own_msg_id'], '15' + 'bb' * 16)


#: the library's *_sync requests return None when the repeater never answers
_SILENT_REQUESTS = ('req_status_sync', 'req_telemetry_sync', 'req_basic_sync',
                    'req_regions_sync', 'req_owner_sync', 'req_acl_sync',
                    'req_mma_sync', 'fetch_all_neighbours')

#: text CLI replies of the fake repeater (formats as in test_repeater_cli_replies.py);
#: any other command gets CLI_REPLY
CLI_REPLIES = {
    'region': '*^ F\n pl F\n',
    'region default': ' default scope is <null>',
    'get name': '> Rpt',
    'get guest.password': '> guest',
}
CLI_REPLY = '> OK'


def _binary_answers():
    """Replies of the binary requests, built with the library's own parsers."""
    from meshcore.parsing import lpp_parse, parse_status
    prefix = REPEATER[:12]
    return {
        'req_status_sync': parse_status(bytes(56), pubkey_prefix=prefix),
        # channel 1, voltage (type 116), 3.30 V
        'req_telemetry_sync': lpp_parse(bytes([1, 116, 0x01, 0x4a])),
        'req_basic_sync': {'tag': 'a0000001',
                           'data': (1764000000).to_bytes(4, 'little').hex() + '00'},
        'fetch_all_neighbours': {
            'pubkey_prefix': prefix, 'tag': 'a0000002', 'neighbours_count': 1,
            'results_count': 1,
            'neighbours': [{'pubkey': CONTACT[:8], 'secs_ago': 30, 'snr': 5.25}]},
    }


def _session(ctx, answers):
    """An admin session on the repeater. Text CLI commands are answered at once
    (a silent repeater costs 10-30 s of real time per command); binary
    requests get ``answers`` or time out (None)."""
    from tests.fakes import OK
    if ctx.device is None:
        return
    dm = ctx.device.dm
    dm._repeater_sessions[REPEATER] = {
        'is_admin': True, 'permissions': 3, 'logged_in_at': time.time()}
    for name in _SILENT_REQUESTS:
        reply = answers.get(name)
        ctx.device.commands.default(name, lambda call, reply=reply: reply)

    def send_cmd(call):
        waiter = dm._cli_waiter
        if waiter is not None:
            waiter['reply'] = CLI_REPLIES.get(call.args[1], CLI_REPLY)
            waiter['event'].set()
        return OK
    ctx.device.commands.default('send_cmd', send_cmd)


def _logged_in(ctx):
    _session(ctx, _binary_answers())


def _logged_in_no_answer(ctx):
    _session(ctx, {})


def _login_answered(ctx):
    """The repeater answers the login with LOGIN_SUCCESS."""
    from meshcore.events import Event, EventType
    if ctx.device is not None:
        def answer(wait):
            if wait.event_type == EventType.LOGIN_SUCCESS:
                prefix = wait.attribute_filters.get('pubkey_prefix')
                return Event(EventType.LOGIN_SUCCESS,
                             {'pubkey_prefix': prefix, 'is_admin': True, 'permissions': 3},
                             {'pubkey_prefix': prefix})
        ctx.device.dispatcher.on_wait = answer


def _console_history(ctx):
    ctx.client.post('/api/console/history', json={'command': 'infos'})


def _console_output(ctx):
    ctx.client.post('/api/console/output', json={'text': 'line', 'type': 'response'})


def _backup(ctx):
    ctx.client.post('/api/backup/create')


def _log_entry(ctx):
    import logging
    record = logging.LogRecord('app.contract', logging.WARNING, __file__, 1,
                               'contract-marker', None, None)
    ctx.app.log_handler.emit(record)



# ----------------------------------------------------------------------------
# Cases
# ----------------------------------------------------------------------------

@dataclass
class Case:
    method: str
    rule: str                       # the url_map rule, '/api' included
    path: Optional[str] = None      # concrete path, '{name}' filled from the seed ids
    json: Optional[dict] = None
    query: Optional[dict] = None
    states: Tuple[str, ...] = BOTH
    variant: str = ''
    setup: Optional[Callable] = None    # setup(ctx) before the request
    data: Optional[str] = None          # raw body (sent as application/json)
    bug: Optional[str] = None           # pinned_bug id, every state
    bug_nc: Optional[str] = None        # pinned_bug id, "not connected" only

    def key(self, state):
        suffix = f' #{self.variant}' if self.variant else ''
        return f'{self.method} {self.rule} [{state}]{suffix}'

    def marks(self, state):
        bug = self.bug or (self.bug_nc if state == NC else None)
        return (pytest.mark.pinned_bug(bug),) if bug else ()


def G(rule, path=None, **kw):
    return Case('GET', rule, path, **kw)


def P(rule, path=None, json=None, **kw):
    return Case('POST', rule, path, json=json if json is not None else {}, **kw)


def U(rule, path=None, json=None, **kw):
    return Case('PUT', rule, path, json=json if json is not None else {}, **kw)


def D(rule, path=None, **kw):
    return Case('DELETE', rule, path, **kw)


# pinned_bug ids: audit-<section>-* from docs/v3/audit.md, new-* found by this file (not in the audit)
NC_STATUS = 'audit-3-not-connected-status'    # "not connected" answered 500/400, not 503
BAD_JSON = 'audit-3-malformed-json-500'       # get_json() inside except Exception
RPT_401 = 'audit-3-repeater-401'              # 401 means "not logged into the repeater"
NC_200 = 'new-device-route-200-not-connected'  # device part skipped, still 200 success

CASES = [
    # --- messages -----------------------------------------------------------
    G('/api/messages', query={'channel_idx': 0}),
    G('/api/path-analyzer/messages'),
    G('/api/messages/meta', query={'ids': '{msg_id},{own_msg_id}'}),
    G('/api/messages/<int:msg_id>/meta', '/api/messages/{own_msg_id}/meta'),
    P('/api/messages/<int:msg_id>/resend', '/api/messages/{own_msg_id}/resend',
      setup=_raw_packet, bug_nc=NC_STATUS),
    P('/api/messages', json={'text': 'contract test', 'channel_idx': 0}, bug_nc=NC_STATUS),
    Case('POST', '/api/messages', data='{"text": ', variant='malformed json', bug=BAD_JSON),
    G('/api/messages/updates'),
    P('/api/messages/updates', json={'last_seen': {'0': 1}}),
    G('/api/messages/search', query={'q': 'hello'}),
    G('/api/archives'),
    P('/api/sync'),

    # --- status, device -----------------------------------------------------
    G('/api/status'),
    G('/api/device/info'),
    G('/api/device/config'),
    P('/api/device/config', json={'tx_power': 10}),
    G('/api/device/stats'),
    P('/api/device/reboot'),
    G('/api/device/commands'),
    P('/api/device/command', json={'command': 'advert'}, bug_nc=NC_STATUS),
    G('/api/device/settings'),
    P('/api/device/settings', json={'manual_add_contacts': True}, bug_nc=NC_STATUS),

    # --- channels -----------------------------------------------------------
    G('/api/channels'),
    P('/api/channels', json={'name': 'contract'}, bug_nc=NC_STATUS),
    P('/api/channels/join', json={'name': '#joined', 'index': 5, 'key': '6d' * 16},
      bug_nc=NC_STATUS),
    # D1 (history deleted before the device is asked) is pinned in test_api_defects.py
    D('/api/channels/<int:index>', '/api/channels/3', bug_nc=NC_STATUS),
    G('/api/channels/<int:index>/qr', '/api/channels/3/qr'),
    G('/api/channels/scopes'),
    U('/api/channels/<int:index>/scope', '/api/channels/3/scope', json={'region_id': None}),
    G('/api/channels/muted'),
    P('/api/channels/<int:index>/mute', '/api/channels/3/mute', json={'muted': True}),
    G('/api/channels/favorites'),
    P('/api/channels/<int:index>/favorite', '/api/channels/3/favorite', json={'favorite': True}),
    U('/api/channels/<int:index>/notifications', '/api/channels/3/notifications',
      json={'mode': 'muted'}),

    # --- DMs ----------------------------------------------------------------
    G('/api/dm/conversations'),
    G('/api/dm/messages', query={'conversation_id': 'pk_{contact}'}),
    # not connected: 503 since 319eaac on dev (was pinned audit-3-not-connected-status, 500)
    P('/api/dm/messages', json={'recipient': 'Kosu', 'text': 'contract dm'}),
    Case('POST', '/api/dm/messages', data='{"text": ', variant='malformed json', bug=BAD_JSON),
    G('/api/dm/updates'),
    P('/api/dm/updates', json={'last_seen': {}}),
    G('/api/dm/auto_retry'),
    P('/api/dm/auto_retry', json={'direct_max_retries': 3}),

    # --- contact paths ------------------------------------------------------
    G('/api/contacts/<pubkey>/paths', '/api/contacts/{contact}/paths'),
    P('/api/contacts/<pubkey>/paths', '/api/contacts/{contact}/paths',
      json={'path_hex': 'c3c1', 'hash_size': 1, 'label': 'two hops'}),
    U('/api/contacts/<pubkey>/paths/<int:path_id>', '/api/contacts/{contact}/paths/{path_id}',
      json={'label': 'renamed'}),
    D('/api/contacts/<pubkey>/paths/<int:path_id>', '/api/contacts/{contact}/paths/{path_id}'),
    P('/api/contacts/<pubkey>/paths/reorder', '/api/contacts/{contact}/paths/reorder',
      json={'path_ids': ['{path_id}']}),
    P('/api/contacts/<pubkey>/paths/<int:path_id>/apply',
      '/api/contacts/{contact}/paths/{path_id}/apply'),
    P('/api/contacts/<pubkey>/paths/reset_flood', '/api/contacts/{contact}/paths/reset_flood'),
    P('/api/contacts/<pubkey>/paths/set_direct', '/api/contacts/{contact}/paths/set_direct'),
    P('/api/contacts/<pubkey>/paths/clear', '/api/contacts/{contact}/paths/clear'),
    G('/api/contacts/<pubkey>/no_auto_flood', '/api/contacts/{contact}/no_auto_flood'),
    U('/api/contacts/<pubkey>/no_auto_flood', '/api/contacts/{contact}/no_auto_flood',
      json={'no_auto_flood': True}),

    # --- contacts -----------------------------------------------------------
    G('/api/contacts'),
    G('/api/contacts/cached'),
    G('/api/contacts/detailed'),
    G('/api/contacts/repeaters'),
    G('/api/contacts/protected'),
    G('/api/contacts/blocked-names'),
    G('/api/contacts/blocked-names-list'),
    G('/api/contacts/pending'),
    P('/api/contacts/pending/approve', json={'public_key': '{pending}'}, bug_nc=NC_STATUS),
    P('/api/contacts/pending/reject', json={'public_key': '{pending}'}, bug_nc=NC_STATUS),
    P('/api/contacts/pending/clear'),
    P('/api/contacts/preview-cleanup', json={'types': [1], 'date_field': 'last_advert', 'days': 0},
      bug_nc=NC_200),
    P('/api/contacts/cleanup', json={'types': [1], 'date_field': 'last_advert', 'days': 0},
      bug_nc=NC_200),
    P('/api/contacts/delete', json={'selector': '{contact}'}, bug_nc=NC_STATUS),
    P('/api/contacts/cached/delete', json={'public_key': '{cached}'}),
    P('/api/contacts/manual-add',
      json={'public_key': '{new_key}', 'name': 'Added', 'type': 1, 'target': 'cache'}),
    P('/api/contacts/<public_key>/push-to-device', '/api/contacts/{cached}/push-to-device',
      bug_nc=NC_STATUS),
    P('/api/contacts/<public_key>/move-to-cache', '/api/contacts/{contact}/move-to-cache',
      bug_nc=NC_STATUS),
    P('/api/contacts/<public_key>/protect', '/api/contacts/{contact}/protect',
      json={'protected': True}),
    P('/api/contacts/<public_key>/ignore', '/api/contacts/{contact}/ignore',
      json={'ignored': True}, bug_nc=NC_200),
    P('/api/contacts/<public_key>/block', '/api/contacts/{contact}/block',
      json={'blocked': True}, bug_nc=NC_200),
    P('/api/contacts/block-name', json={'name': 'Spammer', 'blocked': True}),
    G('/api/contacts/cleanup-settings'),
    P('/api/contacts/cleanup-settings',
      json={'enabled': False, 'types': [1], 'date_field': 'last_advert', 'days': 30, 'hour': 3}),
    G('/api/contacts/settings'),
    P('/api/contacts/settings', json={'manual_add_contacts': True,
                                       'suppress_advert_notifications': False,
                                       'auto_ignore_new_adverts': False},
      bug_nc=NC_STATUS),
    # Was pinned_bug new-advertisements-names (500 whenever an advert
    # existed); fixed on dev in 27fd8c4. The UI does not call this route.
    G('/api/advertisements'),

    # --- settings -----------------------------------------------------------
    G('/api/chat/settings'),
    P('/api/chat/settings', json={'quote_max_bytes': 20}),
    G('/api/ui/settings'),
    P('/api/ui/settings', json={'language': 'en'}),
    G('/api/retention-settings'),
    P('/api/retention-settings', json={'enabled': False, 'days': 90, 'hour': 3}),
    G('/api/read_status'),
    P('/api/read_status/mark_read',
      json={'type': 'channel', 'channel_idx': 0, 'timestamp': '{now}'}),
    P('/api/read_status/mark_all_read', json={'channels': {'0': '{now}', '3': '{now}'}}),
    G('/api/notification-profiles'),
    P('/api/notification-profiles',
      json={'name': 'Keywords', 'match': 'any', 'rules': [{'type': 'text', 'value': 'help'}]}),
    U('/api/notification-profiles/<profile_id>', '/api/notification-profiles/{profile_id}',
      json={'name': 'Mentions 2', 'match': 'any', 'rules': [{'type': 'mention'}]}),
    D('/api/notification-profiles/<profile_id>', '/api/notification-profiles/{profile_id}'),

    # --- regions, analyzers -------------------------------------------------
    G('/api/regions'),
    P('/api/regions', json={'name': '#waw'}),
    D('/api/regions/<int:region_id>', '/api/regions/{region_id}'),
    D('/api/regions/default'),
    P('/api/regions/<int:region_id>/default', '/api/regions/{region_id}/default',
      bug_nc=NC_200),
    G('/api/analyzers'),
    P('/api/analyzers', json={'name': 'Other',
                              'url_template': 'https://other.invalid/{packetHash}'}),
    U('/api/analyzers/<int:analyzer_id>', '/api/analyzers/{analyzer_id}',
      json={'name': 'Mine 2'}),
    D('/api/analyzers/<int:analyzer_id>', '/api/analyzers/{analyzer_id}'),
    D('/api/analyzers/default'),
    P('/api/analyzers/<int:analyzer_id>/default', '/api/analyzers/{analyzer_id}/default'),

    # --- observer (reload is stubbed: no MQTT thread) -----------------------
    G('/api/observer/settings'),
    P('/api/observer/settings', json={'enabled': False, 'iata': 'WAW'}),
    G('/api/observer/brokers'),
    P('/api/observer/brokers', json={'name': 'Second', 'host': 'mqtt2.invalid'}),
    U('/api/observer/brokers/<int:broker_id>', '/api/observer/brokers/{broker_id}',
      json={'name': 'Renamed'}),
    D('/api/observer/brokers/<int:broker_id>', '/api/observer/brokers/{broker_id}'),
    G('/api/observer/status'),

    # --- diagnostics, maintenance ------------------------------------------
    G('/api/diagnostics/status'),
    P('/api/diagnostics/stop'),
    G('/api/diagnostics/captures/<capture_id>/download',
      '/api/diagnostics/captures/nope/download', variant='unknown capture'),
    D('/api/diagnostics/captures/<capture_id>', '/api/diagnostics/captures/nope',
      variant='unknown capture'),
    P('/api/diagnostics/upload-settings', json={'url': '', 'token': ''}),
    P('/api/db/vacuum'),
    G('/api/db/vacuum/status'),
    G('/api/db/size'),
    G('/api/backup/list', setup=_backup),
    P('/api/backup/create'),
    G('/api/backup/download', query={'file': 'missing.db'}, variant='missing file'),
    G('/api/logs', query={'search': 'contract-marker'}, setup=_log_entry),
    G('/api/version'),
    G('/api/check-update', variant='github unreachable'),
    G('/api/updater/status', variant='updater unreachable'),
    P('/api/updater/trigger', variant='updater unreachable'),
    P('/api/i18n/reload'),

    # --- console ------------------------------------------------------------
    G('/api/console/history', setup=_console_history),
    P('/api/console/history', json={'command': 'infos'}),
    D('/api/console/history'),
    G('/api/console/output', setup=_console_output),
    P('/api/console/output', json={'text': 'line', 'type': 'response'}),
    D('/api/console/output'),

    # --- My Repeaters ---------------------------------------------------------
    # Without a session every remote call is refused up front (401). With one
    # (_logged_in), binary requests time out and CLI commands get CLI_REPLY.
    G('/api/repeaters'),
    P('/api/repeaters', json={'public_key': '{new_key}'}),
    G('/api/repeaters/<public_key>', '/api/repeaters/{repeater}'),
    G('/api/repeaters/<public_key>', '/api/repeaters/{repeater}', states=(ON,),
      variant='logged in', setup=_logged_in),
    U('/api/repeaters/<public_key>', '/api/repeaters/{repeater}', json={'password': 'pw'}),
    D('/api/repeaters/<public_key>', '/api/repeaters/{repeater}'),
    G('/api/repeaters/<public_key>/session', '/api/repeaters/{repeater}/session'),
    P('/api/repeaters/<public_key>/login', '/api/repeaters/{repeater}/login',
      json={'password': 'pw'}),
    P('/api/repeaters/<public_key>/login', '/api/repeaters/{repeater}/login',
      json={'password': 'pw'}, states=(ON,), variant='answered', setup=_login_answered),
    P('/api/repeaters/<public_key>/logout', '/api/repeaters/{repeater}/logout'),
]
_REMOTE = [
    G('/api/repeaters/<public_key>/status', '/api/repeaters/{repeater}/status'),
    G('/api/repeaters/<public_key>/telemetry', '/api/repeaters/{repeater}/telemetry'),
    P('/api/repeaters/<public_key>/cli', '/api/repeaters/{repeater}/cli', json={'command': 'ver'}),
    G('/api/repeaters/<public_key>/settings', '/api/repeaters/{repeater}/settings',
      query={'section': 'basic'}),
    P('/api/repeaters/<public_key>/settings', '/api/repeaters/{repeater}/settings',
      json={'values': {'name': 'Rpt'}}),
    G('/api/repeaters/<public_key>/regions', '/api/repeaters/{repeater}/regions'),
    P('/api/repeaters/<public_key>/regions', '/api/repeaters/{repeater}/regions',
      json={'action': 'add', 'name': 'pl'}),
    P('/api/repeaters/<public_key>/action', '/api/repeaters/{repeater}/action',
      json={'action': 'flood_advert'}),
    G('/api/repeaters/<public_key>/neighbours', '/api/repeaters/{repeater}/neighbours'),
    P('/api/repeaters/<public_key>/neighbours/remove',
      '/api/repeaters/{repeater}/neighbours/remove', json={'prefix': 'ab'}),
    G('/api/repeaters/<public_key>/clock', '/api/repeaters/{repeater}/clock'),
]
for _case in _REMOTE:
    CASES.append(replace(_case, bug=RPT_401))
    CASES.append(replace(_case, states=(ON,), variant='logged in',
                         setup=_logged_in))
# Binary requests that time out: 500 here, while a CLI timeout is 504
# (their results carry no 'timeout' flag for _repeater_result_status)
for _tail in ('status', 'telemetry', 'neighbours', 'clock'):
    CASES.append(G(f'/api/repeaters/<public_key>/{_tail}', f'/api/repeaters/{{repeater}}/{_tail}',
                   states=(ON,), variant='logged in, no answer', setup=_logged_in_no_answer,
                   bug='new-repeater-timeout-500'))

#: /api rules deliberately without a case, with the reason. Part of the contract.
NOT_PINNED = {
    'POST /api/diagnostics/start': 'starts a capture thread that lives past the request '
                                   '(covered by tests/test_diagnostics.py)',
    'POST /api/diagnostics/captures/<capture_id>/upload': 'outbound HTTP to the Zipline host',
    'POST /api/dm/messages/<int:dm_id>/cancel_retry': 'new in R11 (no 2.x shape to keep); '
                                                      'covered by tests/test_dm_retry_lifecycle.py',
}


# ----------------------------------------------------------------------------
# Machinery
# ----------------------------------------------------------------------------

_PLACEHOLDER = re.compile(r'\{(\w+)\}')


def _fill(value, ids):
    """Replace '{name}' seed placeholders; other braces (URL templates) stay."""
    if isinstance(value, str):
        whole = _PLACEHOLDER.fullmatch(value)
        if whole and whole.group(1) in ids:
            return ids[whole.group(1)]       # whole placeholder: keep the type
        return _PLACEHOLDER.sub(
            lambda m: str(ids[m.group(1)]) if m.group(1) in ids else m.group(0), value)
    if isinstance(value, list):
        return [_fill(v, ids) for v in value]
    if isinstance(value, dict):
        return {k: _fill(v, ids) for k, v in value.items()}
    return value


def _fill_path(path, ids):
    return _fill(path, ids) if path.count('{') else path


class _Offline:
    """requests stand-in: every call fails as if the host were unreachable."""

    def __init__(self, real):
        self._real = real
        self.calls = []

    def _fail(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise self._real.ConnectionError('network disabled in tests')

    get = post = put = delete = request = _fail

    def __getattr__(self, name):
        return getattr(self._real, name)


@pytest.fixture
def offline(monkeypatch):
    import requests
    from app.routes import api
    stub = _Offline(requests)
    monkeypatch.setattr(api, 'requests', stub)
    return stub


@pytest.fixture
def no_side_threads(monkeypatch):
    """No observer reload thread, no 1 s sleep on a wrong demo code."""
    from app.observer import ObserverManager
    from app.routes import api
    monkeypatch.setattr(ObserverManager, 'reload', lambda self: None)

    class _Time:
        def __getattr__(self, name):
            return getattr(time, name)

        @staticmethod
        def sleep(_seconds):
            return None
    monkeypatch.setattr(api, 'time', _Time())
    before = set(threading.enumerate())
    yield
    for thread in threading.enumerate():
        if thread.name == 'vacuum-worker':
            thread.join(timeout=30)
    from app.storage.writer import stop_all
    stop_all()      # database writer threads (R6) are per database, not leaks
    leaked = [t.name for t in threading.enumerate()
              if t not in before and t.is_alive() and t.name != 'test-device-loop']
    assert not leaked, f'threads outlived the test: {leaked}'


@pytest.fixture(scope='module')
def snapshot():
    data = json.loads(SNAPSHOT_FILE.read_text(encoding='utf-8')) if SNAPSHOT_FILE.exists() else {}
    recorded = {}
    yield data, recorded
    if UPDATE and recorded:
        keys = {c.key(s) for c in CASES for s in c.states}
        data = {k: v for k, v in data.items() if k in keys}     # drop orphans
        data.update(recorded)
        SNAPSHOT_FILE.parent.mkdir(exist_ok=True)
        with open(SNAPSHOT_FILE, 'w', encoding='utf-8', newline='\n') as f:
            f.write(json.dumps(dict(sorted(data.items())), indent=1, sort_keys=True) + '\n')


def _params():
    for case in CASES:
        for state in case.states:
            yield pytest.param(case, state, id=case.key(state), marks=case.marks(state))


@pytest.fixture
def contract_ctx(request, make_app, db, monkeypatch, offline, no_side_threads):
    """The app for the state of the parametrized case, seeded; ctx.client is its test client."""
    state = request.node.callspec.params['state']
    # The same build info on the host (git) and in Docker (no git, so
    # '0.0.0+unknown', on which /api/check-update answers before any request).
    from app import version
    monkeypatch.setattr(version, '_resolved', {
        'RELEASE_VERSION': '9.9.9-dev', 'VERSION_STRING': '2026.11.28+abcdef1',
        'DOCKER_TAG': '2026.11.28-abcdef1', 'GIT_BRANCH': 'v3'})
    ids = _seed(db)
    device = None
    if state == ON:
        device = request.getfixturevalue('device')
        _seed_device(device)
        app = make_app(manager=device.dm)
    else:
        app = make_app()
    with signed_in_client(app) as test_client:
        yield SimpleNamespace(client=test_client, app=app, db=db, device=device, ids=ids,
                              monkeypatch=monkeypatch)


@pytest.mark.parametrize('case,state', list(_params()))
def test_contract(case, state, contract_ctx, snapshot):
    ctx = contract_ctx
    if case.setup:
        case.setup(ctx)
    path = _fill_path(case.path or case.rule, ctx.ids)
    kwargs = {}
    if case.query:
        kwargs['query_string'] = _fill(case.query, ctx.ids)
    if case.json is not None:
        kwargs['json'] = _fill(case.json, ctx.ids)
    if case.data is not None:
        kwargs['data'] = case.data
        kwargs['content_type'] = 'application/json'
    response = ctx.client.open(path, method=case.method, **kwargs)
    actual = {'status': response.status_code, 'shape': response_shape(response)}

    data, recorded = snapshot
    key = case.key(state)
    if UPDATE:
        recorded[key] = actual
        return
    assert key in data, f'no snapshot for {key!r}; run with MC_UPDATE_SNAPSHOTS=1'
    assert actual == data[key]


def test_every_api_rule_is_pinned_or_excused(app):
    rules = set()
    for rule in app.url_map.iter_rules():
        # /api/v1 has its own contract (OpenAPI, tests/test_api_v1_*.py).
        if rule.rule.startswith('/api') and not rule.rule.startswith('/api/v1/'):
            for method in rule.methods - {'HEAD', 'OPTIONS'}:
                rules.add(f'{method} {rule.rule}')
    pinned = {f'{c.method} {c.rule}' for c in CASES}
    missing = sorted(rules - pinned - set(NOT_PINNED))
    assert not missing, f'/api rules with neither a contract case nor a NOT_PINNED reason: {missing}'
    stale = sorted((pinned | set(NOT_PINNED)) - rules)
    assert not stale, f'cases or NOT_PINNED entries for rules that no longer exist: {stale}'
    assert not pinned & set(NOT_PINNED), 'a rule is both pinned and excused'


def test_snapshot_has_no_orphans():
    """Every snapshot entry belongs to a case, so a removed case leaves no stale pin."""
    if UPDATE or not SNAPSHOT_FILE.exists():
        pytest.skip('update mode or no snapshot yet')
    data = json.loads(SNAPSHOT_FILE.read_text(encoding='utf-8'))
    keys = {c.key(s) for c in CASES for s in c.states}
    assert sorted(set(data) - keys) == []
