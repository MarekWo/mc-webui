# /api/v1 against the feature baseline: gaps before stage 4

Phase 1 of the work that precedes mc-app. Question asked of every 1.0 row of
[feature-baseline.md](feature-baseline.md): can a client do it **completely**
through `/api/v1`, the sync feed and `/api/v1/ws`?

- Checked at 955a612 (3.0.0-dev), 2026-11-30.
- The tables below describe the state **before** the gaps were closed.

> **Status, 2026-12-01.** Marek chose the recommendation in the last section. Built on `v3`:
> J1 to J9, J11, J12, G1 to G8, and the API of G9 (no screens). J10 is a defect of a 2.x route
> (an item for the last 2.x release; v1 does not have it). Left for later: G10 (console over
> `/ws`), G11 (log over `/ws`), contact cleanup, retention and the other server maintenance
> rows. The contract is [openapi-v1.json](openapi-v1.json); it replaces the sketches here,
> which differ in places (for example: a refused send keeps its `client_id`, block list names
> go in the body, `min_app` is a string).

## How it was checked

| Tag | Meaning |
|---|---|
| **P** | Proved by calling the API: a real HTTP/WebSocket server on the suite's fake radio, or the 3.0 image under gunicorn without a radio (both throwaway containers). A missing route is a 404/405 that was really received |
| **C** | Read in the code, not run |
| **I** | Inferred |

Not checked here: `/api/v1` with the real radio (done for R16 to R18), a phone,
a proxy in front, the 2.x routes' own behaviour beyond the few calls named below.

Status words: **covered**, **partly**, **missing**, **client** (no API needed).
`G…` / `J…` are the gaps listed further down.

## 1. The client journey

| Step | Result | |
|---|---|---|
| Find the server, learn what it is | covered: `GET /server` (public): version, `features`, auth methods | P |
| Server **older** than the app (2.x) | `GET /api/v1/server` on 2.20.2 answers **404 with an HTML body**. The app must treat "404 and not JSON" as "2.x server" (`GET /api/version` confirms it, unauthenticated on both). Documentation only | P |
| Server **newer** than the app | partly: `api_version: 1` and features, but nothing a server can say to an app that is too old (ADR-003 section 5 wants both sides to declare), and features are coarse: a field added to an existing request is silently ignored by an older server → **J4** | P |
| Pair by QR / password | covered: `POST /auth/pair`, `POST /auth/token`; a used code is 401 `invalid_pairing_code` | P |
| First sync | covered: `/sync` without `since` → `resync_required` + head cursor, then the snapshots. `/contacts` is one unpaged, uncompressed body: 3151 contacts on the test radio, about 1.4 MB (estimated from the DTO) → **J6** | P/I |
| Conversations, history | covered: `/conversations`, keyset pages | P |
| Send | partly: the message is sent and returned, errors are typed (503, 504, 502, 409, 404, 400). **Not idempotent**: the same body with the same `client_id` and `Idempotency-Key` sent twice made `cm:1` and `cm:2`, two packets on air. After a **504** nothing is stored although the message may have gone out, so the only thing a client can offer is a blind second send → **J1** | P |
| Delivery state (DM) | partly: `pending → delivered/failed` with `attempt/max_attempts` by `message.updated`. Missing against 2.x: path hash size, ACK SNR/route → **G1** | P |
| Delivery state (channel) | partly: `message.echoes_changed`, then only a **count** → **G1** | P |
| Live notifications | covered: `notify` frames, per-device switches | C (live in R17) |
| Notifications after a gap (Doze, lost network) | **missing**: `notify` is live-only and neither `message.added` nor `Message` says whether it deserves an alert; `attention_count` is a number per conversation. With a profile channel and two missed messages the client sees `unread 2, attention 1` and cannot tell which one, unless it re-implements profile matching, which R17 moved to the server on purpose → **J2** | P |
| Reconnect, resume | covered: replay, `caught_up`, 4008 sends a far-behind client to `/sync` | P |
| Server restarted | covered: the cursor survives (2 events, restart, same answer), tokens survive; operations are forgotten (404, documented) | P |
| Token revoked | covered: socket closed 4001 at once, HTTP 401 `invalid_token` | P |
| Radio swapped | partly: socket closed 4009, old cursor → `resync_required`. But `c:k1155f1870f917786` (Public) exists on **both** radios, `/server.instance` names the server, not the radio, and the resync answer does not say why. A client that resumes after a swap may mix two histories or send a queued message from the wrong radio → **J3** | P |
| Radio disconnected | covered: reads work, sends and operations 503 `not_connected`, `device_status` frames | P |
| Viewer rules | covered for what exists: 403 `forbidden` + `required_role`. A viewer allowed to send moves the owner's read markers (one marker per server, by design) | P |

