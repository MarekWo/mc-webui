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
| `mesh.discover` | `type` (`com`, `rep`, `room`, `sensor`, or none) | `{nodes: [...]}` | yes | zero-hop, our tag only, ≤ 30 s |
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
| `device.sync_clock` | – | as above, `outcome`: `set`, `in_sync`, `ahead` | no | forward only: `ahead` (> 30 s) sends nothing and needs a reboot |
| `device.cli` | `command` | `{reply}` (redacted) | no | sensitive: never pushed over the WebSocket |
| `repeater.mma`, `repeater.acl`, `repeater.owner` | `contact` | library data | no | request slot |
| `room.login` | `public_key`, `password`, `save` | role; a warning when a guest-only login was not saved | no | sensitive; password never recorded |
| `contacts.approve` | `public_keys` (1 to 100) | `{outcomes: [{public_key, outcome}]}` | yes | progress per contact; `POST /contacts/pending/approve` |
| `dm.cancel_retry` | `dm_id` | `{dm_id, cancelled}` | no | 404 when no retry runs |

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

## The request slot

The companion keeps one pending request: login, status, path discovery, telemetry and
binary requests clear the previous one. Every request that waits for another node holds
`DeviceManager.request_slot` (the repeater lock). The 2.x routes wait up to 180 s for it;
submitted operations 30 s, then `RadioBusy` (429).

## Behaviour changes (3.0 notes)

- `node_discover rep|room|sensor` now gets replies: the type filter is a bitmask, as the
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
