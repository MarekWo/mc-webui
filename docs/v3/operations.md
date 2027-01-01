# Operations (R15)

An **operation** is one call that waits on the mesh: a trace, a telemetry request, a
repeater query, a CLI command. It gets an id at once; its state changes are events.

- Registry: `app/services/operations.py`, in memory (Marek, 2026-11-29). Finished
  operations are kept 1 hour, at most 500. After a server restart an id is unknown
  (404): the client treats the operation as lost.
- States: `running`, `succeeded`, `failed`, `cancelled`.
- Bus topics `operation.started|progress|finished` carry `{id, kind, target, state,
  created_at, finished_at, error, error_type, cancellable}`, never the result or a
  command text.
- The result is read with `registry.result(id)` (`GET /api/v1/operations/<id>`, R16).
  Results are JSON-normalised (bytes as hex); above 64 KB only `{"truncated": true}`
  is kept.
- Submitted operations (the /api/v1 path) leave `operation.finished` in the sync log
  (kind, state, error type, target), so an offline client learns they ended. 2.x routes
  run operations inline and journal nothing.
- Limits: 16 running in total, 4 of one kind (`TooManyOperations`, HTTP 429).
- Cancel: only kinds marked cancellable (they only wait); cancel stops our wait, not the
  firmware. Cancelling a finished operation returns its state unchanged.

## Kinds (`app/services/capabilities.py`)