### Cross-cutting defects found on the way

| # | Defect | |
|---|---|---|
| J5 | **Stale rows behind v1.** Changing TX power or the name through the 2.x route left no event and `/device` kept the old values (the stored row is rewritten only on connect and on a rename reported by the radio; on the fake radio the rename did not reach it either). "Reset path" left no event and `out_path_len` stayed 2. Root: `set_param` ([device.py:228](../../app/services/device.py)), `change_path` ([paths.py:104](../../app/services/paths.py)), `reset_path` ([contacts.py:117](../../app/services/contacts.py)) | P |
| J7 | **Echo counts of old messages are 0.** v1 counts by the stored `pkt_payload` ([read_model.py:26](../../app/storage/radio_db/read_model.py)); 2.x computes it at read time. Same message: v1 `echoes: 0`, 2.x `echo_count: 1`. On the test radio's database 41,916 of 42,792 received messages have no stored payload (of the last day: 0 of 317, so it is the history from before R12) | P |
| J8 | **Events a client cannot use.** Editing or deleting a saved path announces `contact.paths_changed` with the path's row id and no contact; deleting a channel announces `channel.messages_cleared` for `slot:1` instead of the channel id (the 2.x route deletes the row first) | P |
| J9 | A pending contact appears in `/contacts` as `source: "device"`, indistinguishable from one that is on the radio; nothing says it is pending | P |
| J10 | 2.x `PUT /contacts/<key>/paths/<id>` accepts a path that belongs to another contact (the call returned 200). Do not copy into v1 | P |

## 2. Feature baseline, row by row

### Connection and platforms (baseline 1)

| Row | Verdict | |
|---|---|---|
| Platforms | client | |
| Connect to a home server | covered | P |
| Connect screen / server picker | client (+ `/server`) | P |
| Onboarding, pairing by QR | covered | P |
| Works without a connection | covered by the sync design, once J2, J3, J6 are closed | P |
| Sync progress / connection state | partly: connection yes, battery no → G5 | P |

### Channels (baseline 2)

| Row | Verdict | |
|---|---|---|
| Public, private, #hashtag channels | partly: read only; create, join, remove missing (`POST /channels` 405, `DELETE` 405) → G2 | P |
| Share / add by QR or link, with region | missing: no v1 resource serves the key (right for viewers, the owner needs it) → G2 | P |
| List: search, sort, badges, favourites | covered: `/conversations`, `PATCH /channels/{id}` | P |
| Unified Chats tab | covered: `/conversations` holds channels, DMs and rooms | P |
| Bubbles, avatars, dividers | client | |
| Unread divider | covered: `read_ts` | P |
| Mentions, reply, `@` autocomplete | client (names from `/contacts` and loaded messages) | |
| Quote, edit (copy to composer) | client; quote length is a client setting | |
| Hops and hash size under a message | partly: raw `path_len` only (not decoded), no hash size, no region → G1 | P |
| Heard N repeats, list, path, analyzer links | partly: count only; no echoes, no packet hash, no analyzer templates (`analyzer.*` events have no read behind them) → G1 | P |
| Resend the same packet | missing (404) → G1 | P |
| Region scope per channel, default scope | partly: `Channel.region` is read-only; no region registry, no default → G6 | P |
| Region name on received messages | missing → G1 | P |
| Byte counter that accounts for name and scope | partly: the server's limit is 200 bytes of text; the limit that fits on air is not published → G5 (`limits`) | C |
| Clickable links, share cards | client (card formats are text) | |
| Drafts | client | |
| Search in messages | missing (404) → G3 | P |
| Per-channel notifications, profiles | partly: assign yes, profiles read-only (`POST` 405) → G7 | P |
| Block a sender, blocked list | missing; `blocklist.changed` arrives but nothing can be read → G4 | P |
| Retention / archives by date | partly: history pages backwards without limit; no jump to a date → G3 | P |

### DMs and rooms (baseline 3)

| Row | Verdict | |
|---|---|---|
| DM with delivery status | partly: route, hash size, SNR → G1 | P |
| Auto-retry engine | covered to use; its settings are not in v1 → G8 | P |
| Cancel retries | covered: `dm.cancel_retry` | C |
| Banner "both must add each other" | client | |
| Room server chat | covered: `/rooms`, login, posts, authors, sharing, notifications | C (live in R18) |

