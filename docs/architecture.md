# mc-webui Architecture

Developer documentation for the 3.0 server ("mc-server"; the repository and the Docker image keep the name `mc-webui`). It describes the code as it is. Decisions and their reasons are in [docs/v3/](v3/ROADMAP.md), the upgrade steps in [release-notes-3.0.md](v3/release-notes-3.0.md).

## Table of Contents

- [Overview](#overview)
- [Runtime](#runtime)
- [Package layout](#package-layout)
- [Radio](#radio)
- [Services](#services)
- [Operations](#operations)
- [Data](#data)
- [Events and realtime](#events-and-realtime)
- [Authentication and roles](#authentication-and-roles)
- [HTTP APIs](#http-apis)
- [Web UI](#web-ui)
- [Support features](#support-features)
- [Configuration](#configuration)
- [Testing](#testing)
- [Build, images and updates](#build-images-and-updates)
- [Versioning & Releases](#versioning--releases)
- [Removed in 3.0](#removed-in-30)

## Overview

```text
   Browser (web UI)                          Native apps, scripts
   pages, 2.x /api/*, Socket.IO              /api/v1/*, /api/v1/ws
   (/chat /console /logs)                    (token, plain WebSocket)
            |                                          |
   +--------v------------------------------------------v--------+
   | gunicorn gthread, one worker (app.wsgi:app)                |
   |   auth guard (app/auth): owner / viewer / public           |
   |   app/routes (pages, 2.x API)      app/api/v1              |
   |   app/web (Socket.IO bridge, WebSocket hub)                |
   |        |                  ^                                |
   |   app/services            | event bus (app/events/bus.py)  |
   |        |                  |                                |
   |   app/radio        app/storage                             |
   |   loop thread      one writer thread per database          |
   +--------|------------------|--------------------------------+
            |                  |
   one MeshCore companion   SQLite: mc_<pubkey>.db (per radio)
   serial | TCP | BLE               server/mc-server.db
   (meshcore library)
```

- **One process, one radio.** The radio connection cannot be shared, so there is one gunicorn worker and one `meshcore` session. Transport priority: BLE (`MC_BLE_ADDRESS`), TCP (`MC_TCP_HOST`), else serial (`MC_SERIAL_PORT`).
- **Two HTTP APIs.** The unversioned `/api/*` of 2.x serves the web UI. `/api/v1` is the versioned contract for native clients. They share services and the database. The web UI uses `/api/v1` in one place, the Devices page (`/api/v1/auth/*`).
- **Stack:** Python 3.11, Flask, Flask-SocketIO in threading mode, `flask-sock` for the plain WebSocket, SQLite (WAL), APScheduler, `paho-mqtt`; Bootstrap 5 and vanilla JavaScript in the browser. Why threads and not ASGI: [ADR-006](v3/adr-006-server-stack.md).

## Runtime

| Item | Where | Notes |
|---|---|---|
| Production entry point | `gunicorn -c gunicorn.conf.py app.wsgi:app` | `app.web.worker.Worker` (gthread that reads a request before it gives it a thread), 1 worker, `MC_GUNICORN_THREADS` (192) threads, never `--preload`: `create_app()` starts the radio thread, which must live in the worker |
| Development entry point | `python -m app.main` | Werkzeug server. gunicorn does not run on Windows; use Docker there |
| App factory | `app/main.py`, `create_app()` | wiring order below |
| Thread budget | `app/web/connections.py` | every open WebSocket (Socket.IO or `/api/v1/ws`) and every Socket.IO long poll holds a worker thread. Of 192: 104 long-lived (`MC_MAX_LONG_LIVED`, half of it at most for viewers and visitors), 24 for requests without a credential plus 16 waiting for such a place, 8 for logging in and pairing, 16 for viewers' requests, 8 for `/api/v1/ws` before the auth frame, 16 left for the owner |
| Admission | `app/web/gate.py` | outermost WSGI layer but for ProxyFix: Socket.IO needs a credential and our Origin at the HTTP request (not in demo mode / `MC_AUTH=off`); everybody but the owner shares small pools (one address or device at most three quarters of one), must declare a body of at most 64 KB and is cut after 60 s (viewers 120 s); a revoked credential's connections are cut at once; `/health` is always answered |
| WebSockets | `app/web/sockets.py` | both kinds: whole sends with a timeout (the worker's socket timeout would otherwise cut frames), bounded unread messages, a handler that always wakes when the connection is over. Socket.IO takes no binary events (`TextPacket`) |
| Request reading | `app/web/worker.py` | the main loop reads the head and a body of up to 64 KB before a thread takes the request (20 s for both; 120 s per blocking read or write after that; 512 waiting connections, the one waiting longest is closed; no pipelining). Written against gunicorn 23.0.0: check it when gunicorn is updated |
| Body limits | `app/main.py`, `app/auth/guard.py` | 1 MB (`MAX_CONTENT_LENGTH`), 16 KB on public routes; a Socket.IO message 64 KB (`app/web/sockets.py`), a `/api/v1/ws` frame 4 KB, both bounded while they arrive |
| Shutdown | `shutdown()` in `app/main.py` | called from the SIGTERM handler that `post_worker_init` in `gunicorn.conf.py` installs: guard, WebSocket hub (close 1001), radio (about 6 s at most), both databases, scheduler |

### Threads

| Thread | Job |
|---|---|
| gunicorn workers | HTTP requests, and one per open WebSocket |
| `device-manager` | the radio's asyncio loop (`RadioGateway`); all receive handlers run here |
| `db-writer`, `server-db-writer` | the writers of the per-radio and the server database |
| `op-<kind>` | one per submitted operation |
| APScheduler | daily contact cleanup, message retention, database backup (`app/archiver/manager.py`) |
| `room-relogin-timer`, `room-relogin` | periodic and after-connect room logins |
| `auth-sweeper` | every 60 s ends sockets whose credential is gone |
| `observer-advert`, `observer-reload`, paho threads | MQTT observer |
| `diag-writer` | one per diagnostics capture |
| `vacuum-worker` | a VACUUM started from the UI |
| unnamed | console command (Socket.IO background task); device-name wait at start |

### Rules between threads

- Request threads reach the radio through `RadioGateway.execute()` (blocking) or `submit()` (returns a future). Never call either from the loop thread: `submit()` raises `WrongThread`, `execute()` has no such check and would deadlock until its timeout.
- The loop thread must not wait on SQLite: handlers hand work to the writer and await its future. `guard_loop()` in `app/storage/connection.py` logs a warning when a loop thread blocks on the database, and raises under the test suite.
- A writer job never waits on the radio and never takes a lock that a thread waiting on the writer may hold. It may publish on the bus; subscribers then run on the writer thread.

### What `create_app()` does, in order

1. Refuse a [legacy data directory](#startup-refusal-of-legacy-data) before anything is created or migrated.
2. Register the blueprints (`views_bp`, `api_bp`, `i18n_bp`, `auth_pages_bp`, `api_v1_bp`) and Socket.IO.
3. One `EventBus` per app; attach the Socket.IO bridge, the contacts-cache hook and the log handler.
4. Open the radio `Database` and the `ServerDatabase`; load the instance key; seal stored passwords.
5. `AuthService` and `AuthGuard` (one `before_request` for every blueprint).
6. `ObserverManager`, `DiagnosticsManager`, `DeviceManager`, the `/api/v1/ws` hub, the notification dispatcher. The dispatcher subscribes after the bridge and the hub, so `new_message` reaches browsers before its `notify` frame.
7. Unless `testing=True`: start the observer adverts, the auth sweeper, the radio, the room re-login timer and the scheduler.

`create_app(testing=True, database=..., manager=...)` builds the same app without touching the process or the data directory.

### Health endpoints

`GET /health` answers 503 only when BLE reconnection has permanently failed (Docker then restarts the container). `GET /health/strict` (JSON, for the [watchdog](watchdog.md)) also fails on 5 consecutive stats failures or, on serial and TCP, when no RX event arrived for 5 minutes. While `create_app()` backs up, migrates or compacts a database (`app/storage/progress.py`), a thread of the gunicorn worker answers both with 200 and everything else with 503 (`app/web/startup.py`).

## Package layout

| Path | What it is |
|---|---|
| `app/main.py` | `create_app()`, choice of the radio database file, Socket.IO connect handlers, the console interpreter (`_execute_console_command`), shutdown |
| `app/wsgi.py` | gunicorn entry point |
| `app/config.py` | `Config` (environment, read when built) and `runtime_config` (device name) |
| `app/device_manager.py` | `DeviceManager`: the facade over gateway and services; connect, subscribe, receive handlers |
| `app/database.py` | `Database`: the facade over the per-radio repositories |
| `app/domain/` | pure code, no I/O |
| `app/radio/` | gateway, typed failures, meshcore-specific coroutines |
| `app/services/` | domain services, Flask-free |
| `app/storage/` | connections, writers, migrations, repositories, sealing, backups |
| `app/events/bus.py` | in-process publish/subscribe |
| `app/auth/` | passwords, tokens, sessions, roles, the guard, `python -m app.auth` |
| `app/api/v1/` | the versioned API: thin adapters, DTOs, errors, OpenAPI, WebSocket handler |
| `app/web/` | Socket.IO bridge, bus wiring, WebSocket hub, connection limits |
| `app/routes/` | `views.py` (pages, health), `api.py` (2.x API), `auth_pages.py` (login, setup, logout), `i18n.py` (catalogs) |
| `app/archiver/manager.py` | the scheduler (name kept from 2.x; the archiving is gone) |
| `app/observer.py`, `app/diagnostics.py` | MQTT packet capture, support capture |
| `app/notify_profiles.py`, `app/read_status.py`, `app/contacts_cache.py` | Flask-side helpers of the 2.x API over the database |
| `app/geo.py`, `app/redact.py`, `app/log_handler.py`, `app/i18n.py`, `app/version.py` | coordinate checks, secrets out of logs, in-memory log ring, UI translations, version |
| `app/templates/`, `app/static/`, `app/translations/` | the web UI |
| `tests/` | the test suite |
| `scripts/` | entrypoint, updater, watchdog, release, translation check, capture report |

`app/domain/`:

| Module | Content |
|---|---|
| `contacts.py` | contact records, flag bits, `meshcore://` URI parsing, auto-add policy |
| `ids.py` | stable channel and conversation ids |
| `messages.py` | message length and text checks |
| `notify_rules.py` | the one notification decision |
| `packets.py` | `path_len` byte, GRP_TXT payload, raw packets, packet hash |
| `regions.py` | flood-scope keys, transport codes, name rules |
| `repeater_cli.py` | repeater CLI replies and the `region` command language |
| `rooms.py` | room roles, who may post, viewer modes, post author |

`app/auth/`, `app/storage/`, `app/web/`, `app/api/v1/` (routes: [HTTP APIs](#http-apis)):

| Module | Content |
|---|---|
| `auth/service.py` | `AuthService`: owner password, sessions, device tokens, pairing (Flask-free) |
| `auth/guard.py` | `AuthGuard`: the Flask and Socket.IO adapter, revocation of live sockets |
| `auth/roles.py` | the policy tables |
| `auth/passwords.py`, `auth/tokens.py`, `auth/ratelimit.py` | Argon2id; random secrets and their hashes; attempt backoff |
| `auth/instance.py` | the instance key, derived keys, the setup-code file |
| `auth/cli.py` | `python -m app.auth` |
| `storage/connection.py`, `storage/writer.py` | transactions and the loop guard; the writer thread |
| `storage/migrations/` | runner, `radio/`, `server/` |
| `storage/radio_db/`, `storage/server_db/` | repositories |
| `storage/secretbox.py`, `storage/backup.py`, `storage/legacy_data.py` | sealing; pre-migration copies; the legacy refusal |
| `web/socketio_bridge.py`, `web/wiring.py` | Socket.IO as a bus subscriber; attaching it and the cache hook |
| `web/compress.py` | gzip of API answers, scripts and styles |
| `web/ws_hub.py`, `web/connections.py` | fan-out to `/api/v1/ws`; connection limits |
| `api/v1/dto.py`, `api/v1/errors.py`, `api/v1/openapi.py` | response shapes; exception to status; the contract document |

### Dependency rule

`domain` imports nothing from the project; `radio` and `storage` may import `domain`; `services` import those and `events`; `api` and `web` sit on top (origin: [audit section 12](v3/audit.md#proposed-target-module-layout)). `tests/test_layering.py` enforces this part of it:

| Rule | Checked on |
|---|---|
| only side-effect-free stdlib modules, pycryptodome and `app.domain` | `app/domain/` |
| no `flask`, `flask_socketio`, `flask_sock`, `werkzeug`, `meshcore`, `app.routes`, `app.web`, `app.api`, `app.main`, `app.device_manager` | `app/services/` |
| no web layer (per-module lists in `NO_WEB`) | `device_manager.py`, `observer.py`, `log_handler.py`, `events/bus.py`, `radio/commands.py`, `radio/gateway.py` |
| `sqlite3.connect(` only in `storage/connection.py`, plus read-only peeks in `main.py` and `storage/legacy_data.py` | all of `app/` |

The rest is convention. Known exceptions today: `DeviceManager` imports `meshcore` (connect and event subscription); the `/api/v1` routes call the `DeviceManager` facade for channel and DM sends; `app/api/v1/ws.py` uses the hub in `app/web`; `app/web/wiring.py` and the scheduler import `app/routes/api.py`; the guard imports `app/api/v1/errors.py` for the v1 error shape.

## Radio

`DeviceManager` is created once and passed to services as `radio`. Services read `radio.mc`, `radio.is_connected` and `radio.execute` at call time, because the session object is replaced on every reconnect.

- **`app/radio/gateway.py`** owns the loop thread, the connection state, `execute`/`submit`, the BLE keepalive, the liveness watcher, `force_reconnect()` and the bounded `stop()`.
- **`app/radio/commands.py`**: typed failures `NotConnected`, `RadioTimeout`, `RadioRejected`, `WrongThread` (all `RadioError`) and `check()`. meshcore returns an `ERROR` event instead of raising; `check()` turns it into an exception.
- **`app/radio/mesh.py`, `raw.py`, `repeater.py`**: the meshcore-specific coroutines the services build on.
- **Receive handlers** (`_on_channel_message`, `_on_dm_received`, `_on_ack`, `_on_advertisement`, `_on_path_update`, `_on_rx_log_data`, `_on_new_contact`) live in `DeviceManager`, or delegate from there to a service. They write through the writer, then publish on the bus.

Behaviour worth knowing:

- **BLE**: a 60 s keepalive detects zombie connections. When reconnecting fails for good, `/health` returns 503 and Docker restarts the container. `scripts/docker-entrypoint.sh` drops a stale BlueZ session before the app starts.
- **TCP self-heal**: after about a minute of silence the liveness watcher asks the radio for its time, twice at most, and calls `force_reconnect()` when no answer comes (or when nothing arrived for 5 minutes and it could not be asked, because another command was running); a radio that answers sits in a quiet mesh and is left alone. The answer does not count as RX for `/health/strict`; a channel send that meets a degraded connection reconnects and retries once. A 30 s cooldown limits reconnects.
- **One pending request**: the companion keeps a single pending remote request (a new one silently clears the previous). Login, status, telemetry, path discovery and binary requests share `DeviceManager.request_slot`, which wraps the repeater service's lock.
- **Region scope**: the channel's scope key is pushed to the firmware before each channel send. Scope and send are serialised under `_send_lock`; an unmapped channel gets an all-zero key, so an earlier scope does not leak.
- **Own name**: the firmware puts its own name in front of channel messages, and own rows, raw packet snapshots and echo candidates are built from our copy of it. A rename is therefore re-read from the device and adopted at once (`device_name` on the bus).

## Services

Each service is a plain class built in `DeviceManager.__init__` (or in `create_app()` for notifications, per request for sync and conversations). The pattern is described in `app/services/__init__.py`.

| Module | Role |
|---|---|
| `messaging.py` | channel send and raw resend, received channel messages, the channel-secret cache, echo correlation |
| `direct.py` | DM send, the retry engine (state persisted in `dm_retries`, swept at connect, cancellable), delivery confirmation. Details: [dm-retry-logic.md](dm-retry-logic.md) |
| `contacts.py` | device and cached contacts: list, add, approve, move, delete, auto-add policy |
| `paths.py` | per-contact routing paths, path discovery, contact flags, sharing |
| `channels.py` | channel slots: list, create, join, remove |
| `regions.py` | region registry and the firmware flood scope |
| `repeaters.py` | remote repeater administration: login sessions, CLI, settings batches, region tree, binary requests |
| `rooms.py` | room server sessions and posts (below) |
| `device.py` | the companion: identity, settings, statistics, the console's `get`/`set`/`cli` |
| `telemetry.py` | own sensors; telemetry and neighbour requests to other nodes |
| `probes.py` | trace, zero-hop ping, node discovery |
| `clock.py` | hourly companion clock sync, console get/set |
| `operations.py` | the operation registry |
| `capabilities.py` | the operation kinds: parameters, what they call, cancellable, sensitive |
| `notifications.py` | the notification dispatcher |
| `sync.py` | pages of the event log, filtered by role |
| `conversations.py` | the `/api/v1` read model: conversation and message ids, unread, who may DM whom |
| `sends.py`, `notify_backlog.py` | idempotent sends and the radio check; missed alerts |
| `message_meta.py`, `search.py`, `settings.py`, `notify_profiles.py` | message details, full-text search, typed settings, profile writes |
| `contact_cleanup.py` | bulk delete of contacts (T30): preview, delete by key, the nightly job and its settings; the rules are in `app/domain/contact_cleanup.py` |
| `contact_admin.py`, `device_admin.py`, `repeater_admin.py` | checked writes of `/api/v1` to contacts, the own device, repeaters |
| `base.py` | `RadioService`, `RequestSlot`, `RadioBusy` |
| `legacy.py` | a failed service call as the 2.x result dict |

**Echo correlation.** Every sent channel message pre-computes its `pkt_payload` candidates from the channel secret and the send time (±3 s clock drift) and stays armed in `_pending_echoes` (32 entries; 5 minutes for an exact match, 60 s for the channel-hash fallback used when no secret is known). A send refreshes the channel secret from the device first, because slots are compacted after a delete. Own sends keep a `raw_packet` wire snapshot; a resend re-broadcasts it verbatim with `CMD_SEND_RAW_PACKET` (companion firmware 1.16+) so repeaters dedupe by packet hash.

**Rooms.** A room server is a type-3 contact; a login is a repeater login and shares its sessions and lock.

- `login()` runs as the sensitive operation `room.login`. `logout()` is local to the companion and also switches auto-login off.
- `post()` is refused before anything is sent when there is no session (`LoginRequired`) or the role cannot post (`ReadOnly`); the firmware would drop the post without an ACK.
- Post timestamps follow the radio's clock and never go backwards, so the room does not drop one.
- Rooms with auto-login and a saved password are logged in again after every connect and every `MC_ROOM_RELOGIN_HOURS` (0 = only after a connect), one at a time, spaced apart.
- Posts are the DMs of the room's conversation `d:<key>`; the author is resolved from the 4-byte prefix in `direct_messages.author_prefix`.
- Each room has a viewer mode: `hidden` (default), `read` or `post`.

**Repeaters.** Every repeater request holds the one lock (2.x routes wait up to 180 s, then 429). Sessions are in memory only. A CLI reply carries no correlation id, so it is matched by sender prefix to the single waiter. Batch reads and writes report per-field results. `region` edits live in the repeater's RAM until saved; the region move is guarded because the firmware accepts a move that detaches a branch. See [rpt-mgmt.md](rpt-mgmt.md).

## Operations

A call that waits on the mesh gets an id at once and reports through events. Kinds, limits, states and the request slot: [operations.md](v3/operations.md).

- `OperationRegistry` is in memory: finished operations are kept 1 hour, at most 500; 16 may run at once and 4 of one kind. An unknown id after a restart means the operation is lost.
- 2.x routes use `run()` (start and wait on the request thread). `/api/v1` uses `CapabilityCatalogue.start()`, which validates first and then submits.
- `POST /api/v1/operations` answers 202; kinds marked `quick` are waited for up to 5 s and then answer 200 with the result.
- Bus topics `operation.started`, `operation.progress`, `operation.finished` never carry the result. Submitted operations also leave `operation.finished` in the event log. Results of `sensitive` kinds (`device.cli`, `room.login`) are never pushed over the WebSocket.
- All kinds are owner-only. Waiting for the request slot: `path.discover`, `contact.telemetry` and `contact.neighbours` give up after 30 s, `repeater.*` and `room.login` after the lock's own 180 s; the operation then ends `failed` (`RadioBusy`).

## Data

### Files

Everything lives in `MC_CONFIG_DIR` (`/data` in the container).

| File | Content |
|---|---|
| `mc_<first 8 hex of the public key>.db` | one radio's history (16 hex when the short name belongs to another radio) |
| `server/mc-server.db` | server state that outlives a radio swap (`MC_SERVER_DB_PATH`) |
| `server/instance.key` | the per-instance secret (0600) |
| `server/updater.token` | the updater token, written by `scripts/updater/install.sh` |
| `backups/` | nightly and pre-migration copies of the radio databases |
| `server/backups/` | pre-migration copies of the server database |
| `diagnostics/` | support captures |
| `console_history.json` | console command history (secrets left out) |
| `setup-code.txt` | the one-time setup code, until a password is set |
| `translations/` | drop-in UI languages, see [translations.md](translations.md) |

Startup picks the newest `mc_*.db` (an explicit `MC_DB_PATH` wins). When the radio connects, its public key decides: `_migrate_db_to_pubkey()` renames or switches the file before anything is written, and never hands one radio's history to another. The choice is recorded in the server database's `radios` table.

### Connections and the writer

`ConnectionProvider` (`app/storage/connection.py`) gives one transaction per `with` block. Reads use short connections (WAL). Every write of a facade runs as a job on its `DatabaseWriter` (`app/storage/writer.py`): one thread, one long-lived connection, submission order. Callers get a future: routes block on it, the radio loop awaits it.

### Migrations

`app/storage/migrations/runner.py` runs numbered modules (`mNNNN_<name>.py` with `VERSION`, `NAME`, `upgrade(conn)`) tracked in `PRAGMA user_version`; everything pending is one transaction, so an interrupted upgrade leaves the file as it was. A file newer than the build is refused untouched (`SchemaTooNewError`). Before an upgrade the file is copied to `backups/<stem>.<timestamp>.pre-vNNNN.db` (written as `.part`, then renamed; reused by a later start while the pages still equal the database; newest 3 kept, and always the way back of the current upgrade).

| Database | Migrations |
|---|---|
| radio | `m0001_baseline` (with `0001_baseline.sql`; idempotent, `REAPPLY` runs it on every open until 3.0 freezes it), `m0002_rooms`, `m0003_send_requests`, `m0004_device_info` |
| server | `m0001_initial`, `m0002_auth`, `m0003_notifications` |

### The per-radio database

| Group | Tables |
|---|---|
| Messages | `channel_messages`, `direct_messages`, `channel_messages_fts`, `direct_messages_fts` |
| Delivery and echoes | `echoes`, `acks`, `paths`, `dm_retries`, `dm_ack_codes` |
| Contacts | `contacts`, `contact_paths`, `advertisements`, `ignored_contacts`, `blocked_contacts`, `blocked_names` |
| Channels and regions | `channels`, `channel_scopes`, `regions` |
| Read state | `read_status` (markers, favourites, mute, notification profile per channel) |
| Nodes and services | `repeaters`, `rooms`, `observer_brokers`, `analyzers` |
| Radio and settings | `device`, `app_settings`, `schema_version` |
| Sync feed | `events`, `sync_state` |

Things the column names do not say:

- A channel slot is reused after a delete, so messages and channels also carry a stable `channel_id` derived from the key (`app/domain/ids.py`).
- `path_len` holds the raw firmware byte (hop count plus hash size in the upper bits).
- `echoes.transport_codes` holds the packet's region stamp. The region name never travels: `_resolve_message_region()` recomputes the code for every configured region and reports the one that matches.
- Coordinates outside the valid range are stored as `NULL` (`app/geo.py`), and scrubbed again on API output and in `geo-utils.js`: a corrupted advert must not blank a map.

Each aggregate has a repository in `app/storage/radio_db/` (`channel_messages`, `direct_messages`, `dm_retries`, `echoes`, `contacts`, `contact_paths`, `channels`, `regions`, `read_status`, `repeaters`, `rooms`, `analyzers`, `observer_brokers`, `settings`, `device`, `send_requests`, `search`, `maintenance`; `events` is the log, `read_model` the reads behind `/api/v1`). `Database` is the facade routes and services use.

**Adding a write to the facade:** it must be in exactly one of the three tables of `app/storage/radio_db/event_map.py`: `EVENTS` (the write and its events in one transaction through `_evwrite`), `IN_REPOSITORY` (the repository appends them itself) or `EXEMPT` (with the reason). `tests/test_event_coverage.py` fails otherwise.

### The event log

Each change a client must learn about appends a row to `events` in the same transaction. `seq` orders events by commit. A cursor is `<log_id>.<seq>`, where `log_id` names the radio's file, so a cursor from another file asks for a full resync. So do one older than retention (`events` are kept 30 days) and one ahead of the log. Events say what changed (type, kind, id, small `data`), never the new state and never a secret, so coalescing is lossless. After the commit the row is published as `sync.event`; a rollback publishes nothing.

### The server database

| Table | Content |
|---|---|
| `owner` | Argon2id password hash and where it came from |
| `devices` | paired devices: role, token hash, last seen, notification switch and sound |
| `web_sessions` | browser session hashes, 30 days, sliding |
| `pairing_codes` | one-time codes, 5 minutes |
| `radios` | which radios were served and which file holds each |
| `server_settings`, `server_meta` | server-wide settings (e.g. `viewer_can_send`), metadata |

### Secrets

- `server/instance.key` is the root: the Flask secret key, the CSRF key, the public instance id (cookie name) and the at-rest key are derived from it (`app/auth/instance.py`). It is never in a backup.
- Passwords of repeaters, rooms and MQTT brokers and the diagnostics upload token are sealed with AES-256-GCM (`app/storage/secretbox.py`, stored as `enc:v1:...`, bound to their column). 2.x plaintext rows are sealed at the first 3.0 start, then the file is compacted once.
- Tokens, session ids and codes are stored as SHA-256. `app/redact.py` keeps console secrets out of the log and the history.

### Backups and retention

- Nightly backup at `MC_BACKUP_HOUR`, kept `MC_BACKUP_RETENTION_DAYS`; also from the UI. Radio database only.
- Retention (default 90 / 90 / 60 / 30 days for channel messages, DMs, adverts, and echoes + paths + acks) runs daily at 03:30 local time by default and prunes the event log. At 1000 or more deleted rows it also runs VACUUM. Contact cleanup (off until enabled) defaults to 01:00.

### Startup refusal of legacy data

`app/storage/legacy_data.py` stops the start (nothing is touched) when the data directory holds `*.msgs` files and no database with messages, or `.read_status.json` still in place, or `.webui_settings.json` while no database holds settings (with settings there it is only a warning). The log names the files and the way out: start the latest 2.x once, then upgrade.

## Events and realtime

### The bus

`app/events/bus.py`: synchronous delivery on the publisher's thread, in subscription order. A payload is shared, so subscribers do not mutate it. A failing subscriber affects neither the publisher nor the others. A payload whose `owner_only` key (`OWNER_ONLY`) is true (a DM from a repeater, room or sensor) reaches owners only; the key itself is stripped.

| Topic | Published by | Subscribers |
|---|---|---|
| `new_message` | messaging, receive handlers | Socket.IO bridge, notification dispatcher |
| `echo`, `ack`, `dm_delivered_info`, `dm_retry_status`, `dm_retry_failed` | messaging, direct | bridge |
| `pending_contact`, `path_changed`, `device_name` | `DeviceManager` | bridge |
| `device_status` | gateway | bridge, `/api/v1/ws` hub |
| `observer_status`, `log_entry` | observer, log handler | bridge |
| `contacts.changed` | `DeviceManager`, services | contacts-cache invalidation (internal) |
| `sync.event` | database writer, after commit | hub, dispatcher (cache invalidation) |
| `operation.started`, `operation.progress`, `operation.finished` | operation registry | hub |
| `notify` | notification dispatcher | hub |

### Socket.IO (web UI)

`ROUTES` in `app/web/socketio_bridge.py` is the complete list of events the bridge sends. Event names equal the topics; anything else on the bus never reaches a browser.

| Namespace | Server to client | Client to server |
|---|---|---|
| `/chat` | `new_message`, `echo`, `ack`, `dm_delivered_info`, `dm_retry_status`, `dm_retry_failed`, `pending_contact`, `path_changed`, `device_status`, `device_name`, `observer_status` | - |
| `/console` (owner) | `command_response` | `send_command` |
| `/logs` (owner) | `log_entry` | - |

- `/console` is not bridged: `app/main.py` answers `send_command` directly.
- `new_message` carries `notify`, the server's decision; the web UI alerts on `notify.attention` instead of evaluating profiles.
- The transport request needs a credential (`app/web/gate.py`); the web UI's cookie is one, a token must be in the `X-MC-Token` header (the namespace's `auth.token` alone is not enough). Every namespace authenticates again at connect (Socket.IO bypasses Flask's `before_request`): origin by host, then credential, then role.
- `AdmittedOnlyManager` (`app/web/socket_manager.py`): an emit reaches only clients the guard admitted and has not dropped since. python-socketio lists a client in the namespace before its connect handler runs, so do not emit past it. Owner `/chat` sockets join the `owners` room for `OWNER_ONLY` payloads.
- Clients use the default transports and upgrade to WebSocket. **Do not pin polling:** each tab then holds an HTTP connection, browsers allow six per origin, and three tabs once starved every other request (14.7 s instead of 11 ms).

### `/api/v1/ws`

A plain WebSocket with JSON text frames; protocol in the OpenAPI document and `app/api/v1/ws.py`.

| Frame | Direction | When |
|---|---|---|
| `auth` | client | first frame within 3 s when auth is on: `token`, or `csrf` with the session cookie. Not needed, and ignored, when the handshake carried a valid `X-MC-Token` |
| `ready` | server | role, auth mode, ping interval |
| `resume` | client | within 10 s: `cursor` from `/sync` or the last event; optional `mode` (`all`, `notify`) and, in notify mode, `ping_interval` (25..300 s) |
| `event` | server | one `SyncEvent`, replayed and live |
| `caught_up`, `resync_required` | server | end of the replay; unusable cursor |
| `operation` | server, owners | `operation.started`, `operation.progress`, `operation.finished` |
| `operation.result` | server, the client that started it | succeeded, not sensitive |
| `device_status` | server | radio connected or not |
| `notify` | server, live only | a message that alerts; no cursor, not replayed (notify mode: below) |
| `ping`, `pong`, `error` | both / server | keepalive; unexpected frame |

Close codes: 1001 shutdown, 1008 origin, auth or resume timeout, another frame before `auth`, or missing pong, 1009 frame too big, 1011 internal error, 1013 busy, 4001 credential refused or revoked (final for a client: mc-app drops its pairing, so a slow link must never get it), 4008 lagging (resume from the cursor), 4009 the event log changed (resync), 4010 replaced by a newer notify socket of the same device.

**Notify mode** (API revision 3, for a phone's background service): `resume` with `mode: "notify"` gets only alerts, no events, operations or device status. They are not the live `notify` frames of the dispatcher: the handler reads them from the event log with `NotificationBacklog` (the code of `GET /notifications`), the missed ones on resume and then one scan per queued `message.added` (the hub queues positions only, marked `SCAN` for those). So every alert carries the cursor right after its event, and resuming from the newest one gives each alert once. `caught_up` and `pong` carry the cursor too. A notification cursor skips events: it is never a `/sync` cursor. The requested `ping_interval` is set on the simple-websocket server object, which reads it again after each ping (pinned by a test). Only paired devices get a longer ping, and a new notify socket of a paired device closes its older one (4010; by registration order, so two racing sockets never close each other), so a silently dead socket does not hold a slot for twice a long ping interval. A catch-up scans at most 10 backlog pages (about 20000 events, as full mode's 20 `/sync` pages); past that it sends `progress` with the cursor the alerts were sent up to and closes 4008. Cost: one backlog scan per `message.added` per notify socket (a few short SQLite reads on the handler thread), fine for a handful of phones. Unknown `mode` values and bad `ping_interval`s are ignored, as an older server would.

Revision 5 adds two things to notify mode. `caught_up` carries `notify_settings` (`{enabled, sound}`, the client's `notify_enabled`/`notify_sound`); when `WsHub.set_notify_prefs` (both PATCH routes of a device's switches) changes them, notify sockets of that device get a `SETTINGS` queue marker and their handler renders the frame from the state at send time, so racing changes never leave a stale one last. A marker drained before `caught_up` is dropped, since `caught_up` has the state. A resume with `read_markers: true` makes the hub queue `read_marker.moved` as `SCAN` for that socket too, and `NotificationBacklog.page(read_markers=True)` returns the alerts and `read` frames together in `frames`, in log order, each with its cursor; read frames count toward the page limit, so the catch-up bounds (10 pages, `progress`, 4008) still hold. Viewers get read frames only for channels and for DMs `dm_peers(chat_only=True)` returns (chat contacts, shared rooms), never prefix conversations. `GET /notifications` never carries `frames`.

`app/web/ws_hub.py` serialises each event once and offers it to a bounded queue per client (1000). A client that falls behind is closed, not fed with gaps. Only the client's own handler thread sends. Viewers and anonymous clients together get at most half of the long-lived limit.

### Notifications

`NotificationDispatcher` evaluates each incoming message once with `app/domain/notify_rules.py` (mute, profile, DM, own). It lends the decision to the Socket.IO bridge and publishes `notify` for messages that alert. Shared state (profiles, mute, profile per channel) is in the radio database; each paired device has its own switch and sound. A `notify` is not in the event log: a client that was away uses `attention_count` of its conversations. Owner-only messages go to owners, and a room's posts reach viewers only when the room is shared with them.

## Authentication and roles

User guide: [authentication.md](authentication.md); design: [ADR-003](v3/adr-003-server-api-auth.md).

| Credential | Principal | Notes |
|---|---|---|
| `X-MC-Token` header | `token`, role of the device | invalid is a 401, never a fall-back to the cookie |
| cookie `mc_session_<id>` | `session`, always owner | unsafe methods need `X-CSRF-Token` |
| cookie `mc_known_<id>` | nobody | no credential: a browser that logged in before has its own attempt counter at `/login` instead of its address's. Signed with a key of the instance and the password hash, a year, path `/login` |
| none, `MC_DEMO` on | anonymous viewer | may send |
| `MC_AUTH=off` | everyone is owner | ignored in demo mode |

`AuthGuard` (`app/auth/guard.py`) resolves the principal and asks `app/auth/roles.py`, whose tables are keyed on `"<METHOD> <url rule>"`:

| Table | Meaning |
|---|---|
| `PUBLIC` | anyone: pages of the login, health, static, `GET /api/version`, `/api/v1/server`, pairing |
| `VIEWER_READ` | GETs a viewer may make (default deny) |
| `OWNER_READ` | GETs a viewer may not make, listed explicitly |
| `VIEWER_SEND` | writes for viewers when *Viewers may send messages* is on |
| `SELF_WRITE` | writes to the caller's own state, whatever that switch says |
| `TRANSMITTING_GETS` | GETs that go on the air; they need the CSRF value like writes |

Every other write is owner-only. `test_every_get_rule_is_classified` in `tests/test_auth_web.py` fails when a GET route is in no table: adding a route means deciding.

- Until a password exists every non-public request without a principal gets `setup_required`; the setup code or `MC_OWNER_PASSWORD` sets it. `python -m app.auth` resets it from the container.
- Viewers never get channel keys, backups, logs, the console or MQTT broker details; they may DM chat contacts only, because a DM to a repeater runs there as an admin command.
- Revoking a device or session ends its open sockets; the sweeper catches changes made by another process. Login, setup and pairing attempts back off per address and globally, with no hard lockout (`app/auth/ratelimit.py`).
- Demo mode ([demo-mode.md](demo-mode.md)) is the viewer role for anonymous visitors. In the browser, `demo-lock.js` disables what would be refused; that is advisory only.

## HTTP APIs

### `/api/v1`

Contract: [openapi-v1.json](v3/openapi-v1.json), the snapshot of `GET /api/v1/openapi.json`, built by `app/api/v1/openapi.py`. A client starts with `GET /api/v1/server` (features, auth methods); features are tested, not versions. Errors are `{"error": {"code", "message"}}` with the status from `app/api/v1/errors.py`.

| Module | Routes |
|---|---|
| `server.py` | `GET /server`, `GET /openapi.json` |
| `auth.py` | `/auth/pair`, `/auth/token`, `/auth/me`, `/auth/devices`, `/auth/pairing-codes`, `/auth/password`, `/auth/settings`, `/auth/sessions/logout-others` |
| `sync.py` | `GET /sync` |
| `ws.py` | `GET /ws` |
| `radio_guard.py` | `X-MC-Radio` on every write but `/auth/*` |
| `resources.py` | `/conversations`, `/messages`, `/contacts`, `/channels`, `/device` (reads) |
| `sending.py` | `POST /conversations/<id>/messages` (`client_id`: `services/sends.py`), `POST /conversations/<id>/read` |
| `message_details.py` | echoes, resend, `/analyzers` |
| `channels.py` | channel create, delete, share; `/regions` |
| `contacts.py` | contact writes, pending, saved and device paths, `/blocklist` |
| `search.py`, `settings.py` | `/search`; `/settings` |
| `repeaters.py` | `/repeaters` (their requests are operations) |
| `operations.py` | `/operations`, `/capabilities`, cancel |
| `notifications.py` | `/notifications` (missed alerts), `/notifications/settings`, `/notification-profiles`, `PATCH /channels/<id>` |
| `rooms.py` | `/rooms`, login, logout |

Ids: conversation `c:<channel id>` or `d:<64-hex key>`; message `cm:<n>` or `dm:<n>`; never a device slot. An incoming DM stored without a contact (sender never resolved, or deleted since) belongs to the owner-only prefix conversation `d:<12-hex sender prefix>` (revision 4), read from `raw_json.pubkey_prefix` by one SQL expression (`read_model.sender_prefix_sql`, also used by the event map); relinking moves it to `d:<key>` and reports `data.moved` on `conversation.relinked`. Responses come from allow-listed DTOs (`dto.py`), and SQL names its columns, so wire bytes and secrets cannot leak through.

Each area has its own `openapi_<area>.py` and `tests/v1_cases_<area>.py`.

**Writes and the right radio.** A request notes the radio it saw (`Expected` in `services/sends.py`); it is compared again under the send lock right before the packet or command, and inside operations before every command. Radio replies name no command, so writes are read back where the protocol allows it.

To add an endpoint: add the route, its schemas and one `op(...)` in `openapi.py` (or the area's module), its row in `roles.py`, and cases in `tests/test_api_v1_contract.py` (or the area's list). That file checks route parity both ways, role annotations (`x-mc-role`), and every documented response against its schema. Regenerate the snapshot (on the host, the Docker mount is read-only):

```bash
MC_UPDATE_SNAPSHOTS=1 uv run --no-project --python 3.11 \
    --with-requirements requirements-dev.txt python -m pytest -q tests/test_api_v1_contract.py
```

### 2.x API

`app/routes/api.py` keeps 151 routes, nearly all called by the web UI, with their 2.x response shapes, now over the services. They stay until the web UI moves to `/api/v1`; new client features go to `/api/v1`. The contract (status and shape of each route, connected and not) is pinned in `tests/snapshots/api_contract.json`; regenerate it with `MC_UPDATE_SNAPSHOTS=1` on `tests/test_api_contract.py` and review the diff. Every rule needs a case or a reason there. Route by route: [audit-routes.md](v3/audit-routes.md) (stage 1 snapshot). Without a database the routes answer 503.

`fetchJson()` in `app/static/js/fetch-utils.js` is how the pages call them: it returns every outcome in the API's own shape (`{success, error, ...}`), also when a proxy answered HTML instead of the app.

## Web UI

Server-rendered pages (`app/templates/`), vanilla JavaScript, no bundler. The main page (`app.js`) opens the other pages in full-screen iframes.

| Script | Page | Talks to |
|---|---|---|
| `app.js` | main page | 2.x API, `/chat` |
| `dm.js` | direct messages | 2.x API, `/chat` |
| `console.js` | console | `/console` |
| `logs.js` | system log | 2.x API, `/logs` |
| `contacts.js`, `repeaters.js`, `repeater-manage.js`, `path-analyzer.js` | their pages | 2.x API |
| `devices.js` | Devices | `/api/v1/auth/*` |
| `share-tokens.js`, `share-composer.js`, `message-utils.js` | shared | message cards, formats, composer |
| `fetch-utils.js`, `geo-utils.js`, `datetime-utils.js`, `filter-utils.js`, `clipboard-utils.js`, `fab-utils.js`, `i18n-runtime.js`, `demo-lock.js` | shared | helpers |

- **Live updates** come over Socket.IO. `app.js` also runs a 20 s heartbeat that resyncs after a frozen or throttled page, and reloads status every 60 s; `dm.js` rechecks every 60 s.
- **Download size**: `app/web/compress.py` gzips JSON, scripts and styles of 1 KB and more. HTML pages and `/api/v1/auth/*` are never compressed: they carry the CSRF token or other secrets, and a compressed page that also echoes a URL parameter leaks them by its size (BREACH). The chat pages load contacts with `/api/contacts/cached?format=brief`; `full` is for the map, contact management and the Path Analyzer.
- **Offline**: vendor libraries are bundled, and `sw.js` caches assets. Pages are not precached (with auth, `/` may be the login page).
- **Translations**: flat JSON catalogs, merged over English, see [translations.md](translations.md). Never compose an i18n key (`t('a.' + x)`): `scripts/i18n_check.py` cannot resolve it.
- **Path Analyzer**: `GET /api/path-analyzer/messages?days=N` joins messages with their echoes in one query; filters, statistics, map and routes are computed in the browser. An echo's SNR is measured at our receiver, so it counts for the last hop only.

### Share tokens

In-chat sharing of contacts, channels and positions. The formats are fixed by interop (`docs/qr_codes.md` in the MeshCore repository):

| Kind | Wire format | Bytes |
|---|---|---|
| Contact | `<64-hex-pubkey:type:name>` (a compact token, not a URI: a URI would not fit a channel packet) | ~68 + name |
| Channel | `meshcore://channel/add?name=&secret=&region_scope=` | ~96 |
| Location | bare `lat,lon`, six decimals | ~20 |

- `processMessageContent()` escapes HTML first, and escaping, mention and channel-link passes would each break a token. Tokens are lifted out **before** escaping, replaced with private-use placeholders and spliced back last, as trusted markup (each card escapes its own values).
- Cards render into `.message-content` or `.dm-content`, never `.message-meta`, which is rewritten after render.
- Card state and actions come from `window.MCShareHooks`, installed by `app.js` and `dm.js` separately (the DM panel is an iframe). Every hook is optional.
- A bare coordinate needs three or more decimals on both numbers, a valid range, and not `0,0`; matches inside a URL or next to a word character are skipped.

## Support features

**Observer** (`app/observer.py`): every overheard packet goes to the configured MQTT brokers in the meshcore-packet-capture format. `handle_raw_packet()` runs on the loop thread: CPU work and a non-blocking `publish()`, never database or network. One paho client per broker, QoS 0, retained status plus LWT. Brokers are in `observer_brokers`, settings in `app_settings`; changes apply without a restart. The advert scheduler persists its last run.

**Diagnostics capture** (`app/diagnostics.py`): a bounded recording of device traffic into a zip for a maintainer without access to the machine.

- The firmware drops RX-log frames when its queue is full and reports nothing; comparing the device's packet counter with the captured frames turns that into a measurement.
- `record()` appends to a deque, no I/O and no locks; one writer thread owns the files and caps (5 to 60 minutes, 25 MB by default, 10 captures kept).
- It raises the root log level to DEBUG for its duration.
- A capture holds the plaintext of messages received meanwhile. Library secrets, the setup code, channel secrets and broker credentials are masked or left out. Upload is restricted to `share.marwoj.net` and `MC_DIAG_UPLOAD_HOSTS`, over HTTPS, without redirects; the token is never in the code.
- Analysis: `scripts/diag_report.py <capture.zip>`.

**System log** (`app/log_handler.py`): a 2000-entry ring, streamed to `/logs`. Access records of `/socket.io/` and `/api/logs/` are dropped so the stream does not feed itself.

**Watchdog** ([watchdog.md](watchdog.md)): a host service that restarts the container or the USB device on `/health/strict` failures.

## Configuration

Environment variables, read in `app/config.py` unless noted. `.env.example` documents the user-facing ones.

| Variable | Default | Purpose |
|---|---|---|
| `MC_SERIAL_PORT`, `MC_TCP_HOST` / `MC_TCP_PORT`, `MC_BLE_ADDRESS` | serial | transport |
| `MC_DEVICE_NAME`, `MC_CONFIG_DIR` | | fallback name, data directory |
| `MC_DB_PATH`, `MC_SERVER_DB_PATH` | auto | explicit database files |
| `MC_AUTH`, `MC_OWNER_PASSWORD` | on | authentication; headless owner password |
| `MC_PUBLIC_URL`, `MC_TLS_FINGERPRINT` | | pairing QR; origin check |
| `MC_DEMO`, `MC_TRUST_PROXY` | false | demo mode; one trusted proxy hop |
| `MC_DEMO_PROXIES`, `MC_DEMO_CLIENT_IP_HEADER` | | demo-join limit per client behind a proxy |
| `MC_ROOM_RELOGIN_HOURS` | 3 | room auto re-login |
| `MC_BACKUP_ENABLED`, `MC_BACKUP_HOUR`, `MC_BACKUP_RETENTION_DAYS` | true, 2, 7 | nightly backup |
| `MC_DIAG_UPLOAD_HOSTS` | | extra capture upload hosts |
| `MC_LOG_LEVEL`, `MC_AUTO_RECONNECT` | INFO, true | logging, reconnect |
| `FLASK_HOST`, `FLASK_PORT`, `FLASK_DEBUG`, `TZ` | | server |
| `MC_GUNICORN_THREADS`, `MC_MAX_LONG_LIVED` | 192, threads - 88 (at least half) | `gunicorn.conf.py`, `app/web/connections.py` |

Ignored since 3.0: `MC_DEMO_UNLOCK_CODE`, `MC_DEMO_TRUSTED_NETS` (a warning is logged), `MC_ARCHIVE_DIR`, `MC_ARCHIVE_RETENTION_DAYS`. `MC_ARCHIVE_ENABLED=false` still switches off the cleanup, retention and backup schedules.

## Testing

[tests/README.md](../tests/README.md) has the recipes, fixtures and fakes. About 2590 tests (2589 at 53c3675); they need no radio and no running app.

```bash
docker compose -f docker-compose.test.yml run --rm tests            # Docker, Python 3.11
uv run --no-project --python 3.11 --with-requirements requirements-dev.txt python -m pytest
```

- `MC_TEST_AUTH=on` runs the whole suite with auth on and every client signed in as the owner.
- Fakes (`tests/fakes.py`): a scripted `meshcore`, virtual clock, recorded emits, a real loop in a thread. `DeviceHarness` is a connected `DeviceManager` on it.
- Markers (`pyproject.toml`): `characterization` freezes today's behaviour; `pinned_bug("<id>")` asserts behaviour believed wrong, so a red test there may be the fix; `db_on_loop_ok` lets a test block the loop on purpose.
- CI (`.github/workflows/tests.yml`) runs on pushes to `dev` and `v3` and on pull requests; `pip-audit` is advisory.

| Guard | Test file |
|---|---|
| import rules | `test_layering.py` |
| every write has its events | `test_event_coverage.py` |
| every GET is classified | `test_auth_web.py` |
| contracts | `test_api_contract.py`, `test_api_v1_contract.py`, `test_views_contract.py` |
| receive handlers | `test_receive_handlers_golden.py`, `test_receive_handlers_golden_contacts.py`, `test_receive_rooms_golden.py` |
| migrations, writer, legacy refusal | `test_db_migrations.py`, `test_db_writer.py`, `test_legacy_data.py` |
| secrets | `test_secrets_at_rest.py`, `test_secrets_redaction.py` |

## Build, images and updates

- **Dockerfile**: `python:3.11-slim-trixie` (pinned), build packages removed after `pip install`, entrypoint `scripts/docker-entrypoint.sh`, command gunicorn.
- **Compose files**: `docker-compose.yml` builds from source, `docker-compose.image.yml` uses the published image; keep the two in step. The `https` profile adds Nginx Proxy Manager ([https-setup.md](https-setup.md)). `docker-compose.test.yml` runs the tests.
- **Images**: `.github/workflows/docker-publish.yml` builds `linux/amd64`, `linux/arm64` and `linux/arm/v7` on pushes to `main` (`latest`) and `dev` (`dev`), to Docker Hub (`mawoj/mc-webui`) and GHCR (`ghcr.io/marekwo/mc-webui`). `v3` is not published.
- **Updater** (`scripts/updater/updater.py`, a systemd service on the host, port 5050): `source` mode runs `scripts/update.sh` (pull and rebuild), `image` mode runs `update-image.sh`. Version 3 answers only this host and its Docker networks, needs the token from `<data>/server/updater.token` on every request except a bare `/health`, and `POST /update` also needs the `X-MC-Updater` header. Without a token file it refuses. `update.sh` holds a lock on the mc-webui directory while it runs; a stale webhook is restarted by `restart-when-idle.sh`, only under that lock.

## Versioning & Releases

Two identities, deliberately separate. `app/version.py` exposes both, resolved on first use:

| | Source | Looks like | Used for |
|---|---|---|---|
| `RELEASE_VERSION` | `VERSION` file at the repo root | `2.1.0` | What users and testers quote; the git tag; the GitHub release |
| `VERSION_STRING` | git commit date + short hash | `2026.07.26+95d96ec` | Pinning down an exact deploy; what `/api/check-update` compares |

Resolution order: `app/version_frozen.py` (written by `python -m app.version freeze`, which `scripts/update.sh` runs before every rebuild) wins over live git, which wins over the built-in fallbacks. `RELEASE_VERSION` is read from the `VERSION` file and only *overridden* by the frozen file, so a frozen file written before releases existed still yields a correct release number. The container has no git and no `.git`, hence `COPY VERSION ./` in the Dockerfile: without it a plain `docker compose build` would report `0.0.0`.

Both values ship in `GET /api/version` (`release` and `version`), in `GET /api/v1/server` (`version` and `build`) and in the template context (`{{ release }}`, `{{ version }}`). The menu shows the release number first with the build underneath; `#versionText` deliberately still holds the *build* string, because the remote-update poller compares it to detect that the server came back on a new build.

**Cutting a release** (only after the maintainer says so; `dev` carries `X.Y.0-dev` in `VERSION`):

1. On `dev`: drop the `-dev` suffix from `VERSION` (`scripts/release.sh` refuses it), title the pending `docs/whatsnew.md` section `## <version> — <date>` and open a fresh `## Unreleased` above it. Push `dev`
2. Merge `dev` into `main` and push `main` (the script compares it with `origin/main`)
3. On `main`: `./scripts/release.sh --dry-run`, then `./scripts/release.sh`. It validates the number, refuses a dirty tree, a branch other than `main`, an unpushed `main`, or an existing tag, extracts the notes from that whatsnew section, tags `v<version>`, pushes the tag and publishes the GitHub release via `gh`
4. On `dev`: reopen the next `X.Y.0-dev`
5. Deploy as usual (`mcupdate`), which freezes the version into the image

Numbering is SemVer read through an operator's eyes: **MAJOR** when a deploy needs manual action (new env var, migration, breaking config), **MINOR** for new features, **PATCH** for fixes only. 3.0 is a MAJOR release for that reason. Its notes are collected in [release-notes-3.0.md](v3/release-notes-3.0.md) and folded into `docs/whatsnew.md` when it is cut.

Releases start at 2.1.0: the v2 line has been in production since 2026-03-28, and the pre-migration 1.x line preceded it, so 1.x would have been ambiguous. (The `v1` and `v2` archive branches were removed on 2026-08-03; both tips are ancestors of `main`, so that history is still reachable there.) Everything before 2.1.0 is dated but untagged.

## Removed in 3.0

| What | Instead |
|---|---|
| v1 `.msgs` reader and import, `app/meshcore/` | upgrade through the latest 2.x; 3.0 refuses to start on such a directory |
| one-time JSON imports (`.webui_settings.json`, `.read_status.json`), JSONL cleanup | same |
| nightly `.msgs` archive job, `POST /api/archive/trigger` | the archive view reads the database |
| `meshcore-bridge/`, `scripts/check_compat.py` | direct `meshcore` session since 2.x |
| `app/demo_guard.py`, `/api/demo/unlock`, `/api/demo/lock` | the viewer role and **Sign in** |
| Werkzeug as the production server | gunicorn |
| plaintext stored passwords, the updater's `?token=` | sealing, `updater.token` |
| `python-dotenv`, `python-dateutil` | - |