| Kind | Params | Result | Cancellable | Notes |
|---|---|---|---|---|
| `path.trace` | `path` (`5e,d1`; 1/2/4/8-byte hops) | TRACE_DATA payload (`path`: hops with SNR) | yes | matched by tag |
| `node.ping` | `contact` | `{target, name, hash, snr_there, snr_back, rtt_ms}` | yes | one-hop trace to a direct neighbour; companions answer only with client repeat on |
| `mesh.discover` | `type` (`com`, `rep`, `room`, `sensor`, or none) | `{nodes: [...]}` | yes | zero-hop, our tag only, ends after 12 s without an answer, ≤ 30 s; only repeaters and sensors answer: `com` and `room` are accepted but find nothing ([why](#node-discovery)) |
| `path.discover` | `contact` | PATH_RESPONSE payload | yes | request slot |
| `path.advert` | `contact` | advert path | no | 404 `NoAdvertPath` when no advert was heard since the radio started |
| `contact.telemetry` | `contact` | `{lpp: [...]}` | yes | request slot |
| `contact.neighbours` | `contact` | neighbour table | yes | request slot |
| `device.telemetry` | – | `{lpp: [...]}` | no | local |
| `contact.flags` | `contact`, any of `favourite`, `telemetry_base`, `telemetry_location`, `telemetry_environment`, `remote_cli` | `{flags, old_flags, fields}` | no | stored; `contact.changed` in the sync feed |
| `device.autoadd` | – | `{manual, supported, types{chat,repeater,room,sensor}, overwrite_oldest, hop_limit}` | no | firmware 1.18 |
| `device.autoadd.set` | any of `manual`, `types`, `overwrite_oldest`, `hop_limit` (null = no limit, 0 = direct only, k hops ≤ 63) | as above | no | type bits apply only with manual approval on |
| `device.stats` | – | `{read_at, battery_mv, storage, uptime_secs, errors, queue_len, radio, packets}` | no | also kept for `GET /device/stats` |
| `device.configure` | any of `name`, `lat`, `lon`, `advert_location`, `tx_power`, `radio` `{freq, bw, sf, cr, repeat?}`, `hash_size`, `telemetry` `{base, location, environment}`, `multi_acks` | `{fields: {field: {status, error?}}, name}` | no | see below |
| `device.advert` | `flood` (default false) | `{sent, flood}` | no | transmits |
| `device.reboot` | – | `{rebooting}` | no | the radio does not answer: done means written |
| `device.time` | – | `{radio_time, server_time, offset}` | no | unix seconds; offset: the radio ahead |
| `device.sync_clock` | – | as above, `outcome`: `set`, `in_sync`, `ahead` | no | forward only: `ahead` (> 30 s) sends nothing; a reboot rarely helps ([why](../troubleshooting.md#radio-clock-is-ahead)) |
| `device.cli` | `command` | `{reply}` (redacted) | no | sensitive: never pushed over the WebSocket |
| `repeater.mma`, `repeater.acl`, `repeater.owner` | `contact` | library data | no | request slot; no login checked (`mma`: the last hour) |
| `repeater.login` | `public_key`, `password?` (absent: the saved one; empty: blank), `save?` | `{role, is_admin, permissions, node_time, fw_ver_level, logged_in_at, password_saved, warning}` | no | sensitive; `role` from the ACL byte (`permissions & 3`) since revision 11 |
| `repeater.logout` | `public_key` | `{logged_out}` | no | quick; local: the node keeps the ACL entry |
| `repeater.status` | `public_key` | battery, radio and packet counters (`RepeaterStatusResult`) | yes | login |
| `repeater.telemetry` | `public_key` | `{lpp}` | yes | login |
| `repeater.neighbours` | `public_key` | `{total, fetched, neighbours: [{prefix, name, lat, lon, snr, secs_ago}]}` | yes | login; not rooms |
| `repeater.clock` | `public_key` | `{repeater_time, server_time, offset}` | yes | no login since revision 11 (anonymous 0x03, direct route only; feature `repeater.clock.anonymous`); not rooms |
| `repeater.owner_info` | `public_key` | `{name, owner, firmware_version}` | yes | revision 11, feature `repeater.owner_info`: request 0x07, any login role; not rooms; refused without sending when the login's `fw_ver_level` < 2 |
| `repeater.neighbour_remove` | `public_key`, `prefix` or `all: true` | `{all, outcome, message}` | no | admin, sensitive; not rooms |
| `repeater.settings.read` | `public_key`, `fields` | `{fields: {name: {status, value, error}}}` | between fields | admin, sensitive (`guest.password`) |
| `repeater.settings.write` | `public_key`, `values` | `{fields: {name: {status, error, message}}, saved_password, room_password, warning}` | between fields | admin, sensitive; revision 16 refuses numbers the node would wrap into a byte and an `owner.info` over 119 bytes |
| `repeater.regions.read` | `public_key` | `{entries, truncated, default_known, default_scope}` | yes | admin, sensitive |
| `repeater.regions.edit` | `public_key`, `action`, `name?`, `parent?` | `{action, name, parent, outcome, message, unsaved, flood_restored}` | no | admin, sensitive; revision 16 (feature `repeater.checked_changes`): a move whose answer was lost denies flood again (`radio_timeout`) or fails with `flood_unsure` |
| `repeater.regions.anonymous` | `public_key` | `{regions, repeater_time}` | yes | revision 12, feature `repeater.regions.anonymous`: anonymous 0x01, no login (any role or none); flat list of the regions it forwards flood for (`*` = wildcard), no hierarchy, deny flags or home marker; direct route only, 4 anonymous requests per 3 min for all senders; not rooms |
| `repeater.action` | `public_key`, `action`, `confirm_name?` | `{action, outcome, message}` | no | admin, sensitive |
| `repeater.cli` | `public_key`, `command`, `confirm_name?` | `{reply, elapsed_ms}` | no | admin, sensitive |
| `room.login` | `public_key`, `password`, `save` | role; a warning when a guest-only login was not saved | no | sensitive; password never recorded |
| `contacts.approve` | `public_keys` (1 to 100) | `{outcomes: [{public_key, outcome}]}` | yes | progress per contact; `POST /contacts/pending/approve` |
| `dm.cancel_retry` | `dm_id` | `{dm_id, cancelled}` | no | no retry runs: fails with `LookupError` |

All kinds are owner-only.

An operation fails with `RadioChanged` when the radio is not the one the request saw
(`X-MC-Radio` or not) by the time it runs. The kinds that change the radio
(`device.configure|advert|reboot|sync_clock`, `contacts.approve`) check again right
before each command.

### `device.configure`

- Validated before anything is sent (400): unknown fields, types, ranges (firmware 1.18:
  150 to 2500 MHz, 7 to 500 kHz, SF 5 to 12, CR 5 to 8, TX power -9 to the radio's own
  maximum, names up to 31 bytes), NaN and infinity.
- `status` is `applied` or `failed`; `error`: `radio_rejected`, `radio_timeout`,
  `not_stored` (the radio said OK and kept something else), `not_connected`,
  `radio_changed`, `failed`. What the radio reports afterwards decides, not its reply.
- One failed field stops no other one. When the radio is gone or another one, those left
  fail untried.
- `reboot_required` is reserved: companion firmware 1.18 applies all of these at once,
  the radio parameters too.
- `name` is the name the radio really has now.
- `advert_location`, `telemetry` and `multi_acks` are one command of the radio, which also
  sets manual approval: what is not given is read first and kept. While the radio sends its contacts
  it is not asked (that would stop it): what it last said is used, and a change is not
  read back. Right after a `set` through `device.cli` that is not known: the field fails
  (`radio_timeout`) until the list is over.
- Manual approval (also `device.autoadd.set` and PATCH /settings) is stored on the server
  only when the radio took it. When both the answer and the read-back are lost, the stored
  value stays, and the next SELF_INFO (a connection, any setting read back) decides it.
- `radio` also sets client repeat. `repeat` absent keeps it as it is: that is read first,
  and when the radio does not say, `radio` fails and nothing is sent. `repeat: false` turns
  it off. With client repeat on the firmware takes only its repeat frequencies (1.18: 433,
  869.495 and 918 MHz, unless the build has others) and refuses any other
  (`radio_rejected`): to move such a radio to another frequency, send `repeat: false` along.

### `repeater.*` by `public_key` (G9)

`app/services/repeater_admin.py`; repeaters and room servers (contact types 2 and 3) that
are contacts on the radio.

- **409 before anything starts**: `login_required`, `admin_required`, `password_required`,
  `password_unreadable`, `not_on_device`. The session, the radio and the database the
  request saw are checked again right before every command (also between two fields).
  Failure types: `RadioTimeout`, `RadioRejected`, `RadioBusy` (the slot, after 30 s),
  `LoginRequired`, `AdminRequired`, `RadioChanged`, `NotOnDevice`, `NotConnected`,
  `RepeaterRefused` (the region tree), `Revoked`. Right before every command it is also
  asked whether whoever started the operation still is an owner (device revoked, role
  changed, session ended): `Revoked`, nothing more is sent. One operation of a kind per node at a time (429), a
  2.x request of that kind counts.
- **Sessions** are in memory, shared by 2.x, rooms and v1. They are `stale` after a
  reconnect of the radio, and gone when another radio is connected (2.x too).
- **Silence** is all a node answers to a wrong password, a guest's command or a lost
  packet: `RadioTimeout`. A command may have been carried out all the same.
- **Sensitive** are all kinds that send CLI text: a reply names no command, so a late one
  may be another command's. It can also be taken for the answer of the next command to
  the same node (as in 2.x): only the reply to `password` can be checked (it repeats the
  password, which must be ours), and a reply that comes when nothing waits any more is
  dropped for 120 s after a command that was sent and not answered, instead of being
  stored as a message. That holds for the reply to a console `cmd` to the same node too.
  Possible improvement: the firmware repeats an `XX|` in front of a command in its reply,
  which would tell replies apart. Not used: it could not be tried on a radio, and a full
  region tree behind it may not fit the reply buffer of the node.
- **Saving a password at login**: an answer to a login names no request. While a login with
  another password to that node has gone unanswered in the last 120 s, `save` is not
  honoured (`warning: not_saved`): log in again later. In memory; a restart forgets it.
- **Limits** (firmware 1.18): passwords 15 bytes (longer ones are cut without a word),
  names 31, a whole command 160 (159 with a companion before firmware code 13, or one that
  has not said: its frames would cut the last byte off), no control characters, finite
  numbers. `neighbour_remove` without a prefix needs `all`.
- **`cli`** never sends `region load` (the node reads every later command as a line of the
  list, until a blank one). Commands a node may not come back from need `confirm_name`:
  `poweroff`, `shutdown`, `erase`, `start ota`, `clkreboot`, `tempradio`, `set radio`,
  `set freq`, `set prv.key`, also behind blanks and an `XX|` prefix. The 2.x console and
  routes send anything.
- **`settings.*`**: one round trip per field; the first one waits 30 s for the slot, the
  others up to 180 s. One failed field stops no other one, but the first one that is not
  answered (`radio_timeout`) ends it, because its late reply would be taken for the next
  field's; so does losing the radio, the session or the slot. The rest is `not_tried`
  (status `failed`; with `Revoked` the operation fails and only the progress says so). A cancel ends before the next field and the
  operation *succeeds* with the rest failed as `cancelled`, so what was done is not lost.
  Field errors: `refused`, `empty_reply`, `unexpected_reply`, `radio_timeout`,
  `radio_rejected`, `radio_busy`, `not_connected`, `radio_changed`, `not_on_device`,
  `login_required`, `admin_required`, `not_tried`, `cancelled`, `failed`. `password` (the
  admin password) goes last; the saved passwords follow it: the list's (`saved_password`),
  and a room's own when it is the one in use (`room_password`: the same as the list's, or
  what the session was opened with). When a room's cannot be stored its auto-login is
  switched off (`warning`: `auto_login_off`, or `auto_login_left_on` when that failed too).
- **`regions.edit`** actions: `add`, `remove`, `allow_flood`, `deny_flood`, `set_home`,
  `move`, `set_default`, `clear_default`, `save`. Edits are in the node's memory
  (`unsaved`) until `save`; the default scope is saved at once. `outcome` is `applied` only
  for a reply the firmware gives to that edit; `Unknown command` is `unsupported`, a reply
  nobody knows `failed`, and a `move` sends nothing more after either. The firmware takes the
  beginning of a name for the name.
- **`action`**: `zerohop_advert`, `flood_advert`, `discover_neighbours`, `clock_sync`,
  `reboot`, `poweroff` (`confirm_name`: the name of the contact on the radio). The last
  two are never answered: `sent`.
- **Rooms**: a `repeater.login` is a login for the room's chat too (the same session; a
  guest password makes the chat read-only), and its saved password is used when the list
  has none. `repeater.logout` ends the session but leaves auto-login on, so the room is
  logged in again after the next connect or period: `POST /rooms/{key}/logout` switches
  it off.

## Node discovery

Only repeaters and sensors answer a discovery request (read in firmware 1.19). A companion
only passes such packets to its app and a room server ignores them, so `type` `com` or
`room` always ends with an empty list. The server still accepts both, because published
versions of mc-app send them; clients should offer only `rep` and `sensor`. A repeater with
forwarding off does not answer either.

A node waits a random time before it answers: up to 20 times the airtime of its answer
times its `txdelay`. On a slow preset (SF8, 62.5 kHz) an answer came 9.0 s after the
question, so the wait ends after 12 s without an answer, and after 30 s in any case.

## The request slot

The companion keeps one pending request: login, status, path discovery, telemetry and
binary requests clear the previous one. Every request that waits for another node holds
`DeviceManager.request_slot` (the repeater lock). The 2.x routes wait up to 180 s for it;
submitted operations 30 s, then `RadioBusy` (429).

## Behaviour changes (3.0 notes)

- `node_discover rep|sensor` now gets replies: the type filter is a bitmask, as the
  firmware reads it.
- A trace or path discovery refused by the radio says why instead of timing out.
- `advert_path` with no advert heard says "No advert path to X: no advert from it heard
  since the radio started" instead of printing the firmware error as data.
- Console telemetry and neighbour requests wait for a running repeater request instead of
  corrupting its reply; they accept a key prefix besides the name.
- Changing contact flags updates the stored contact.
- New console command `ping <name>`.
- Settings changed by the 2.x routes or the console are read back once and stored, so
  `GET /api/v1/device` and the sync feed follow them (J5).