### Contacts (baseline 4)

| Row | Verdict | |
|---|---|---|
| List, filters, last heard, capacity | partly: list yes; capacity (used / max on the radio) no → G5; unpaged → J6 | P |
| Item menu: details, share, paths, ping, trace, delete, favourite | partly: ping, trace, favourite are operations; delete (405), share, paths (404) missing → G4 | P |
| Favourites | covered: `contact.flags` | C |
| Avatars | client | |
| Contact details incl. path hash size | partly: `out_path_len` only, no path, no hash size → G4 | P |
| Discover list (adverts), approve, ignore | missing: pending contacts live in memory and no `pending_contact` frame reaches `/ws` → G4 | P |
| Auto-add policy | covered: `device.autoadd`, `device.autoadd.set`. Server-side auto-ignore is a setting → G8 | C |
| Device + cache tiers, push / move | partly: `source` readable, moving missing → G4 | P |
| Protect / ignore / block / cleanup | partly: flags readable, no writes, no cleanup → G4 (cleanup can wait) | P |
| Add contact: QR, link, key | missing → G4 | P |
| `meshcore://` deep links | client + G4 | |
| My QR / link, share as zero-hop advert | link: client (name + key + type from `/device`; the type is a constant); zero-hop share of another contact missing → G4 | C |
| Per-contact permissions | covered: `contact.flags` | C |

### Paths and diagnostics (baseline 5)

| Row | Verdict | |
|---|---|---|
| Set / reset path, saved paths, keep path | missing (404); `no_auto_flood` readable → G4 | P |
| Path viewer, copy | missing: no path data in v1 at all → G1, G4 | P |
| Trace | covered: `path.trace` | P (validation) |
| Zero-hop ping | covered: `node.ping` | C |
| Path Analyzer (ours, no 1.0 tag) | missing; needs all echoes of N days → can wait | P |
| External analyzer links (ours) | missing → G1 | P |
| Multi-path routing (ours) | server-side; configuring it → G4 | P |

### Map (baseline 6)

| Row | Verdict | |
|---|---|---|
| Map, clustering, search, phone GPS, bad coordinates | covered / client: positions in `/contacts`, sanitised | P |
| Set own position (picker), share in adverts | missing (`PATCH /device` 405) → G5 | P |

### Own device (baseline 7)

| Row | Verdict | |
|---|---|---|
| Name, key, position | partly: read yes (with a stored row), write no; stale after a change (J5) → G5 | P |
| Radio settings | partly: read yes, write no; presets are a client list → G5 | P |
| Default hash size, default region | missing → G5, G6 | P |
| Battery, storage, counts, model, firmware | missing (`/device/stats` 404) → G5 | P |
| Own telemetry | covered: `device.telemetry` | P (503 path) |
| Telemetry permissions (radio-wide) | missing → G5 | P |
| Send advert, reboot | missing (404) → G5 | P |
| Local command line | partly: `device.cli` (firmware CLI, fw ≥ 1.18); the full console is not there → G10 | P |
| Clock | server does it; labelled clocks need `device.time` → G5 | C |

### Repeaters (baseline 8)

| Row | Verdict | |
|---|---|---|
| All twelve 1.0 rows (login, status, CLI, settings, passwords, regions, neighbours, telemetry, advert/reboot, guest tools...) | missing (`/repeaters` 404). Only `repeater.mma`, `repeater.acl`, `repeater.owner`, `contact.telemetry`, `contact.neighbours` exist → **G9** | P |
| Room server admin | missing; same commands as a repeater → G9 | C |

### Telemetry, notifications, shell (baseline 9, 10)

| Row | Verdict | |
|---|---|---|
| Telemetry of a contact | covered: `contact.telemetry` | C |
| Notification kinds | partly: channel, profile, dm, room. "New contact" and "contacts full" have no frame → G4 | P |
| Grouped per conversation, tap opens it | covered: frame carries conversation + message; missed ones → J2 | P |
| Background delivery | covered by the stream, **J2 decides whether it is dependable** | |
| Delivery while away (ours) | covered | P |
| Theme, languages, desktop keys | client. The server's `language` is not needed by the app | |
| Read state synced (ours) | covered: `read_marker.moved` carries the conversation and the ts | P |

## 3. The gaps

Sizes: **S** up to a day's small commit (≤ 150 lines with tests), **M** (≤ 500),
**L** (more). Every one: OpenAPI + contract cases first, roles table, sync events.

