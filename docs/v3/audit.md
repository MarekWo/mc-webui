# Stage 1: backend audit against the v3 target architecture

- **Date:** 2026-11-27
- **Audited commit:** `42aecd7` on branch `v3` (2.20.0-dev). All `file:line`
  references are to that commit and will drift.
- **Scope:** the Python backend under `app/`, plus the parts of `scripts/`,
  the Dockerfile and the compose files that form the server's network surface.
  The web frontend is covered only where it constrains the API.
- **Target:** [ADR-002](adr-002-protocol-core.md) (domain services separable
  from Flask, Socket.IO and the transport), [ADR-003](adr-003-server-api-auth.md)
  (`/api/v1`, sync feed with cursors, plain WebSocket, built-in auth) and
  [ADR-004](adr-004-repository-layout-naming.md).
- **Appendix:** [audit-routes.md](audit-routes.md) maps all 154 API routes to
  `/api/v1` resources.

## How this was done

Six review passes read the code in full (`device_manager.py`, both halves of
`routes/api.py`, `database.py` with the schema, `main.py` with the scripts,
tests with the frontend's realtime usage). The executive summary, the risk
table, the defects in section 10.8 and every statement that carries a
`file:line` reference were then re-read in the source by the author. Counts
and classifications taken from the passes without a line reference (for
example the number of dead routes) are sweep output and are worded as
approximate. Three things were executed, nothing else:

- the test suite, in a throwaway container made from the existing local image
  with the working tree mounted read-only (no rebuild, the app was not
  started);
- a one-line probe of `meshcore` 2.3.17 inside that image, to confirm two
  library behaviours;
- `pytest` on the Windows host, to capture the import failure.

Not verified, and marked where it matters: anything that needs a live radio,
write-rate numbers from a production database, and firmware behaviour.

Size scale used throughout: **S** up to a day, **M** a few days, **L** one to
two weeks, **XL** several weeks, for one developer working with the test net
of stage 2 in place.

---

## 1. Executive summary

### Verdict

The backend is a **mature product on an immature structure**. It does a lot,
it does it carefully in the places that were burned before (echo correlation,
region scopes, demo guard, diagnostics), and its comments explain why. As a
code base it is three files: `routes/api.py` (7,577 lines, 154 routes),
`device_manager.py` (4,331 lines, one class with 116 methods) and
`database.py` (1,822 lines, one class with 114 public methods). There are no
layers between them: routes hold domain logic, the device manager emits UI
events, and the database class is called from every thread.

Measured against the v3 target, the gap is not mainly the size of the files.
It is three things that do not exist at all:

1. **an identity for the caller** (no authentication, no roles, no per-client
   state);
2. **an identity for a change** (no event record, no cursor; realtime is a
   best-effort hint that tells the page to re-read);
3. **an identity for the radio** inside the data (it lives in the database
   file name).

The good news: the code is more separable than its size suggests.
`device_manager.py` imports no Flask, the database class contains all write
SQL (no raw writes elsewhere), SQL is parameterised throughout, there is no
shell use, and the existing tests (426 pass) already build a real
`DeviceManager` with fake collaborators. The refactor is a large, mostly
mechanical job with two hard cores: the DM retry engine and the channel-send
plus echo path.

### Top 10 risks

| # | Risk | Why it matters for v3 | Section |
|---|---|---|---|
| 1 | **No authentication on any entry point**, and a root-privileged updater on `0.0.0.0:5050` with CORS `*` and its token off by default | Remote clients are the point of v3. Today anyone who reaches port 5000 controls the radio, and any web page open in a browser on the LAN can trigger a rebuild | 5 |
| 2 | **No event model.** 23 inline `socketio.emit` calls in `device_manager.py`, zero in `routes/api.py`; most mutations are announced to nobody | The sync feed and the WebSocket of ADR-003 have nothing to stand on. This is new construction, not a refactor | 4 |
| 3 | **HTTP requests block on the radio.** About 45 routes wait for the device (39 always, 6 in some states); repeater routes can wait 180 s for a lock and then up to 120 s for the reply | ADR-003 says no request blocks on the radio. A mobile client on a poor link cannot hold requests open for minutes | 3 |
| 4 | **The DM retry engine is memory-only, has no cancel, no `finally`, three delivery-confirmation paths, and no test** | It is the product's signature feature and the hardest thing to move. A restart leaves in-flight DMs pending for ever | 2, 9 |
| 5 | **Command failures are treated as success.** `meshcore` returns an `ERROR` event instead of raising; the scope-set and channel-send calls do not check it | A message can go out under the previous channel's region and be stored as sent. Any service layer built on these calls inherits the lie | 10 |
| 6 | **Synchronous SQLite on the asyncio loop**, one new connection per call, busy timeout 10 s | Every received frame does DB work on the thread that services the radio. An event log adds a write to each of those paths | 10 |
| 7 | **Radio identity is a file name.** No table has an owner column; a radio swap can rename the old history under the new key | Blocks merging a pocket radio's history (ADR-002) and means auth state cannot live in the per-radio file | 8 |
| 8 | **Schema migrations are ad hoc** (`PRAGMA table_info` + `ALTER TABLE` on every start; `schema_version` is written and never read) | v3 needs an event log, auth tables, owner keys and per-client state: more schema change than the project has made so far | 10 |
| 9 | **The safety net has holes exactly where the refactor will cut**: no route test, no retry test, no CI, tests not runnable on the host, no test mode for `create_app()` | Stage 3 without stage 2 would be a rewrite by faith | 9 |
| 10 | **Production runs on the Werkzeug development server** (`allow_unsafe_werkzeug=True`), on Flask 3.0.0 / Werkzeug 3.0.1 pins from 2023, with no shutdown handling | The plain WebSocket of ADR-003 has to be served by something. That choice (stay on threads, or move to ASGI) shapes the whole refactor | 10 |

Separately from the architecture, the audit found a handful of **live defects
that lose data or mislead the user** today (section 10.8). They are small and
should be fixed on `dev` rather than wait for v3.

---

## 2. Criterion 1: service extraction

### What exists

`DeviceManager` (`app/device_manager.py:303`) is one class holding the
connection, the asyncio loop, all event handlers and every domain operation.
It has no Flask import. Its upward dependencies are:

- `self.socketio`, used at 23 call sites (first at `device_manager.py:390`,
  last at `:2829`) with 10 event names and no single choke point;
- `self.db`, called directly from every handler;
- a reverse import of the route module to invalidate a cache:
  `from app.routes.api import invalidate_contacts_cache`
  (`device_manager.py:1331`, `:2358`, `:3916`);
- `runtime_config`, written when the device name changes
  (`device_manager.py:385-387`).

`routes/api.py` holds the other half of the domain logic. Examples:
`compute_pkt_payload` (`api.py:141`, a second implementation of
`_compute_pkt_payload` at `device_manager.py:78`), message region resolution
(`api.py:772`), message meta building (`api.py:794`), the contact cleanup
filter, channel slot allocation, the repeater region-tree parser and safe move
(around `api.py:6898-7133`), the repeater settings batch with firmware reply
classification (around `api.py:6758-6854`) and the GitHub update comparison.

`app/meshcore/cli.py` (521 lines) is not a protocol module. It is a
compatibility shim from the v1 bridge era that turns `DeviceManager` results
into `(success, message)` tuples for the routes. `app/meshcore/parser.py`
(670 lines) is the v1 `.msgs` file reader, still called 11 times from
`api.py` in `else` branches of `if db:`.

### Candidate services and how cleanly they cut

| Service | Where it is today | Shared state | Cut | Size |
|---|---|---|---|---|
| Connection and lifecycle | `device_manager.py:399-874`, reconnect and liveness around `:1840-2055` | `_loop`, `_thread`, `mc`, `_connected`, `_reconnect_lock`, `_intentional_disconnect` | Must come first; everything else depends on `execute()` | M |
| Clock sync | around `device_manager.py:1950-2010` | `_clock_sync_task` | Clean | S |
| Regions and flood scope | `device_manager.py:4035-4100`, `app/meshcore/regions.py` | `_send_lock` (shared with channel send) | Clean apart from the lock | S |
| Device settings, stats, telemetry | `get_battery` `:3279`, `get_device_stats` `:3291`, `set_param` (around `:4200`) | `_consecutive_stats_failures` | Clean | S |
| Repeater administration | `:3412-3760`, plus the route-side logic above | `_repeater_lock`, `_repeater_sessions`, `_cli_waiter` | Nearly clean; one hook in the DM receive handler routes CLI replies | M (L with the route logic) |
| Contacts, pending, cache | handlers `_on_new_contact`, `_on_advertisement`; `_sync_contacts_to_db` `:790-825`; `app/contacts_cache.py` | writes into `mc.contacts` and `mc.pending_contacts`; the 60 s cache in `api.py` | Entangled with the library's own dicts and with the route cache | M |
| Paths | `_on_path_update` (around `:1300-1420`), path apply and rotation | shares retry state (a path update can confirm a DM) | Entangled with DM retry | M |
| Channel messaging + echo correlation | send `:2061-2175`, resend `:2212`, `_on_rx_log_data` `:1431`, `_process_echo` `:1575` | `_pending_echoes`, `_echo_lock`, `_send_lock`, `_channel_secrets`, `_path_hash_mode` | Inseparable from each other: sending builds the echo candidates | L |
| DM send + retry engine | send `:2250-2345`, `_dm_retry_task` `:2513-2786`, `_confirm_delivery` (around `:2790-2835`), `_on_ack` | `_pending_acks`, `_retry_tasks`, `_retry_context` (`:334-336`), the contact's device path | Worst. See below | XL |
| Observer feed | `app/observer.py` (599 lines, already its own class) | hooked from `_on_rx_log_data` | Already separate | S |
| Diagnostics capture | `app/diagnostics.py` (655 lines, own class) | root logger level | Already separate | S |

### What they share (the real coupling)

- **The loop bridge.** `execute()` (`device_manager.py:827-835`) runs a
  coroutine on the loop from a Flask thread and blocks on
  `future.result(timeout)`. On timeout the coroutine is not cancelled; it
  keeps running on the loop. Every service will need this bridge, so it must
  become one well-defined object with one place that turns `ERROR` events and
  timeouts into failures.
- **Five `threading` locks** (`_echo_lock` `:332`, `_send_lock` `:333`,
  `_repeater_lock` `:349`, `_reconnect_lock` `:356`, and `_channel_write_lock`
  in the route module at `api.py:119`). `_echo_lock` is taken on the loop
  thread in the hot path.
- **Unlocked dicts mutated from two threads.** `_pending_acks` and
  `_retry_tasks` are written from the Flask thread in `send_dm`
  (`device_manager.py:2329`, `:2339`) and from the loop in the retry task and
  handlers.
- **The library's own state.** Contact code writes into `mc.contacts` and
  `mc.pending_contacts` directly, so a contacts service is coupled to
  `meshcore` internals.
- **The event sink.** All 23 emits must go through one interface before any
  service can be moved, otherwise each moved service drags `socketio` along.

### The DM retry engine

- State is three in-memory dicts plus coroutine locals
  (`device_manager.py:334-336`). The database holds only the final
  `delivery_status`. There is no startup sweep, so a DM that was retrying when
  the container stopped stays "pending" permanently.
- `_dm_retry_task` (`device_manager.py:2513`) has no `try/finally`. The
  path restore and the cleanup run only on the normal exit paths
  (`:2771`, `:2779-2780`), so a cancellation or an exception (for example
  `self.mc` being `None` during a reconnect) skips them and leaves the
  contact on a rotated path.
- Delivery is confirmed in three places that race for the same ACK: the
  `_on_ack` handler (`device_manager.py:1116-1194`, stores the ack row, emits
  and cancels the retry task), `_on_path_update` (cancels the task itself,
  `device_manager.py:1386-1393`), and `_confirm_delivery`, called from inside
  the retry task (`device_manager.py:2408`, `:2643`). Only the last writes
  `delivery_status = 'delivered'` (`device_manager.py:2811`); when one of the
  handlers wins, the column is left as it was and delivery is visible only
  through the `acks` row.
- After exhaustion the task writes `'failed'` (`device_manager.py:2775`) and
  keeps the ack codes registered for a grace period
  (`device_manager.py:2779-2785`). A late ACK in that window is stored and
  emitted by `_on_ack`, but nothing rewrites the `'failed'` status, so the
  database then holds both "failed" and an ack for the same DM.
- There is no cancel entry point anywhere (baseline item "cancel of a running
  DM retry").
- No test covers any of this.

### What blocks the target

Nothing blocks extraction in principle. What makes it expensive is the order:
the event sink and the loop bridge must be isolated first, and the two
entangled cores (channel + echo, DM + retry) must be characterised by tests
before they are touched.

### Size: **XL** overall

Suggested order is in the backlog (section 12).

---

## 3. Criterion 2: API readiness

### What exists

- 154 routes on `api_bp` (`/api`), 13 on `views_bp` (11 HTML pages and two
  health endpoints), 2 on `i18n_bp`. Unversioned, no schema, shaped by the
  page that needed them. The full map is in
  [audit-routes.md](audit-routes.md).
- Proposed mapping of the 154 API routes: settings 28, ops/admin 21,
  contacts 20, repeaters 20, drop 11, pure operations 9, channels 9,
  messages 7, paths 7, conversations 6, web-UI-only 6, device 5, regions 5.

### Routes that block on the radio

39 routes always hold the request thread while waiting for the device, and 6
more do so in some states (for example when the contact list is stale); see
the Radio column of the appendix. The pattern is always
`DeviceManager.execute()`, default timeout 30 s
(`device_manager.py:827`).

| Group | Worst case today | Evidence |
|---|---|---|
| Channel send | send lock, 5 s scope set, optional reconnect, then the send itself | `device_manager.py:2085-2099` |
| DM send | one device round trip, then the retry runs in the background (already operation-like, but its progress is only on Socket.IO) | `device_manager.py:2310-2342` |
| Contact cleanup | one device call per contact, sequentially, in one request | `api.py:1459-1461` |
| Device config | up to six sequential commands, not atomic | `api.py:1575-1585` |
| Repeater admin (17 routes) | up to 180 s waiting for the single repeater lock, then the request timeout | `device_manager.py:3421-3424` |
| Repeater reads over GET | status, telemetry, settings, regions, neighbours and clock transmit on the radio from a GET | `api.py:6599` and following |

All of these become `POST /api/v1/operations`-style calls that return an id,
with progress and result as events. The DM send is the closest to that shape
already.

### What else blocks the target

- **No DTO layer.** Rows are shaped inline in each route; the same message is
  mapped in several places. Message DTOs carry a server-local `datetime`
  string next to the epoch.
- **Three response conventions** (`{'success': …}`, bare dicts for several
  settings GETs, per-field result maps), and inconsistent status codes: "not
  connected" is 503, 500 or 400 depending on the route; malformed JSON is 500
  nearly everywhere because `get_json()` sits inside `except Exception`;
  errors are free text, often `str(e)`. HTTP status is picked by
  substring-matching the error text in at least two places (`api.py:915-921`).
- **401/403 are already used** for "not logged into the remote repeater".
  They will collide with real API auth and must change meaning.
- **Identifiers are not stable.** Channels are addressed by device slot index
  (`/channels/<int:index>`); a slot is reused after a delete. Contact cleanup
  deletes by display name (`api.py:1459-1461`). Conversations are addressed by
  three different key styles (section 7). The v1 API needs stable ids for all
  three.
- **Pagination is by offset and timestamp**, not by cursor.
- **Unread state is computed from a client-supplied `last_seen`** in the query
  string for channels, while read markers are stored server-wide (section 7).
- **Dead and duplicate routes.** About 25 routes are unreferenced by the web
  UI or duplicate another (appendix, "drop" rows and the "dead in UI" notes).
  The Android wrapper only wraps the web page, so these have no other known
  consumer; confirm before removal.

### Size: **XL** (design **M**, implementation **XL**)

The existing routes are not worth versioning in place. The cheaper path is the
one ADR-003 already describes: build `/api/v1` on the extracted services and
retire `/api/*` route by route.

---

## 4. Criterion 3: event model

### How state changes are announced today

| Change | Announced by | Carries data? |
|---|---|---|
| Channel message received / sent | `new_message` (`device_manager.py:980`, `:2172`) | yes |
| DM received | `new_message` (`device_manager.py:1088`) | yes, but the DM page uses it only as a signal to re-read |
| Echo (heard repeat) | `echo` (`device_manager.py:1692`) | used as an invalidation signal |
| DM ack / delivery | `ack` (three sites with different payloads: `:1154`, `:1355`, `:2821`), `dm_delivered_info`, `dm_retry_status` (`:2419`), `dm_retry_failed` (`:2430`) | yes |
| Pending contact | `pending_contact` (`:1287`, `:1811`) | signal |
| Path changed | `path_changed` (`:1338`) | signal |
| Device connected / renamed | `device_status`, `device_name` | yes |
| Observer state | `observer_status` (`observer.py:545`) | yes |
| Log line | `log_entry` on `/logs` (`log_handler.py:43`) | yes |
| **Everything done through an HTTP route** | **nothing** (`routes/api.py` contains no emit at all) | n/a |

So these are silent today: channel create, join, delete, mute, favourite;
contact add, delete, move, ignore, block, protect; path edits made by the
user; read markers; every setting; notification profiles; repeater list
changes; retention and cleanup deletions. Another tab or client learns of
them by re-fetching, on a 60 s poll (`app/static/js/app.js:834`,
`app/static/js/dm.js:1658`) or on reconnect.

All emits are namespace-wide broadcasts with no rooms (except
`command_response`, sent to one `sid`). Nothing is replayed after a
disconnect. There is no sequence number on anything.

`docs/architecture.md:526-545` documents event names that the code does not
emit (`new_channel_message`, `new_dm_message`, `message_echo`, `dm_ack`,
`log_line`), and `console_status` is documented and listened for
(`app/static/js/console.js:78`) but never emitted.

### Can each change get a cursor?

Yes, with one structural advantage and three complications.

- **Advantage:** every write goes through a `Database` method (about 55
  writing methods); there is no raw write SQL in routes or in the device
  manager. An event can be appended in the same transaction as the change
  (`_connect()` already wraps one transaction per call,
  `database.py:152-164`).
- **Complication 1, in-place updates.** Only `acks`, `echoes`, `paths` and
  `advertisements` are append-only. Messages are updated after insert
  (`pkt_payload`, delivery status and info, `raw_packet`), and no message
  table has an `updated_at`. The event log must therefore carry update events,
  not just inserts; a cursor over row ids is not enough.
- **Complication 2, noisy upserts.** `upsert_contact` rewrites `last_seen` on
  every advert. A "contact changed" event needs change detection, or the feed
  floods.
- **Complication 3, bulk deletes and cascades.** Retention and cleanup delete
  in bulk, and `ON DELETE SET NULL` / `CASCADE` change rows that no code path
  names. These need a "pruned before T" style event or tombstones.

### What an event log table would cost in writes

Qualitative first; measured numbers follow below.

| Source | Rate | Today's writes | With event log |
|---|---|---|---|
| Heard GRP_TXT repeat (`_on_rx_log_data`) | highest; one per repeated frame heard, so several per channel message on a busy mesh | 1 insert + 1 emit | +1 insert in the same transaction |
| Advert | steady background | 2 writes | +1, or 0 if only real changes are logged |
| Channel message / DM | low | 1 to 3 writes | +1 to +3 |
| User actions | negligible | 1 | +1 |

Roughly a doubling of row writes on the hot path, all on the asyncio loop
thread unless section 10.1 is addressed first. In WAL mode with one writer
this is affordable for a home server. Two design choices keep it cheap:
append the event in the same transaction as the change, and consider not
logging raw echoes individually (an "echo count changed for message X" event,
coalesced, serves the client equally well). Retention must be bounded
(ADR-003 already says so). A single query on the production box would turn
this into numbers and is worth doing at the start of stage 3.

### Measured on the test server (2026-11-27)

Read-only query on the test server's database (`mc_9cebbd27.db`, 68 MB),
complete days only, last 14 days:

| Table | Rows in total | Per day, average | Per day, maximum |
|---|---|---|---|
| `echoes` | 111,147 (kept since 2026-10-28) | 3,659 | 5,063 |
| `channel_messages` | 66,086 (since 2026-08-29) | 659 | 845 |
| `advertisements` | 2,207 | 30 | 37 |
| `direct_messages` | 36 | 3 | 9 |
| `paths` | 33 | 2 | 6 |
| `acks` | 4 | 1 | 2 |

The busiest single hour held 514 echoes, about one every seven seconds. There
are about 5.5 echoes per channel message.

What this means for the event log:

- Logging every change individually, echoes included, is about 4,400 events a
  day, or 1.6 million a year. That is trivial for SQLite; the write cost is
  not a design constraint.
- Echoes are 84% of all events. Coalescing them (one "echoes changed for
  message X" event) would cut the feed to about 700 events a day. That matters
  for what a phone downloads after a week offline (about 31,000 events
  uncoalesced against about 5,000), not for the server.
- With a 30-day retention window the log holds about 130,000 rows.
- Not measured: in-place updates of `contacts.last_seen`, which leave no row
  to count. The contact table has 6,038 rows; the change-detection point above
  still stands.

### Size: **L** for the log and feed, **XL** including moving every mutation onto it

---

## 5. Criterion 4: auth surface

### Entry points

| Entry point | Bind | Auth today | An unauthenticated peer can |
|---|---|---|---|
| HTTP `/api/*` (154 routes) | `0.0.0.0:5000` by default (`docker-compose.yml:10`) | none; demo guard only when `MC_DEMO` is on (`api.py:50`) | everything: send as the owner, reboot the radio, read all history, download the database |
| HTML pages, `/health`, `/health/strict` | same | none, and outside the demo guard (it is registered on `api_bp` only) | read |
| `POST /api/i18n/reload` | same | none, on `i18n_bp`, so outside the demo guard too (`i18n.py:51`) | drop caches |
| Socket.IO `/chat` | same | none; `cors_allowed_origins="*"` (`main.py:277`); connect handler only logs (`main.py:415`) | receive every message including DMs as they arrive |
| Socket.IO `/console` | same | none (demo guard filters commands by first word) | run any console command, including `reboot`, `set`, `cli`, `login` |
| Socket.IO `/logs` | same | demo-unlock check only (around `main.py:506-516`) | read the server log at DEBUG |
| `/static/*` | same | none | fine |
| Updater (host systemd service, runs as root) | `0.0.0.0:5050` (`scripts/updater/updater.py:36-37`) | `UPDATER_TOKEN`, empty by default (`updater.py:42`, `:97`); CORS `*` (`updater.py:91`); the server never sends a token (`api.py:5669`) | trigger `update.sh` / `update-image.sh` as root. Because of CORS `*`, any web page open in a browser on the LAN can do it |
| Watchdog status | `0.0.0.0:5051` (`scripts/watchdog/watchdog.py:646`) | none | read status and history |
| Nginx Proxy Manager (optional profile) | 80, 443, 81 | its own | n/a |

### Other facts

- **`SECRET_KEY`** is the constant `'mc-webui-secret-key-change-in-production'`
  (`main.py:235`). It is effectively unused today: no Flask session exists.
  The demo unlock cookie is an HMAC of the unlock code, not of this key.
- **No CSRF protection**, and body-less state-changing POSTs exist
  (`/device/reboot`, `/updater/trigger`).
- **Demo guard** (`app/demo_guard.py`): default-deny for writes with a small
  allowlist, default-allow for reads with a five-entry denylist
  (`demo_guard.py:71-77`), a 13-word console allowlist
  (`demo_guard.py:83-87`). It misses, while locked: the HTML pages, the
  `/chat` stream (DMs included), channel keys returned by `GET /api/channels`
  and the QR route, console history, and the six repeater GETs that transmit
  on the radio using the owner's server-wide session
  (`device_manager.py:350`). It is one predicate with five call sites, so
  replacing it by a role check is easy; the work is making reads
  default-deny and giving sockets a per-connection role.
- **Secrets at rest, plain text:** repeater admin passwords
  (`app/schema.sql:232`), MQTT broker passwords (`app/schema.sql:77`),
  channel secrets (`app/schema.sql:42`), the diagnostics upload token (in
  `app_settings`). All of it is inside every backup, and backups are
  downloadable (`api.py:6342`).
- **Secrets returned in clear:** `GET /api/repeaters/<pk>/password`
  (`api.py:7527`), repeater guest password through the settings GET, channel
  keys.
- **Secrets in logs:** the console logs every command line whole
  (`main.py:468`), so `login <name> <password>` reaches the log ring buffer,
  the `/logs` stream, the persisted console history file and any diagnostics
  capture.
- **Outbound:** the diagnostics upload URL is user-set and only checked for an
  `http(s)://` prefix (`diagnostics.py:569`), which is a server-side request
  forgery path for whoever can write settings. MQTT connects to arbitrary
  hosts by design.
- **Good news:** no `shell=True`, the only `subprocess` in `app/` is `git` in
  `version.py`; SQL is parameterised; the three `send_file` uses reject path
  separators (the backup one lacks a suffix check, `api.py:6350`).

### What blocks the target

Nothing is in the way; there is simply no layer to extend. Building ADR-003
needs: an auth store that is **not** in the per-radio database (section 8),
one global `before_request` covering all blueprints, connect-time checks and
rooms for sockets, CSRF for the cookie path, the updater behind the server's
own auth instead of its own open port, and redaction of secrets in logs and
API responses.

### Size: **L** for the auth layer itself, **M** more for the secrets and updater pass

---

## 6. Criterion 5: console-only capabilities

The console router is `main.py:561-1482`, one function with about 50
commands, each formatting text for a terminal. `DeviceManager` already has a
method behind most of them; what is missing is a structured route and a
structured result.

| Capability (baseline need) | Console | `DeviceManager` method | HTTP route | Gap |
|---|---|---|---|---|
| Trace path | `trace` (`main.py:740`) | `send_trace` (`device_manager.py:3371`) | none | operation + result event; **S-M** |
| Zero-hop ping | none | none | none | new; **M** (protocol check needed) |
| Telemetry of a contact | `telemetry` (`main.py:709`) | `request_telemetry` (`:3329`), not under the repeater lock | repeaters only | operation for any contact; **S** |
| Own telemetry | `self_telemetry` (`main.py:1300`) | yes | none | **S** |
| Neighbours of any node | `neighbors` (`main.py:721`) | `request_neighbors` (`:3350`) | repeaters only | **S** |
| Path discovery | `disc_path` (`main.py:931`) | `discover_path` (`:3764`) | none | **S** |
| Contact flags (favourite, telemetry permissions, remote CLI) | `change_flags` (`main.py:1042-1073`) | `change_contact_flags` (`:3887`) | none | structured fields on the contact resource; **M** |
| Auto-add policy by type / hop limit | only `manual_add_contacts` on or off | partial | settings route for the on/off switch | new policy model; **M** |
| Cancel a running DM retry | none | none | none | needs the retry engine rework; part of **XL** |
| Room server login | `login` (`main.py:760`) by name | `repeater_login` (`:3432`) | repeaters route only | room sessions as a resource; **M** |
| Room server messages (sync, post, unread) | none | none; a type-3 DM is only labelled | none | **new feature, L**. The largest baseline gap on the server |
| Companion CLI pass-through | `cli` (`main.py:1085`) | yes | none | owner-only operation; **S** |
| Node discovery | `node_discover` (`main.py:1325`) | yes | none | **S** |
| Remote sensor data, ACL, owner | `req_mma`, `req_acl`, `req_owner` | yes | none | later; **S** each |

The console itself should stay as an owner-only event stream on the new
socket (ADR-003), but every row above must stop depending on parsing its
text.

### Size: **L** in total, dominated by room servers and the flags/auto-add model

---

## 7. Criterion 6: per-client vs server-wide state

| State | Where it lives | Scope today | Target |
|---|---|---|---|
| Language | cookie `mc_lang` (`app/i18n.py:223`) with a server default | per browser, server default | per client; the server needs it only for server-rendered pages |
| Theme and UI layout | `localStorage` (16 keys, e.g. `mc-webui-theme`) | per browser | per client, no server role |
| Read markers | table `read_status`, keys `chan_<slot>`, `dm_pk_<pubkey>`, legacy `dm_name_<name>` | **server-wide**, a timestamp, monotonic via `MAX` (`database.py:1513`) | server-wide is right for "one owner, many devices"; must become a sync event and be keyed by a stable conversation id and a message cursor, not a timestamp |
| Channel unread counts | computed per request from a `last_seen` the client sends | per client, in effect | computed from the shared marker |
| Mute, favourite, notification profile per channel | same `read_status` row | server-wide | split: favourite is shared; mute and notification rules are arguably per device (a phone and a desktop want different noise) |
| Notification profiles | `app/notify_profiles.py`, evaluated in Python for unread badges (`api.py:2358-2392`) and again in JavaScript for the popup decision (`app.js:5056-5079`) | server-wide definitions, client-side decision | one evaluation on the server, emitting `notify` events (ADR-003 section 4) |
| Notification enable switch | `localStorage` | per browser | per device, stored with the device token |
| Console history and transcript | JSON files in the data directory (`api.py:6064`, `:6223`) | server-wide | owner-only; consider per device |
| Repeater sessions | `_repeater_sessions` in memory (`device_manager.py:350`) | server-wide | correct (the radio holds the session), but must be role-gated |
| Demo unlock | cookie | per browser | replaced by roles |

### What blocks the target

There is no notion of "client" on the server at all: no id, no table, nothing
to hang a setting on. It arrives with the device tokens of ADR-003. Until
then per-client settings cannot be modelled.

A decision is needed on which notification state is shared and which is per
device (question 3 in section 13).

### Size: **M**, after auth exists

---

## 8. Criterion 7: data model fit

### What exists

- 21 tables, 2 FTS5 tables with 6 triggers, in `app/schema.sql`.
- Radio identity is the singleton row `device` (`CHECK (id = 1)`,
  `app/schema.sql:13`) plus the file name `mc_<first 8 hex of pubkey>.db`
  (`main.py:66-68`). **No other table has an owner column.**
- Startup picks the newest `mc_????????.db` by modification time
  (`main.py:122-131`).

### What blocks the target

- **Merging a second radio's history** (ADR-002, "each record carries the
  identity of the radio it belongs to") needs an owner key on nearly every
  table. Colliding constraints: the primary keys of `contacts`, `channels`,
  `channel_scopes`, `read_status`, `repeaters`, `app_settings`, the `device`
  singleton, and the unique index on `contact_paths`. Every autoincrement id
  needs remapping on import.
- **Channels are keyed by device slot.** `channel_messages.channel_idx` points
  at a slot, not at a channel. The delete route removes the slot's messages
  itself, but a slot changed by any other means (the console's `set_channel`,
  another app connected to the same radio) silently re-labels the history
  stored under that index. The code already distrusts its own mapping: the
  send path re-reads the secret from the device because "the cache loaded at
  startup may map this idx to a different (or removed) channel"
  (`device_manager.py:2116-2120`). A stable channel identity (derived from the
  secret, as the region code already does for scopes) is needed before
  anything syncs.
- **Messages have no global id.** The only stable key is the local
  autoincrement `id`. `timestamp` comes from the sender, is used for paging
  and read markers, and has no tie-breaker. Deduplication across two radios
  that both heard the same channel message needs a content-derived key; the
  packet hash already computed for analyzer links (`api.py:132`) is the
  natural candidate for channel messages.
- **A radio swap can cross histories.** `_migrate_db_to_pubkey`
  (`main.py:177-205`) compares file names, not the key stored in the file. If
  a different radio is connected and no file exists for its key, the current
  file (the old radio's history) is renamed to the new key, after the `device`
  row has already been overwritten at connect
  (`device_manager.py:539-544`).
- **Server-level state has no home.** Auth (owner password hash, device
  tokens), per-client settings and the event cursor must survive a radio
  swap, so they cannot live in a file that is selected by radio key. A second,
  server-level database is needed.
- Drift: `schema_version` is written once and never read
  (`app/schema.sql:5-9`); `echoes.cm_id` and `direct_messages.signature` are
  never populated; several columns exist only as `ALTER TABLE` in code and not
  in `schema.sql` (`database.py:46-98`).

### Size

- Swap guard (refuse to rename a file whose stored key differs): **S**.
- Server-level database for auth, clients and settings: **M**.
- Stable channel and conversation ids: **M**.
- Owner key on every table and import of a second radio's records:
  **L-XL**, and not needed for mc-app 1.0. It should be *designed* in stage 3
  (so the event log and ids do not preclude it) and *built* when direct mode
  arrives.

---

## 9. Criterion 8: testability

### What exists

- 10 test files, about 3,100 lines. **426 tests pass and 2 fail** when run in
  a container built from the current image with the working tree mounted
  (Python 3.11, `meshcore` 2.3.17). The two failures are stale assertions in
  `tests/test_database.py` (`test_delete_contact` at `:113`,
  `test_cleanup_old_messages` at `:415`), not regressions.
- On the host (Python 3.13.7) collection stops at
  `ModuleNotFoundError: No module named 'apscheduler'`, reached through
  `tests/test_repeater_cli_replies.py:14` → `app/routes/api.py:30` →
  `app/archiver/manager.py:12`.
- No `pytest.ini`, `pyproject.toml`, `conftest.py` or dev requirements file.
  The only CI workflow (`.github/workflows/docker-publish.yml`) builds and
  pushes the image; it runs no test. The image contains neither `tests/` nor
  `pytest` (`Dockerfile:35-36`).
- Style is sound: real `Database` on a temp file; real
  `DeviceManager.__init__` with hand-written fakes for the database and
  Socket.IO and a patched `execute`. No Flask test client is used anywhere.

### Coverage against the refactor

| Area | Covered? |
|---|---|
| Echo correlation | well (`tests/test_echo_correlation.py`, 23 tests) |
| `pkt_payload` | round trip only; the duplicate in `api.py:141` is untested |
| Region codes, demo guard, notification profile matching, geo, diagnostics | well |
| Database CRUD | well; migrations by two targeted tests, none upgrading an old file |
| **DM retry engine** | **not at all** |
| **Any HTTP route** | **not at all** (five pure helpers are imported from `api.py`) |
| Handlers `_on_ack`, `_on_path_update`, `_on_advertisement`, `_on_new_contact`, `_on_disconnected` | not at all |
| Console router, Socket.IO handlers | not at all |
| Contacts cache, archiver, observer, config | not at all |

### What must change for pytest to run on the host and in CI

1. A dev requirements file and a `pyproject.toml` (or `pytest.ini`) with the
   test path and markers. **S**
2. A CI workflow that installs requirements and runs pytest on every push to
   `dev` and `v3`, on Python 3.11 (the image's version). **S**
3. Fix or delete the two stale assertions. **S**
4. `create_app(testing=True)` (or dependency injection) that does not start
   the device thread, the scheduler, the observer advert thread or the
   wait-for-device thread (`main.py:330-407`), and accepts a database path.
   Without it no route can be tested. **M**
5. Remove import-time side effects: git subprocesses in `app/version.py` at
   import, env reads at class definition in `app/config.py`, the logger forced
   to DEBUG at `device_manager.py:28`, the hard import chain
   `routes.api` → `archiver` → `apscheduler`. **S-M**
6. A fake `meshcore` object shared by tests (today each file writes its own),
   able to script events and command replies, including `ERROR` replies. **M**

### Behaviours that need characterization tests before the refactor

In priority order:

1. **DM retry engine**: the four scenarios, ACK during retry, ACK in the grace
   period, path update as confirmation, path rotation and restore, exhaustion.
   Driven by a fake clock and scripted events.
2. **Channel send**: scope set, send, stored row, echo candidates, including
   the failure replies (section 10.2).
3. **`pkt_payload` and packet hash** against recorded real frames, for both
   implementations, so one can be deleted.
4. **Receive handlers**: one golden test per event type asserting the database
   rows and the emitted events (this becomes the specification of the event
   log).
5. **HTTP contract snapshot**: for each route the web UI uses, status code and
   response shape on the happy path and on "device not connected". This is
   what lets `/api/*` be re-implemented on services without breaking the page.
6. **Migrations**: open a database file from 2.1.0 and from the current
   release and assert the upgraded schema.
7. **Read markers and unread counts.**
8. **Contact sync** from device to database (downgrade of stale contacts).

### Size: **M** for the plumbing (1 to 6), **L** for the characterization suite

---

## 10. Beyond the criteria

### 10.1 Concurrency

Threads in the process: Werkzeug request threads (one per request and one per
Socket.IO connection), the `device-manager` thread running the asyncio loop
(`device_manager.py:405-416`), APScheduler workers (four cron jobs), a startup
thread waiting for the device (`main.py:389`), the observer's MQTT and advert
threads, a diagnostics writer, an on-demand vacuum worker.

- **Sync database work on the loop thread.** Every `_on_*` handler and the
  retry task call `self.db.*` directly; each call opens a new SQLite
  connection with a 10 s busy timeout (`database.py:155`). A long writer
  elsewhere (retention delete, VACUUM) can stall radio servicing for up to
  10 s per call.
- **Reconnect races.** The disconnect handler's backoff loop
  (`device_manager.py:1869-1875`) and the liveness watcher
  (`device_manager.py:2029-2046`) can both start a connection. The liveness
  clock `_last_rx_at` is advanced only at connect (`:622`) and by RX-log
  frames (`:1441`), so a quiet mesh forces a reconnect about every five
  minutes.
- **`execute()` timeouts leak coroutines** (section 2).
- **A startup thread reassigns `db.db_path` and renames the files**
  (`main.py:194-205`) while the loop thread may already be writing.
- **No shutdown path.** `DeviceManager.stop()` (`device_manager.py:837`) and
  `stop_scheduler()` (`archiver/manager.py:745`) have no caller; there is no
  signal or `atexit` handler. The container stops by being killed.

The decision that matters for v3: either keep threads and treat the loop as a
strict boundary (handlers enqueue work for a single database writer thread),
or move the server to ASGI so that HTTP, WebSocket and the radio share one
loop. See question 1.

### 10.2 Error handling

- **`ERROR` events are not failures.** `meshcore` 2.3.17 returns
  `Event(EventType.ERROR, {"reason": "no_event_received"})` on a lost reply
  (confirmed in the image). `set_flood_scope_key` treats any return as success
  (`device_manager.py:4051-4052`), and the channel send does not check the
  send result before storing the message as sent
  (`device_manager.py:2099-2113`). The practical effect: a message can be
  transmitted under the previous channel's region scope, or not at all, and
  appear as sent.
- 23 emits and many handlers are wrapped in broad `except Exception` that log
  and continue. There are no bare `except:` clauses.
- Errors reach the API as free text; only two machine-readable codes exist.

### 10.3 Logging

- `logging.basicConfig` to stderr (`main.py:36-39`); a 2,000-entry in-memory
  ring at DEBUG that also broadcasts every record to `/logs`
  (`main.py:280-284`).
- `device_manager.py:28` forces its logger to DEBUG regardless of
  `MC_LOG_LEVEL`.
- No redaction: passwords typed into the console are logged (section 5).
- No structured fields, no request or operation id. An operation id will be
  needed anyway for ADR-003's operations; use it in the log.
- No audit log of who did what. With device tokens this becomes possible and
  is worth having.

### 10.4 Configuration

- `app/config.py` reads environment variables at class definition; a bad
  integer crashes at import. `python-dotenv` is pinned but never imported
  (compose's `env_file` does the work).
- Several variables are read by the app but absent from the compose
  `environment:` list (`MC_LOG_LEVEL`, `MC_DB_PATH`, the archive variables),
  so they work only through `.env`.
- Runtime settings live in `app_settings` as JSON blobs behind five
  copy-pasted helper pairs in `api.py`; two of them replace the whole blob on
  a partial POST, one merges.
- Two compose files must be kept in step by hand.

### 10.5 Dependencies and the server stack

| Package | Pin | Note |
|---|---|---|
| Flask | 3.0.0 | released 2023; no known reason for the freeze |
| Werkzeug | 3.0.1 | released 2023; **also the production server** |
| flask-socketio / python-socketio / python-engineio | 5.3.6 / 5.10.0 / 4.8.1 | engineio pin is load-bearing (brings `simple-websocket`, itself unpinned) |
| meshcore | `>=2.3.7` | the only unpinned dependency; image currently resolves 2.3.17. A rebuild can change protocol behaviour silently |
| APScheduler | 3.10.4 | in use |
| gunicorn | 21.2.0 | **unused** |
| python-dotenv | 1.0.0 | **unused** |
| python-dateutil | 2.8.2 | no direct import found |
| requests | 2.31.0 | in use (GitHub, updater, diagnostics upload); the comment says "MeshCore Bridge" |

No CVE lookup was done; run `pip-audit` in the stage 2 CI rather than trust a
list.

The server is started as `python -m app.main` (`Dockerfile:55`), which calls
`socketio.run(..., allow_unsafe_werkzeug=True)` (`main.py:1485-1493`):
the Werkzeug development server, threading mode, one process. A second
process is impossible by design, because `create_app()` starts the radio
thread. A plain WebSocket at `/api/v1/ws` can be served on this stack with
`simple-websocket` (already installed) or `flask-sock`, but that is untested
here, and it keeps one OS thread per connected client.

The base image `python:3.11-slim` floats (it already moved to a new Debian
release once and broke builds).

### 10.6 Database schema and migrations

Covered in section 8. In short: no version tracking in use, no
backup-before-migrate, no downgrade, columns that exist only in code. The
`relink_orphaned_dms` query matches every orphaned outgoing DM
(`database.py:1164-1167`, the `OR raw_json IS NULL` branch; outgoing DMs are
stored without `raw_json`), so they attach to whichever contact is added next.
The retention cutoff is computed in local time (`database.py:1696-1702`).

### 10.7 Security issues found (beyond "no auth")

1. Updater: unauthenticated root action reachable from the LAN and from any
   browser on it (section 5). **Highest.**
2. Passwords in logs and console history.
3. Repeater admin passwords returned over GET.
4. Diagnostics upload URL: request forgery and token leak for whoever can
   write settings.
5. Demo mode leaks channel keys and lets a visitor use the owner's repeater
   sessions through GETs.
6. Socket.IO accepts any origin.
7. `MC_TRUST_PROXY` trusts one `X-Forwarded-For` hop, which is forgeable if
   port 5000 is also reachable directly.

Items 1, 2, 3 and 5 are worth fixing on `dev` now; they do not need v3.

### 10.8 Defects found in passing

Each was read in the code; none was reproduced on a radio.

| # | Defect | Evidence | Effect |
|---|---|---|---|
| D1 | Channel delete removes the messages before asking the device, and the device call refuses slot 0 | `api.py:2150-2161`, `app/meshcore/cli.py:391-393` | `DELETE /api/channels/0` wipes the Public history and then fails; any device failure loses history the same way |
| D2 | Channel scan stops after three empty slots and then prunes every channel it did not see | `device_manager.py:683-694`; removal empties a slot in place (`device_manager.py:3034-3036`) | channels beyond a gap of three empty slots are deleted from the database on connect (whether the firmware compacts slots was not checked) |
| D3 | `ERROR` replies treated as success on scope set and channel send | section 10.2 | wrong region, phantom "sent" |
| D4 | `get_battery` tests `hasattr(event, 'data')`; `Event` has no such attribute in 2.3.17 | `device_manager.py:3285-3287` | always returns `None` |
| D5 | Orphaned outgoing DMs relink to the next contact added | `database.py:1164-1167` | history under the wrong contact |
| D6 | A different radio can inherit the previous radio's database file | `main.py:177-205` | mixed histories |
| D7 | Repeater power-off (`confirm_name` is set only for `poweroff`, `api.py:7254`) compares the typed name with `name` from the `repeaters` row, and that table has no such column | `api.py:7285-7292`, `database.py:821-826`, `app/schema.sql:230-236` | the Power off button in the web UI always gets a 400; no test covers it |
| D8 | `neighbours/remove` accepts an empty prefix | `api.py:7382`, `:7404-7411` | sends `neighbor.remove ` with nothing after it; firmware effect not verified |
| D9 | Device config POST with only `lat` or only `lon` sends 0 for the other | `api.py:1580-1583` | position silently zeroed |
| D10 | Contact cleanup deletes by display name | `api.py:1459-1461` | duplicate names hit the wrong contact |
| D11 | In-flight DM retries are lost on restart; a late ACK is recorded but does not undo `failed`; `delivered` is written by only one of three confirmation paths | section 2 | `delivery_status` is not a reliable record of delivery |

---

## 11. Criterion 9: dead weight

| Item | Evidence | Action |
|---|---|---|
| `meshcore-bridge/` | only an untracked `__pycache__` | delete the folder locally; nothing to commit |
| `scripts/check_compat.py` | tracked; targets `http://meshcore-bridge:5001` (`:23`) | delete |
| `app/meshcore/parser.py` (670 lines) | v1 `.msgs` reader; 11 call sites in `api.py`, all in `else` branches of `if db:`; one still reachable (`api.py:2666-2667`) | delete with its branches, after a route snapshot test |
| `app/meshcore/cli.py` (521 lines) | v1-shaped shim between routes and `DeviceManager` | dissolves into services |
| Nightly `.msgs` archive job | copies a file that neither the app nor the installed `meshcore` 2.3.17 package writes (no reference to `.msgs` in the package) | delete; keep the database backup job |
| `app/migrate_v1.py` (359 lines) | still wired at startup (`main.py:370-378`) | keep through 3.0 or drop with a documented "upgrade via 2.x first" rule (question 6) |
| Legacy one-time migrations in `create_app` | settings and read-status JSON import (`main.py:294-326`), JSONL cleanup | same decision as above |
| About 25 dead or duplicate routes | appendix, "drop" rows and notes | remove as `/api/v1` replaces them |
| Unused dependencies | `gunicorn`, `python-dotenv`, likely `python-dateutil` | remove |
| Dead methods | `DeviceManager.check_connection`, `Database.get_public_key`, `fetch_device_name_from_bridge` and three more in `cli.py`, `Config.msgs_file_path`, the no-op `_on_msg_sent` | remove |
| `docs/architecture.md` | wrong Socket.IO event names (`:526-545`), says gevent, project tree misses modules and `tests/` | rewrite the realtime section from the code; the rest when stage 3 lands |
| `README.md` | "auto-refresh every 10 seconds", tests listed as not done | fix |
| Templates | all 14 are rendered or included; the note about a dead `contacts.html` is obsolete | none |
| `PRD.md`, `AGENTS.md`, `.claude/` | git-ignored local files | none |

### Size: **S-M**, mostly deletions, each safe only after the route snapshot tests exist

---

## 12. Backlog for stages 2 and 3

`CT` = must be preceded by the named characterization tests.

### Stage 2: safety net

| ID | Item | Rationale | Depends on | Size |
|---|---|---|---|---|
| T1 | `pyproject.toml` with pytest config; `requirements-dev.txt`; documented one-line run on host and in Docker | tests must run the same everywhere | none | S |
| T2 | CI workflow: install, pytest, `pip-audit`, on `dev` and `v3`, Python 3.11 | no change lands untested | T1 | S |
| T3 | Fix the two stale assertions in `tests/test_database.py` | a red suite hides new failures | T1 | S |
| T4 | Remove import-time side effects (`version.py` git calls, config env reads, forced DEBUG, `routes.api` → `apscheduler`) | modules must import in a test process | T1 | S-M |
| T5 | `create_app` test mode: no device thread, no scheduler, injected database and device manager | precondition for any route test | T4 | M |
| T6 | Shared fake `meshcore` (scripted events and replies incl. `ERROR`), fake clock, shared fixtures in `conftest.py` | every characterization test needs it | T1 | M |
| T7 | Characterize the DM retry engine | highest-risk code, zero tests | T6 | L |
| T8 | Characterize channel send + echo arming, incl. failure replies | second hard core | T6 | M |
| T9 | Golden tests for every receive handler: rows written, events emitted | becomes the event log specification | T6 | M |
| T10 | `pkt_payload` and packet hash against recorded frames, both implementations | lets one be deleted | T1 | S |
| T11 | HTTP contract snapshot for every route the web UI calls | lets `/api/*` be rebuilt on services | T5 | L |
| T12 | Migration tests from real old database files | schema will change a lot | T1 | S-M |
| T13 | Read markers, unread counts, contact sync | touched by the sync feed | T5 | S-M |
| T14 | Pin `meshcore` to an exact version; pin the base image by digest or minor | reproducible builds | none | S |

Stage 2 should start with T1 to T3 (one sitting), then T4 to T6 (the
plumbing), then T7, which is the item that most reduces the risk of stage 3.

Fixes for the defects D1 to D10 are independent of v3 and belong on `dev`,
each with its own test. D3 in particular should be fixed before T8 freezes
the behaviour.

### Stage 3: refactor

Ordered. Each step leaves the web UI working on the old `/api/*`.

| ID | Item | Rationale | Depends on | CT | Size |
|---|---|---|---|---|---|
| R0 | Decide the server stack: threads + single DB writer, or ASGI (question 1). Spike a plain WebSocket on the chosen stack | everything below depends on it | none | none | S-M |
| R1 | Package skeleton (layout below); move pure functions; no behaviour change | gives every later step a place to land | none | T10 | S |
| R2 | Event sink: one `EventBus.publish(type, payload)` replacing the 23 emits and the three reverse imports; Socket.IO becomes one subscriber | unhooks `device_manager` from the UI | R1 | T9 | M |
| R3 | Radio gateway: connection, loop, `execute`, reconnect, liveness, one helper that turns `ERROR` and timeouts into typed failures; graceful shutdown | single owner of the bridge; fixes D3 structurally | R1 | T8 | L |
| R4 | Migration framework (`PRAGMA user_version`, numbered scripts, backup before migrate) and repositories per domain out of `Database` | v3 schema work needs it | R1 | T12 | M |
| R5 | Server-level database (owner, devices, client settings, cursor state) separate from the per-radio file; radio swap guard | auth and sync must survive a radio change | R4 | T12 | M |
| R6 | Move database work off the loop thread (writer queue or executor) | hot path must not block; precondition for the event log | R3, R4 | T9 | M |
| R7 | Leaf services: clock, regions, device settings and stats, telemetry | easy wins, establish the service pattern | R2, R3 | T11 | M |
| R8 | Repeater service incl. the route-side region and settings logic; operations with ids | 20 routes, longest blocking calls | R7 | T11 | L |
| R9 | Contacts and paths services; delete `meshcore/cli.py` | removes the shim | R7 | T11, T13 | L |
| R10 | Channel messaging + echo service; one `pkt_payload` | first hard core | R6 | T8, T10 | L |
| R11 | DM + retry service: persisted state, one confirmation function, `finally`, startup sweep, cancel | second hard core | R6, R9 | T7 | XL |
| R12 | Event log table + cursors; every repository write appends an event; stable channel and conversation ids | the sync feed's foundation | R4, R6, R10, R11 | T9 | L |
| R13 | Auth layer: owner password, device tokens, roles, global guard for HTTP and sockets, CSRF, per-instance secret; `MC_AUTH=off`; demo mode as the viewer role | ADR-003 section 2 | R5 | new tests | L |
| R14 | Secrets pass: redaction in logs and responses, updater behind server auth, diagnostics URL allowlist, encryption or at least non-disclosure of stored passwords | closes section 10.7 | R13 | new tests | M |
| R15 | Operations framework (id, state, events) and the structured console-only capabilities of section 6 | baseline gap list | R7, R12 | new tests | L |
| R16 | `/api/v1` + OpenAPI, `GET /sync`, `/api/v1/ws`; contract tests in CI | the deliverable of stage 3 | R12, R13, R15 | new tests | XL |
| R17 | Notification dispatcher on the server; per-device notification settings | ADR-003 section 4 | R12, R13 | T13 | M |
| R18 | Room server sessions and messages | largest baseline gap | R15, R16 | new tests | L |
| R19 | Delete dead weight (section 11); rewrite `docs/architecture.md` | finish | R16 | T11 | M |

The web UI migration to `/api/v1` and the removal of Socket.IO are a separate
piece of work after R16 and are not sized here.

### Proposed target module layout

The package name `app/` is kept (ADR-004 defers the rename).

```
app/
  main.py              # create_app(), wiring only
  config.py            # settings object built at startup, not at import
  domain/              # pure: no I/O, no Flask, no meshcore
    models.py          #   Message, Contact, Channel, Path, Echo, Operation, Event
    packets.py         #   pkt_payload, packet hash, path encoding
    regions.py
    notify_rules.py
  radio/               # the only package that imports meshcore
    gateway.py         #   connection, loop, execute, reconnect, liveness
    commands.py        #   typed wrappers; ERROR and timeout become exceptions
    events.py          #   meshcore events translated to domain events
  services/            # domain services; depend on radio, storage, events
    messaging.py       #   channel send/receive + echo correlation
    direct.py          #   DM send, retry engine, delivery
    contacts.py
    paths.py
    channels.py
    regions.py
    repeaters.py
    rooms.py
    device.py
    operations.py      #   long-running operation registry
    notifications.py
    observer.py
    diagnostics.py
    maintenance.py     #   retention, backups, vacuum, schedules
  storage/
    radio_db/          #   per-radio history: repositories per aggregate
    server_db/         #   owner, devices, client settings, event log cursor
    migrations/        #   numbered scripts for each database
  events/
    bus.py             #   publish/subscribe inside the process
    log.py             #   persistent event log with cursors
  auth/
    tokens.py  passwords.py  roles.py  guard.py
  api/
    v1/                #   thin: parse, authorise, call a service, return a DTO
      schemas.py  openapi.yaml  messages.py  contacts.py  ...  sync.py  ws.py
    legacy/            #   today's /api/* re-implemented on services, shrinking
  web/                 #   HTML views, templates, static, Socket.IO bridge, i18n
```

Dependency rule, enforced by an import-lint check in CI: `domain` imports
nothing from the project; `radio` and `storage` import `domain`; `services`
import those three and `events`; `api` and `web` import `services` and `auth`.
Nothing imports `web`.

---

## 13. Questions that are Marek's call

1. **Server stack for v3.** Stay on Flask with threads (smallest change;
   serve the plain WebSocket with `simple-websocket` behind a real WSGI
   server, add a single database-writer thread), or move to an ASGI stack
   (FastAPI or Starlette: one event loop shared with `meshcore`, native
   WebSockets, OpenAPI generated from the code, but every route is rewritten
   and the server-rendered pages move too)? The audit's recommendation is to
   decide by the R0 spike; the refactor to services is the same either way,
   and services written without Flask imports keep both doors open.
2. **May a `viewer` send messages?** (ADR-003 question 2, still open.) It
   decides whether demo mode maps cleanly onto the viewer role.
3. **Which notification state is shared and which is per device?** Mute and
   notification profile per channel are server-wide today.
4. **Fix the section 10.8 defects and the four quick security items
   (10.7: 1, 2, 3, 5) on `dev` now**, as normal 2.x patch releases, or hold
   them for v3?
5. **Stored repeater and MQTT passwords:** encrypt at rest with a key kept
   outside the database (protects backups, not a compromised server), or
   accept plain text and only stop returning and logging them?
6. **Minimum upgrade source for 3.0.** May 3.0 drop the v1 `.msgs` import and
   the one-time JSON migrations, with the rule "upgrade to the last 2.x
   first"?
7. **The updater on port 5050.** Put it behind the server's auth (the server
   proxies with a shared secret generated at install), or keep it as a
   separate open service with its token made mandatory?
8. **Is a production write-rate measurement allowed?** One read-only query on
   the test server's database would replace the qualitative table in section
   4 with numbers before the event log is designed.
9. **The public demo.** Sections 5 and 10.7 describe weaknesses that are live
   on the internet-facing demo box today (channel keys readable while locked,
   repeater GETs riding the owner's session, the `/chat` stream). This
   document names them. Should those be fixed on `dev` and deployed to the
   demo before the `v3` branch is pushed to the public repository?

### Answers and recommendations (2026-11-27)

| # | Outcome |
|---|---|
| 1 | **Decided:** settle the server stack by the R0 spike at the start of stage 3. Services are written without Flask imports so both options stay open |
| 2 | **Recommended, Marek defers to it:** a `viewer` is read-only by default. One server setting (`viewer_can_send`, default off) lets an instance allow sending; the public demo turns it on to keep today's behaviour. Roles stay two; no third role |
| 4 | **Decided:** fix the section 10.8 defects and the quick security items on `dev` now, as 2.x patch work, each with a test. Not on `v3`; they arrive here by the regular dev→v3 merge |
| 6 | **Decided (Marek, 2026-11-27):** 3.0 drops the v1 `.msgs` import and the one-time JSON/JSONL migrations. The last 2.x release keeps them. 3.0 must detect a legacy data directory (a `.msgs` file next to an empty database, or `.webui_settings.json` / `.read_status.json` not yet renamed to `.bak`) and refuse to start with a message naming the 2.x version to install first, instead of starting empty. Reason: 3.0 is already a MAJOR release with a manual step, the v2 migration has been out since 2026-03, and every legacy path kept is a path the new migration framework (R4) must carry and test. **Amended (Marek, 2026-11-30):** `.webui_settings.json` next to a database that already has settings (`manual_add_contacts`) only logs a warning, since 2.x leaves the file there for good |
| 9 | **Decided:** the public demo server is not touched: it serves the app version under Google Play review. Consequence: demo-guard fixes may land on `dev` but must not be deployed there until Marek says so, and they go in their own commit so they can be held back. Whether `v3` (with this document) is pushed to the public repository before the demo is updated remains the PM's and Marek's call |

| 3 | **Decided:** shared on the server: profile definitions, the profile assigned to a channel, channel mute, favourites, read markers. Per device (stored with the device token): the master notification switch and sound. Per-device overrides per channel are deferred |
| 5 | **Decided:** encrypt stored repeater and MQTT passwords with a key kept in a file next to the database, not in it (the same per-instance secret file that provides `SECRET_KEY`). Protects backups and diagnostic bundles, not a compromised server. A backup restored without the key file loses the saved passwords; document it |
| 7 | **Decided:** the updater goes behind the server: mandatory token generated by `install.sh` into a file the container can read, CORS headers removed. Existing installs must re-run the updater install script. **Interim step for 2.x, decided the same day:** no token yet; the updater accepts requests only from loopback and from the subnets of local Docker bridges (a source-address filter, which is stronger than binding to the bridge address because Linux accepts packets for that address arriving on the LAN interface), requires a custom header on `POST /update`, and drops CORS. Done on `dev` with the section 10.8 fixes; needs a live test on the test server before release |
| 8 | **Done:** see "Measured on the test server" in section 4 |

All nine questions are answered.
