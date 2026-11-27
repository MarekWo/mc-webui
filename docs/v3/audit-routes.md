# Stage 1 audit, appendix A: route map

Companion to [audit.md](audit.md). Audited commit: `42aecd7` (branch `v3`,
2.20.0-dev). Line numbers refer to that commit.

Every `@api_bp.route` in `app/routes/api.py` (154 routes) is listed. The line
and path of each row were checked mechanically against the decorators (154 of
154 match). The classification columns come from a full read of the file by
two review passes; rows cited in `audit.md` were re-checked by hand, the rest
are a starting point for the stage 3 API design, not a specification.

Columns:

- **v1 resource**: the `/api/v1` resource of ADR-003 the route maps to.
  `operations` = a radio action that should return an operation id;
  `ops/admin` = server administration, owner role only; `web-UI-only` = stays
  a private detail of the web page; `drop` = duplicate, dead or legacy.
- **Radio**: whether the HTTP request thread waits for the radio today.
- **Announced**: how other clients learn of the change today.

All paths are under `/api`. Shorthand in the cells: `dm:` is
`app/device_manager.py` (or the `DeviceManager` instance), `cli:` is
`app/meshcore/cli.py`, `diag:` is `app/diagnostics.py`, followed by a line
number.

| Line | Method | Path | v1 resource | Radio | Announced |
|---|---|---|---|---|---|
| 70 | POST | `/demo/unlock` | ops/admin (session/auth) | no (`time.sleep(1.0)` on bad code, 86) | sets cookie only; nothing |
| 103 | POST | `/demo/lock` | ops/admin (session/auth) | no | cookie only; nothing |
| 520 | GET | `/messages` | messages (`/conversations/{id}/messages`) | no (DB only) | no |
| 657 | GET | `/path-analyzer/messages` | paths (analytics read model) or web-UI-only | no | no |
| 825 | GET | `/messages/meta` | messages (fold into message resource / sync feed) | no | no |
| 878 | GET | `/messages/<int:msg_id>/meta` | drop (superseded by batch) | no | no |
| 899 | POST | `/messages/<int:msg_id>/resend` | operations (`POST /messages/{id}/resend` -> op id) | yes: `dm.resend_channel_message` (dm:2212) -> `execute(mc.commands.send(cmd_frame…))` default 30 s | no DB row change in route; re-arms echo correlation; later… |
| 927 | POST | `/messages` | messages + operations | yes: `cli.send_message` (cli:63) -> `dm.send_channel_message` (dm:2061): `_send_lock` wait + `set_flood_scope… | inserts channel message; `socketio.emit('new_message')` (dm… |
| 995 | GET | `/status` | device (`/device/status`) + session part (demo flags) | no (`cli.check_connection` reads `dm.is_connected` property, cli:317-321) | no |
| 1068 | GET | `/contacts` | drop (covered by contacts list) | no (`cli.get_contacts_list` -> `dm.db.get_contacts()`, cli:118-124) | no |
| 1101 | GET | `/contacts/cached` | contacts (`GET /contacts`, incl. `on_device` flag) | no | no |
| 1264 | POST | `/contacts/preview-cleanup` | contacts (`GET /contacts?filter…` or `POST /contacts/cleanup:preview`) | conditional: `cli.get_contacts_with_last_seen` (cli:170) calls `dm.execute(mc.ensure_contacts(follow=True))`… | no (POST used as a query) |
| 1362 | POST | `/contacts/cleanup` | operations (bulk op -> op id + progress events) | **yes, N times**: per contact `cli.delete_contact(name)` (1461) -> `dm.delete_contact` -> `execute(remove_con… | deletes from device + soft-delete in DB; nothing emitted; m… |
| 1492 | GET | `/device/info` | device | usually no (returns cached `_self_info`, dm:2946-2949); cold: `_read_self_info` -> `send_appstart` 30 s (dm:2… | no |
| 1517 | GET | `/device/config` | device (`/device/config`) | yes: `dm.get_param('path_hash_mode')` -> `execute(get_path_hash_mode)` 5 s (dm:4158); plus cold `get_device_i… | no |
| 1557 | POST | `/device/config` | device (PATCH) + operations | **yes, up to 6 sequential**: `dm.set_param` name (`_rename_device`, `_send_lock` + `set_name` 5 s + `_read_se… | device config; only rename emits `device_name` (dm:390); ot… |
| 1633 | GET | `/device/stats` | device (`/device/stats`) | yes: `dm.get_device_stats` 3 × 5 s (dm:3299,3307,3315) + `dm.get_battery` 5 s (dm:3282) | no |
| 1660 | POST | `/device/reboot` | operations (`/device/reboot`) | yes: `dm.reboot_device` -> `execute(reboot)` 5 s (dm:3967) | device restarts; `device_status` socket events follow from… |
| 1699 | POST | `/device/command` | operations (`POST /device/advert {flood}`) | yes: `cli.advert`/`cli.floodadv` (cli:408-425) -> `dm.send_advert` -> `execute(send_advert)` 30 s default (dm… | transmits; nothing emitted |
| 1758 | GET | `/device/commands` | drop | no | no |
| 1776 | POST | `/sync` | drop | no (`cli.recv_messages` returns constant, cli:55-60) | no |
| 1806 | GET | `/archives` | messages (date index / `?before=` cursor) or web-UI-only | no | no |
| 1848 | POST | `/archive/trigger` | drop (legacy v1) | no | writes file on disk (see B) |
| 1889 | GET | `/channels` | channels | no (`cli.get_channels` reads `dm.db.get_channels()`, cli:330-360) | no |
| 1920 | POST | `/channels` | channels (POST) + operations | **yes, long**: `cli.add_channel` (cli:363) loops slots `1.._max_channels` calling `dm.get_channel_info(idx)`… | device + DB channel; nothing emitted; cache invalidated |
| 2015 | POST | `/channels/join` | channels (POST with key / PUT slot) + operations | yes: `cli.set_channel` (cli:380) -> `dm.set_channel` 30 s default + secret refresh; under `_channel_write_loc… | device + DB; nothing emitted |
| 2139 | DELETE | `/channels/<int:index>` | channels (DELETE) + operations | yes: `cli.remove_channel` -> `dm.remove_channel` -> `execute(set_channel(idx,'',None))` 30 s default (dm:3028) | DB messages deleted + device slot cleared; nothing emitted |
| 2183 | GET | `/channels/<int:index>/qr` | channels (`/channels/{id}/share`; QR render client-side) or web-UI-on… | no (`cli.get_channels` = DB) | no |
| 2293 | GET | `/messages/updates` | conversations (list with unread) + sync feed | no | no |
| 2448 | GET | `/messages/search` | messages (`/messages/search` or `/search`) | no | no |
| 2518 | GET | `/dm/conversations` | conversations | no | no |
| 2584 | GET | `/dm/messages` | messages (`/conversations/{id}/messages`) | no (`cli.check_dm_delivery` is DB, cli:467-477) | no |
| 2740 | POST | `/dm/messages` | messages + operations | yes: `cli.send_dm` (cli:432) -> `dm.send_dm` (dm:2281) -> `execute(send_msg)` 30 s default (dm:2300); retries… | inserts DM row; later `ack`, `dm_delivered_info`, `dm_retry… |
| 2816 | GET | `/dm/auto_retry` | settings (`/settings/dm-retry`) | no | no |
| 2825 | POST | `/dm/auto_retry` | settings | no | DB `app_settings` key `dm_retry_settings`; nothing emitted |
| 2857 | GET | `/contacts/<pubkey>/paths` | paths (`/contacts/{pk}/paths`) | no | no |
| 2870 | POST | `/contacts/<pubkey>/paths` | paths | no | DB; nothing |
| 2931 | PUT | `/contacts/<pubkey>/paths/<int:path_id>` | paths (PATCH) | no | DB; nothing |
| 2993 | DELETE | `/contacts/<pubkey>/paths/<int:path_id>` | paths | no | DB; nothing |
| 3007 | POST | `/contacts/<pubkey>/paths/reorder` | paths (`PUT …/paths/order`) | no | DB; nothing |
| 3026 | POST | `/contacts/<pubkey>/paths/<int:path_id>/apply` | operations (path apply) | yes: `dm.change_path` -> `execute(_change_path_async)` 10 s (dm:3792-3800) | device contact out_path; nothing emitted by route; cache in… |
| 3058 | POST | `/contacts/<pubkey>/paths/reset_flood` | operations (path) | yes: `dm.reset_path` -> `execute(reset_path)` 30 s default (dm:2932-2939) | device; nothing emitted |
| 3076 | POST | `/contacts/<pubkey>/paths/set_direct` | operations (path) | yes: `dm.change_path(pubkey,'')` 10 s | device; nothing emitted |
| 3098 | POST | `/contacts/<pubkey>/paths/clear` | paths (`DELETE /contacts/{pk}/paths`) | no | DB; nothing |
| 3111 | GET | `/contacts/<pubkey>/no_auto_flood` | contacts (field on contact) | no | no |
| 3124 | PUT | `/contacts/<pubkey>/no_auto_flood` | contacts (PATCH field) | no | DB; nothing |
| 3142 | GET | `/contacts/repeaters` | repeaters / contacts `?type=repeater` | no | no |
| 3155 | GET | `/chat/settings` | settings (`/settings/chat`) | no | no |
| 3164 | POST | `/chat/settings` | settings | no | DB key `chat_settings`; nothing |
| 3199 | GET | `/ui/settings` | settings (`/settings/ui`) — web-UI-leaning | no | no |
| 3208 | POST | `/ui/settings` | settings | no | DB key `ui_settings` (merge, 463-464); nothing |
| 3252 | GET | `/dm/updates` | conversations + sync feed | no | no |
| 3361 | GET | `/contacts/detailed` | contacts (`?on_device=true`) | conditional: `get_contacts_detailed_cached` -> `cli.get_contacts_with_last_seen` -> `ensure_contacts` 30 s de… | no (but may sync contacts into DB as a side effect, cli:184) |
| 3469 | POST | `/contacts/delete` | contacts (`DELETE /contacts/{pk}`) + operations | yes: `cli.delete_contact` (cli:234) -> `dm.delete_contact` -> `execute(remove_contact)` 30 s default (dm:2856… | device + DB soft-delete; nothing emitted |
| 3528 | POST | `/contacts/cached/delete` | contacts (`DELETE /contacts/{pk}?purge`) | no | DB; nothing |
| 3559 | POST | `/contacts/manual-add` | contacts (POST) + operations (device target) | yes for `target=device`: `dm.import_contact_uri` (import 10 s + get_contacts 10 s, dm:3877-3879) or `dm.add_c… | device and/or DB; nothing emitted |
| 3659 | POST | `/contacts/<public_key>/push-to-device` | operations (contact -> device) | yes: `dm.push_to_device` -> `add_contact_manual` (30 s + 30 s) | device + DB; nothing emitted |
| 3677 | POST | `/contacts/<public_key>/move-to-cache` | operations (contact -> cache) | yes: `dm.move_to_cache` -> `execute(remove_contact)` 30 s default (dm:2910-2923) | device + DB; nothing emitted |
| 3695 | GET | `/contacts/protected` | contacts (flag on contact) | no | no |
| 3725 | POST | `/contacts/<public_key>/protect` | contacts (PATCH `protected`) | no | DB; nothing |
| 3803 (boundary) | POST | `/contacts/<public_key>/ignore` | contacts (PATCH `ignored`) + operations | yes when ignoring a device contact: `dm.delete_contact` 30 s default (3833) | device + DB; nothing emitted |
| 3850 | POST | `/contacts/<public_key>/block` | contacts (`PATCH contacts/{pk}` blocked) | same as above (`dm:2862`) | DB + device; nothing |
| 3896 | GET | `/contacts/blocked-names` | contacts (filter belongs server-side in sync feed) | no | no |
| 3911 | POST | `/contacts/block-name` | contacts (`blocked-names` sub-resource) | no | DB; nothing |
| 3939 | GET | `/contacts/blocked-names-list` | contacts (`blocked-names`) | no | no |
| 3954 | GET | `/contacts/cleanup-settings` | settings (`settings/contact-cleanup`) | no | no |
| 4002 | POST | `/contacts/cleanup-settings` | settings | no | DB `app_settings.cleanup_settings` + APScheduler job (`sche… |
| 4098 | GET | `/contacts/pending` | contacts (`contacts?state=pending`) | no — `dm.get_pending_contacts` reads `mc.pending_contacts` in memory (`dm:3081-3101`) | no |
| 4190 | POST | `/contacts/pending/approve` | contacts + operations | yes: `dm.approve_contact` → `execute(add_contact)` + `execute(ensure_contacts)` (`dm:3130`, `3136`), 30 s each | device + DB; nothing |
| 4250 | POST | `/contacts/pending/reject` | contacts | no (in-memory pop + DB, `dm:3246-3263`) | memory/DB; nothing |
| 4270 | POST | `/contacts/pending/clear` | contacts | no (`dm:3265-3274`) | memory; nothing |
| 4286 | GET | `/device/settings` | drop (duplicate of 4384) | no — DB only (`cli.py:484-493`) | no |
| 4324 | POST | `/device/settings` | drop (duplicate of 4419) | yes: `execute(set_manual_add_contacts)` default 30 s (`dm:3071`) | device + DB; nothing |
| 4384 | GET | `/contacts/settings` | settings (`settings/contacts`) | no | no |
| 4419 | POST | `/contacts/settings` | settings | yes only if `manual_add_contacts` present (`dm:3071`, 30 s) | device + DB; nothing |
| 4467 | GET | `/regions` | regions | no | no |
| 4483 | POST | `/regions` | regions | no | DB; nothing |
| 4512 | DELETE | `/regions/<int:region_id>` | regions | yes if it was the default: `dm.set_default_flood_scope('', '')` `timeout=5` (`dm:4060`, `4087`) | DB + device; nothing |
| 4548 | GET | `/channels/scopes` | channels (embed `region` in channel) | no | no |
| 4570 | PUT | `/channels/<int:index>/scope` | channels (`PATCH channels/{id}` region_id) | no (reads `dm._max_channels`, a private attribute, 4581) | DB; nothing |
| 4610 | DELETE | `/regions/default` | regions | yes: `set_default_flood_scope` 5 s (`dm:4087`) | DB + device; nothing |
| 4647 | POST | `/regions/<int:region_id>/default` | regions | yes: 5 s (`dm:4087`) | DB + device; nothing |
| 4702 | GET | `/analyzers` | settings (`settings/analyzers`) | no | no |
| 4718 | POST | `/analyzers` | settings | no | DB; nothing |
| 4748 | PUT | `/analyzers/<int:analyzer_id>` | settings | no | DB; nothing |
| 4787 | DELETE | `/analyzers/<int:analyzer_id>` | settings | no | DB; nothing |
| 4805 | DELETE | `/analyzers/default` | settings | no | DB; nothing |
| 4819 | POST | `/analyzers/<int:analyzer_id>/default` | settings | no | DB; nothing |
| 4902 | GET | `/observer/settings` | settings (`settings/observer`) or ops/admin | no | no |
| 4915 | POST | `/observer/settings` | settings / ops/admin | no | DB `app_settings` + `obs.reload()` on a daemon thread (`obs… |
| 4954 | GET | `/observer/brokers` | settings / ops/admin | no | no |
| 4968 | POST | `/observer/brokers` | settings / ops/admin | no | DB + reload; nothing |
| 5001 | PUT | `/observer/brokers/<int:broker_id>` | settings / ops/admin | no | DB + reload; nothing |
| 5032 | DELETE | `/observer/brokers/<int:broker_id>` | settings / ops/admin | no | DB + reload; nothing |
| 5051 | GET | `/observer/status` | ops/admin | no | no |
| 5073 | GET | `/diagnostics/status` | ops/admin | no | no |
| 5097 | POST | `/diagnostics/start` | ops/admin (operations-style) | no (starts thread, `diag:314`) | files + root log level; client polls |
| 5117 | POST | `/diagnostics/stop` | ops/admin | not radio directly, but blocks: `thread.join(timeout=90)` (`diag:333`; comment says it may wait on a device s… | files; client polls |
| 5131 | GET | `/diagnostics/captures/<capture_id>/download` | ops/admin | no | no |
| 5144 | DELETE | `/diagnostics/captures/<capture_id>` | ops/admin | no | file unlink (`diag:234`); nothing |
| 5157 | POST | `/diagnostics/captures/<capture_id>/upload` | ops/admin | not radio; **outbound HTTP up to 180 s** (`diag:600-608`) | DB `diagnostics_uploads`; nothing |
| 5171 | POST | `/diagnostics/upload-settings` | ops/admin | no | DB `diagnostics_upload`; nothing |
| 5193 | GET | `/retention-settings` | settings (`settings/retention`) | no | no |
| 5206 | POST | `/retention-settings` | settings | no | DB + scheduler; nothing |
| 5273 | POST | `/db/vacuum` | ops/admin → model for `operations` | no | DB file; client polls 5308 |
| 5308 | GET | `/db/vacuum/status` | ops/admin (`operations/{id}`) | no | no |
| 5332 | GET | `/db/size` | ops/admin | no | no |
| 5352 | GET | `/read_status` | conversations (read cursor) + channels (prefs); sync feed | no | no |
| 5400 | GET | `/version` | ops/admin (`/api/v1/server` info) | no | no |
| 5432 | GET | `/check-update` | ops/admin | not radio; outbound HTTP 10 s (5483) | no |
| 5575 | GET | `/updater/status` | ops/admin | not radio; outbound up to 3×2 s + 5 s (5567, 5608) | no |
| 5642 | POST | `/updater/trigger` | ops/admin | not radio; outbound 3×2 s + 10 s (5669) | host: rebuilds/restarts app; client polls /version |
| 5699 | POST | `/read_status/mark_read` | conversations (`PUT conversations/{id}/read`) | no | DB; nothing |
| 5791 | POST | `/read_status/mark_all_read` | conversations (bulk) | no | DB; nothing |
| 5813 | GET | `/channels/muted` | drop (in 5352) | no | no |
| 5825 | POST | `/channels/<int:index>/mute` | drop (superseded by 5887) | no | DB; nothing |
| 5850 | GET | `/channels/favorites` | drop (in 5352) | no | no |
| 5862 | POST | `/channels/<int:index>/favorite` | channels (`PATCH channels/{id}`) | no | DB; nothing |
| 5887 | PUT | `/channels/<int:index>/notifications` | channels (`PATCH channels/{id}` notify) | no | DB; nothing |
| 5926 | GET | `/notification-profiles` | settings (`notification-profiles`) | no | no |
| 5950 | POST | `/notification-profiles` | settings | no | DB `app_settings.notification_profiles`; nothing |
| 5976 | PUT | `/notification-profiles/<profile_id>` | settings | no | DB; nothing |
| 6005 | DELETE | `/notification-profiles/<profile_id>` | settings | no | DB (two writes, not one transaction); nothing |
| 6071 | GET | `/console/history` | web-UI-only | no | no |
| 6088 | POST | `/console/history` | web-UI-only | no | file; nothing |
| 6140 | GET | `/advertisements` | contacts (`contacts/{pk}/adverts`) or drop | no | no |
| 6171 | DELETE | `/console/history` | web-UI-only | no | file; nothing |
| 6230 | GET | `/console/output` | web-UI-only | no | no |
| 6240 | POST | `/console/output` | web-UI-only | no | file; nothing |
| 6269 | DELETE | `/console/output` | web-UI-only | no | file; nothing |
| 6285 | GET | `/backup/list` | ops/admin | no | no |
| 6319 | POST | `/backup/create` | ops/admin (operations-style) | no | file; nothing |
| 6342 | GET | `/backup/download` | ops/admin | no | no |
| 6371 | GET | `/logs` | ops/admin | no | no |
| 6443 | GET | `/repeaters` | repeaters | conditional: `get_contacts_detailed_cached` (211-243) → `cli.get_contacts_with_last_seen` → `dm.execute(ensur… | no |
| 6516 | GET | `/repeaters/<public_key>` | repeaters | same conditional | no |
| 6543 | GET | `/repeaters/<public_key>/session` | repeaters (`repeaters/{pk}/session`) | no | no |
| 6552 | POST | `/repeaters/<public_key>/logout` | repeaters (`DELETE …/session`) + operations | yes: RL + `execute(send_logout, timeout=15)` (`dm:3508-3512`) | radio TX + memory; nothing |
| 6599 | GET | `/repeaters/<public_key>/status` | repeaters + operations | yes: REQ (`dm:3585-3601`) | **radio TX on GET**; nothing |
| 6622 | GET | `/repeaters/<public_key>/telemetry` | repeaters + operations | yes: REQ (`dm:3693-3709`) | radio TX on GET; nothing |
| 6645 | POST | `/repeaters/<public_key>/cli` | repeaters + operations | yes: CMDW(45) (`dm:3542`) | remote device; nothing |
| 6720 | GET | `/repeaters/<public_key>/settings` | repeaters + operations | yes: **N × CMDW(30)**, N up to 7 (`advanced`, 6686-6687); (6767) | radio TX on GET; nothing |
| 6789 | POST | `/repeaters/<public_key>/settings` | repeaters + operations | yes: N × CMDW(30) (6836) | remote device; nothing |
| 6962 | GET | `/repeaters/<public_key>/regions` | repeaters (`repeaters/{pk}/regions`) + operations | yes: 2 × CMDW(30) (6980, 6998) | radio TX on GET; nothing |
| 7136 | POST | `/repeaters/<public_key>/regions` | repeaters + operations | yes: 1 × CMDW(30) (7198); `move` 2-3 × (7057, 7075, 7090) | remote device (RAM until `save`); nothing |
| 7261 | POST | `/repeaters/<public_key>/action` | repeaters + operations | yes: CMDW(15) for reboot/poweroff, CMDW(45) otherwise (7294-7297) | remote device; nothing |
| 7313 | GET | `/repeaters/<public_key>/neighbours` | repeaters + operations | yes: REQ (`dm:3711-3727`) | radio TX on GET; nothing |
| 7385 | POST | `/repeaters/<public_key>/neighbours/remove` | repeaters + operations | yes: CMDW(45) (7411) | remote device; nothing |
| 7425 | GET | `/repeaters/<public_key>/clock` | repeaters + operations | yes: REQ (`dm:3657-3673`) | radio TX on GET; nothing |
| 7450 | POST | `/repeaters` | repeaters | no | DB; nothing |
| 7469 | PUT | `/repeaters/<public_key>` | repeaters (`PUT …/credentials`) | no | DB; nothing |
| 7490 | DELETE | `/repeaters/<public_key>` | repeaters | no | DB; nothing |
| 7508 | GET | `/repeaters/<public_key>/password` | drop (or admin-only, never in v1 by default) | no | no |
| 7530 | POST | `/repeaters/<public_key>/login` | repeaters (`POST …/session`) + operations | yes: RL + `execute(timeout=75)` (`dm:3445-3449`); inner wait 15-60 s (`dm:3475`) | radio + memory session + DB; nothing |

## Totals by proposed resource

| v1 resource | Routes |
|---|---|
| settings | 28 |
| ops/admin | 21 |
| contacts | 20 |
| repeaters | 20 |
| drop | 11 |
| operations | 9 |
| channels | 9 |
| messages | 7 |
| paths | 7 |
| conversations | 6 |
| web-UI-only | 6 |
| device | 5 |
| regions | 5 |
| **total** | **154** |

Routes that wait for the radio: 39 always, 6 more in some states (rows whose Radio cell says conditional, "usually no" or "same as above").

## Routes outside `api.py`

| File:line | Method | Path | v1 resource | Note |
|---|---|---|---|---|
| `app/routes/views.py:21` to `:133` | GET | `/`, `/dm`, `/contacts/manage`, `/contacts/add`, `/contacts/pending`, `/contacts/existing`, `/console`, `/path-analyzer`, `/repeaters`, `/repeaters/manage`, `/logs` | web-UI-only | 11 HTML pages; not behind the demo guard (it is registered on `api_bp` only) |
| `app/routes/views.py:139` | GET | `/health` | ops (keep unversioned, unauthenticated) | used by the compose healthcheck |
| `app/routes/views.py:153` | GET | `/health/strict` | ops (keep unversioned) | reads private `DeviceManager` attributes |
| `app/routes/i18n.py:20` | GET | `/i18n/<path:filename>` | web-UI-only | translation catalog as JavaScript |
| `app/routes/i18n.py:51` | POST | `/api/i18n/reload` | ops/admin | on `i18n_bp`, so the demo guard does not cover it |

## Socket.IO surface

| Namespace | Server to client | Client to server |
|---|---|---|
| `/chat` | `new_message`, `echo`, `ack`, `dm_delivered_info`, `dm_retry_status`, `dm_retry_failed`, `pending_contact`, `path_changed`, `device_status`, `device_name`, `observer_status` | none |
| `/console` | `command_response` (to the caller's `sid` only) | `send_command` |
| `/logs` | `log_entry` | none |