### Journey (the API is unsafe or unreliable without them)

| Gap | Verdict | Size | Contract sketch |
|---|---|---|---|
| **J1** idempotent send | **1.0** | M | `SendRequest.client_id` (1 to 64 chars, unique per radio and caller, kept 7 days in the radio DB). Same id, same text → 200 with the first message and no second packet; other text → 409 `client_id_reused`; still sending → 409 `send_in_progress`. A send whose reply was lost keeps the id as *unknown*: repeating it answers 504 again and does **not** transmit; the user's "send again" uses a new id. Message carries `client_id` for its own caller. Feature `send.client_id` |
| **J2** missed notifications | **1.0** | M | `GET /notifications?since=<cursor>&limit=`: the `notify` bodies of `message.added` events after the cursor, evaluated with the current rules, read messages left out, viewer filter as on the stream, `more` + cursor. Nothing stored. Feature `notify.backlog` |
| **J3** radio identity | **1.0** | S | `radio` (public key, nullable) in `/sync`, `ready`, `resync_required`; `resync_reason`: `no_cursor`, `expired`, `log_changed`, `ahead`. Optional header `X-MC-Radio` on writes: another radio → 409 `radio_changed`, nothing sent |
| **J4** version negotiation | **1.0** | S | `/server`: `api_revision` (integer, grows with each additive change), `min_app` (nullable string), features at field level (`send.client_id`, `repeaters`, ...). Rules written down in the OpenAPI description, incl. "404 and not JSON = 2.x", "ignore unknown fields, enum values and event types" |
| **J5** stale device and path rows | **1.0** (with G4, G5) | S | store SELF_INFO after a successful change; store the path on change/reset/PATH_UPDATE; events follow |
| **J6** paged contacts | **1.0** | S | `GET /contacts?after=<key>&limit=` (default keeps today's answer), `source`, `type` filters |
| **J7** old echo counts | **1.0** | S/M | fill `pkt_payload` of received rows once, in the background and in batches, with the channel keys still known; or compute at read time as 2.x |
| **J8/J9** unusable events, pending | **1.0** (with G2, G4) | S | path events name the contact; `channel.messages_cleared` names the channel; `Contact.pending` |

### Resources

| Gap | Verdict | Size | Contract sketch |
|---|---|---|---|
| **G1** message details | **1.0** | M | `Message` gains `hops`, `hash_size`, `region`, `packet_hash`, `can_resend`; `delivery` gains `hash_size`, `snr`, `route`. `GET /messages/{id}/echoes` → `[{path, hops, hash_size, snr, ts, direction}]` (at most 200). `POST /messages/{id}/resend` (as send; `client_id`). `GET /analyzers` (name, url template; viewer-readable as on 2.x). All computed in a service, not in the route |
| **G2** channels | **1.0** | M | `POST /channels {name, key?, region?}` → 201 (slot chosen by the server; a full radio 409 `no_free_slot`, a known key 409 `channel_exists`, the all-zero key 400), `DELETE /channels/{id}`, `GET /channels/{id}/share` (owner; key + URI, `no-store`), `PATCH` gains `region`. Fixes while moving: a failed slot read counts as free in `channels.create` ([channels.py:36](../../app/services/channels.py)), key length is not validated (read, not run) |
| **G3** search and jump to date | **1.0** | S/M | `GET /search?q=&conversation=&before=&limit=` → messages + snippets, viewer filter and block list in SQL, FTS syntax escaped (400, never 500). `GET /conversations/{id}/messages?at=<ts>`: the page around a time |
| **G4** contacts, paths, blocking | **1.0**, cleanup **can wait** | L | `PATCH /contacts/{key}` {protected, ignored, blocked, no_auto_flood}; `DELETE ?scope=device\|all`; `POST /contacts` {uri} or {public_key, name, type, path?}; operations `contact.push`, `contact.move_to_cache`, `contact.delete` (radio), `contact.share`; `GET /contacts/pending`, `POST .../approve`, `.../reject` (batch), event `contact.pending`, notify reason `contact`; `GET/PUT/DELETE /blocklist/names/{name}`; `GET/POST/PATCH/DELETE /contacts/{key}/paths`, `PUT .../paths/order`; operations `path.set`, `path.reset`; `Contact` gains `path`, `hash_size`, `pending`, `on_device` |
| **G5** own device | **1.0** | M | `GET /device` gains model, firmware, hash size, counts and limits (contacts, channels, text bytes), telemetry modes, location policy; `GET /device/stats` (cached, age given; a refresh is the operation `device.stats`); operations `device.configure {fields}` with a per-field outcome, `device.advert {flood}`, `device.reboot`, `device.time`; events on every change (J5) |
| **G6** regions | **1.0** | S | `GET/POST /regions`, `DELETE /regions/{id}`, `PUT/DELETE /regions/default` (a radio refusal is a `warning`, as today). The service exists |
| **G7** notification profiles | **1.0** | S | `POST /notification-profiles`, `PUT/DELETE /{id}`; read-modify-write under one lock (2.x has none) |
| **G8** settings | **1.0: dm retry, auto-ignore, manual approval.** Retention, cleanup, backup schedule **can wait**. Toasts, quote length, popup times, language: **not for the app** (per client) | S | `GET/PATCH /settings`: typed allow-list, PATCH merges (2.x replaces the blob), one `setting.changed` per group |
| **G9** repeaters and room admin | **API: recommended now. Screens: Marek's decision**, see below | L | `GET/POST/PATCH/DELETE /repeaters[/{key}]` (password write-only, `has_password`); operations, all owner, per-repeater: `repeater.login` (sensitive), `.logout`, `.status`, `.telemetry`, `.neighbours`, `.neighbour_remove`, `.clock`, `.settings.read`, `.settings.write` (sensitive; progress per field), `.regions.read`, `.regions.edit`, `.action` (advert, clock sync, reboot, power off with the typed name), `.cli` (sensitive). The batching is already in `services/repeaters.py`; left in the routes: gates, action table, reply classification (about 500 lines). One request slot serialises all of it |
| **G10** console over `/ws` | **can wait** | M/L | The 2.x console is one 940-line function in `app/main.py` ([main.py:843](../../app/main.py)) that formats text and blocks; it would first have to move to a service. For the app, `device.cli` + operations cover what people do there. Sketch: `{"type":"console","id","line"}` → `console.output` frames, owner only, one command at a time per socket |
| **G11** server log over `/ws` | **can wait** | S | `{"type":"subscribe","topics":["log"]}` (owner), bounded, dropped counter. Useful for support, not for daily use |
| Path Analyzer data, observer, diagnostics, backups, updater, DB maintenance, adverts history | **not for the app 1.0** (web UI stays) | | |

### "API exists" against "screen in the app" (repeaters)

The screens are the expensive part of repeater administration (twelve baseline
rows, a tree editor, long forms) and can move after 1.0 without
touching the API. The API part is mostly wrapping an existing service, and
additive-only v1 means it is cheaper while the area is fresh and no client
depends on it. Without the API, an app released before it needs a server update
to gain the screens.

If the screens move after 1.0, the app can still offer status, telemetry,
neighbours and owner info with what exists plus `repeater.login` and
`repeater.status`.

## 4. Dart client questions

Checked by a subagent in throwaway containers (Dart 3.14, openapi-generator
7.28, swagger_parser 2.4); its scripts were not re-run here. Not tested: Flutter
on a device, TLS, a 202 answer of `POST /operations`.

**A frame in the same packet as the 101 response is not lost.** 8400 connections
(dart:io, web_socket_channel, package:web_socket; one frame, two, half a frame,
a close frame in the 101 segment): 0 lost. The real server behind a proxy that
forces one packet: 400/400 reached `caught_up`. Compression on and off work,
pings are answered (90 s idle), 4001 / 1001 / 1013 are readable. For the app:

- set a client `pingInterval` (a frozen server stayed "open" for 60 s);
- send `X-MC-Token` in the handshake (without it, reconnects in quick succession
  got 1013), so use `IOWebSocketChannel`;
- treat 1002, 1006 and a missing close code as retryable (a 1013 can arrive as
  1002); send `Content-Length` (chunked bodies get 411, in the 2.x error shape).

**The document generates a client that compiles, but not yet a correct one.**
`dart-dio` with json_serializable and `enumUnknownDefaultCase=true` is the best
fit. The plain `dart` generator is unusable: it sends every unset PATCH field as
null, and `{"password": null}` forgets a room's password.

| Gap | Verdict | Size | Change |
|---|---|---|---|
| **J11** OpenAPI precision | **1.0** | S | free-form objects allow null values (a real `operation.finished` event broke the decoding of a whole `/sync` page); `type: object` next to nullable `allOf`; `null` listed in nullable enums; one schema for 200 and 202 of `POST /operations`; plain types instead of single-value enums; response enums documented as open. PATCH: generated clients cannot send an explicit null, so every "clear" also needs a value (`notify_profile: ""`) |
| **J12** v1 error shape for 411 (and the gate's other refusals) | **1.0** | S | `{"error": {code, message}}` on `/api/v1/*` |

Stage 4.2 (2026-12-05), answered in API revision 3: `RepeaterSettingRead.status`
keeps its wire value `value` (renaming it would break v1); the schema adds
`x-enum-varnames` (`hasValue`, `unsupported`, `failed`), which openapi-generator
uses for the constant names, so `--enum-name-mappings value=...` is no longer
needed. Time fields name their unit (unix seconds; only `SyncEvent.ts` is in
milliseconds).

Stage 4.3 (2026-12-06), answered in API revision 4 (feature `dm.sender_prefix`):
an incoming DM stored without a contact (its sender never resolved, or the
contact was deleted since) had `conversation: null` and nothing that named its
sender. It now belongs to a **prefix conversation** `d:<12 hex>` (owners only;
`Conversation.contact` null, `contact_prefix` the prefix) and carries
`Message.sender_prefix`. When the key becomes known (the sender's next DM, a
contact sync, a re-added contact, or a reply the radio can address) the DMs move
to `d:<public key>`: `conversation.relinked` gains `data.moved` (`{from, to}`
pairs), `d:<prefix>` answers 404, the read marker (`dm_pk_<prefix>`) carries
over both ways. Deleting a contact for good emits the opposite move after
`contact.deleted`. A reply goes to the one radio contact with that prefix
(503 while the radio is offline); without one it is 404 `recipient_unknown`,
nothing sent. A `client_id` repeat may use either id. No alerts for these DMs
(as before), viewers see the ids in events only, and the 2.x web UI still does
not list them. A sent DM whose contact was deleted keeps `conversation: null`.

Stage 4.4 (2026-12-07), answered in API revision 5:
- **`ws.notify_settings`**: a notify-mode `caught_up` carries
  `notify_settings: {enabled, sound}` (the paired device's switches, always on
  for other clients), and a `{"type": "notify_settings", ...}` frame follows each
  change while connected, so "no alerts" and "alerts off" differ.
- **`ws.notify_read_markers`**: `resume` with `read_markers: true` (notify mode
  only) adds `{"type": "read", "conversation", "ts", "cursor"}` frames for the
  read markers that move, from the event log in order with the alerts (missed
  ones on resume, then live; each with its notification cursor). Read markers
  are the server's, shared by all clients. Viewers get those of channels and of
  DMs with chat contacts and shared rooms only. Opt-in, because every mark-read
  of the web UI would otherwise wake a phone.
- **`contacts.changed_since`**: `GET /contacts?changed_since=<as_of>` answers
  the contacts whose row changed since then (`lastmod`, set by every write,
  adverts and DMs heard included) and `as_of` for the next call (5 s of overlap:
  a contact may come twice, none is missed). Measured on a copy of the test
  server's database (6243 contacts): the full list is 3.0 MB of JSON (533 kB
  gzip), the contacts changed in an hour 103 (50 kB, 9 kB gzip), in a day 523
  (255 kB); the filter scans the table in under a millisecond. A
  `contacts.heard` digest event was the other design: it would add writes to
  the log and wake every full-stream client for what only the contact list
  needs, so the query won.
- **`contacts.policy`**: `GET`/`PATCH /contacts/policy` (owners) joins manual
  approval, `auto_ignore_new_adverts` and the firmware's auto-add config
  (`auto_add`, null without the radio). `PATCH /settings contacts.*` and the
  operations `device.autoadd(.set)` stay; the resource writes the same stored
  keys and emits the same `setting.changed`.
- `Contact.last_advert` and `PendingContact.last_advert` are documented as the
  node's own clock (may be years off), like `Message.sender_ts`.

## 5. Recommendation

1. **Build J1 to J12, G1 to G8** (one M/L step per area): without them a
   1.0 app has to fall back to 2.x routes for daily use.
2. **Build the G9 API too**, last, and leave the screens for the 1.0 scope
   decision.
3. **Leave G10 and G11** for later; also cleanup, retention and the server
   maintenance rows.

Suggested order: J3 + J4 + J6 + J11 + J12 (contract basics) → J1 → J2 → G1 + J7 → G2 + G6 →
G4 + J5 + J8 + J9 → G5 → G3 → G7 + G8 → G9.
