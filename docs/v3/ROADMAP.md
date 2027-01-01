# v3 / mc-app — Project Roadmap

Living document, owned by the PM session. Stage sessions report here; the PM
session verifies results before marking a stage done.

## Vision

`mc-app` is the native MeshCore client for Android, Windows and Linux (iOS
later), built around a **home server**: a MeshCore companion radio running
24/7 next to a server with good radio conditions, full history, packet
analytics, MQTT observer and external analyzer links. These are what set
mc-webui apart from every other MeshCore client and they stay the core of v3.

- **Server (working name `mc-server`)** — evolves from the current Python
  backend. Owns the radio, history, analytics, observer. The web UI becomes one
  of its clients.
- **mc-app** — same name on every platform. Hybrid:
  - **remote mode** — connects to the user's server from anywhere (first
    release, where we have no competition);
  - **direct mode** — BLE/USB/TCP to a radio in the user's pocket (later).
    A companion accepts one BLE client at a time, so in practice the two modes
    mean two radios: the home one and the pocket one.
- **Feature baseline:** the official MeshCore app (Android; identical web build
  at https://app.meshcore.nz/, needs a locally connected companion). mc-app must
  not lack anything the official app has, and must beat it on UX and on the
  basics.

## Release sequencing

**Big release (2027-01-01):** mc-webui 3.0 and the production mc-app follow
[release-plan.md](release-plan.md). Marek waits for users' remarks until about
2027-01-08 before releasing. mc-app 1.1.0-beta.2 to beta.4 (versionCode 33) are on
Play internal testing. Accepted by Marek 2027-01-01: **1.1 goes to production first**,
there is no separate 1.0; this replaces points 1 and 2 below.

1. **mc-app 1.0** (the first release is numbered 1.0 although the Play listing
   it updates shows 2.x; decided by Marek 2026-12-01; only `versionCode` must
   keep rising) — client of the server: native notifications, background
   operation, fast and friendly UI, using the existing backend.
2. **mc-app 1.x** — direct mode on a protocol core designed for it from day one.
3. **Later** — sync pocket-radio history to the home server; iOS.

## Stages

| # | Stage | Output | Status |
|---|---|---|---|
| 0 | Vision & target architecture | [feature baseline](feature-baseline.md); ADRs: [001 tech stack](adr-001-client-tech-stack.md) (accepted; notifications on condition of a phone measurement), [002 protocol core](adr-002-protocol-core.md) (accepted), [003 server API & auth](adr-003-server-api-auth.md) (accepted), [004 repo layout & naming](adr-004-repository-layout-naming.md) (accepted), [005 Play listing](adr-005-play-listing-strategy.md) (option A accepted) | **done 2026-11-27** — 001 (stack), 002, 003, 004, 005 (option A) accepted; the stage 4 questions were answered 2026-12-01 |
| 1 | Backend audit against the target architecture | [audit](audit.md) with a backlog for stages 2 and 3 and a proposed module layout; [route map](audit-routes.md) | **done 2026-11-28** — verified by PM; all nine questions answered (audit section 13); defects D1–D10 and quick security items fixed on `dev` (14 commits, pushed) and merged into `v3` |
| 2 | Safety net | pytest runnable everywhere, CI, characterization tests; how to run: [tests/README.md](../../tests/README.md) | **done 2026-11-28**, verified by PM (1615 passed in Docker at cfee4bb) — T1–T14 on `v3`: 611 → 1615 tests, green on the host and in Docker; `create_app(testing=True)`, shared fake radio and clock; retry engine, channel send + echo, every receive handler, 152/154 `/api` methods, migrations from six schema points, read markers and contact sync pinned. `-m pinned_bug` lists the assertions stage 3 is meant to flip. Non-/api routes and health checks pinned too. Not pinned: console router, Socket.IO handlers, archiver jobs, observer MQTT. CI file only (runs once `v3` is pushed) |
| 3 | Backend refactor on `v3` | split god modules, layering, versioned API contract; backlog R0–R19 in [audit](audit.md) section 12 | **done 2026-11-30** (R0–R19; 1615 → 2595 tests, pins 136 → 87 items). First milestone R0–R6 done 2026-11-28 (1653 → 1783 tests, pins 136 → 104, checked live on the local container incl. a radio reboot): R0 [ADR-006](adr-006-server-stack.md) accepted (stack A); R1 `app/domain`; R2 `app/events/bus.py`, Socket.IO one subscriber; R3 `app/radio/gateway.py` + typed failures, bounded shutdown on SIGTERM; R4 versioned migrations (`user_version`, backup before migrate) and 14 repositories behind the `Database` facade; R5 server database `MC_CONFIG_DIR/server/mc-server.db` with a radio registry and swap guard; R6 one writer thread per database, the radio loop never waits on SQLite. **Second milestone R7–R12:** R7 done 2026-11-28 (`app/services/`: device, clock, regions, telemetry; services take the radio facade and raise typed failures, the facade keeps the 2.x dicts; ERROR replies to clock/set/query commands are failures now); R8 done (`services/repeaters.py` + `services/operations.py`: every repeater call is an operation with an id and bus events, settings/region batches out of the routes); R9 done (`services/contacts.py`, `paths.py`, `channels.py`; `app/meshcore/cli.py` deleted); R10 done (`services/messaging.py`: channel send/resend/receive + echo correlation; one `compute_pkt_payload`; pins `new-send-timeout-empty-error` and `new-channel-recv-txt-type-dropped` flipped; live-checked in a browser: send, echoes, resend, incoming); R11 done (`services/direct.py` + persisted `dm_retries`/`dm_ack_codes`: one confirmation function, try/finally path restore, startup sweep, `POST /api/dm/messages/<id>/cancel_retry`; all D11, audit-2-no-finally and audit-11-msg-sent-dead pins flipped; live-checked with a distant contact: delivery after retries, restart mid-retry, cancel); R12 done (radio-DB `events` log with `log_id.seq` cursors, every facade write mapped in `storage/radio_db/event_map.py` and appended in its own transaction, published as `sync.event`; stable channel ids `k<sha256(key)>` and conversation ids `c:`/`d:`; echoes linked to messages; 30-day event window). **Milestone R7–R12 done 2026-11-29**: 1783 → 1921 tests, pins 104 → 92 items. **Third milestone R13–R16 (in progress):** R13 done 2026-11-29 (`app/auth`: owner password with setup code, device tokens + QR pairing, owner/viewer roles keyed on url rules with default-deny viewer reads, CSRF, Socket.IO connect auth, `/login` `/setup` Devices screen, `/api/v1/auth/*`, `python -m app.auth reset-password`; demo mode = anonymous viewers, unlock code retired; `MC_AUTH=on` by default; suite also green with `MC_TEST_AUTH=on`; live-checked: setup, login/logout, console, viewer token, revoke, `MC_AUTH=off`, demo); R14 done (repeater/MQTT passwords and upload token AES-GCM at rest with `server/instance.key`, capture log scrubbing, upload host allowlist, updater v3 with a mandatory token file and a 3.0 server refusing a 2.x updater, Socket.IO origin check). 1922 → 1951 tests, no pins flipped; gunicorn gthread entry point wired (bfac4d4, live: websocket upgrade, `docker stop` 1 s); R15 done (operation registry 1 h / 500 with cancel and caps, cancellable radio calls, one request slot, trace / zero-hop ping / node discovery / path discovery / advert path / telemetry / flags as fields / auto-add policy / companion CLI as operation kinds in `services/capabilities.py`, [operations.md](operations.md)); R16 done (`/api/v1`: errors, `/server`, OpenAPI `docs/v3/openapi-v1.json` with contract tests, `/sync` on the event log, conversations / messages / contacts / channels / device, send + mark read, operations, `/api/v1/ws` with bounded queues and 4008 for a lagging client; security review fixes incl. viewers DMing only chat contacts). **Milestone R13–R16 done 2026-11-29**: 1922 → 2289 tests, pins 92 → 90 items. Live-checked on the local container under gunicorn: login/roles/demo/`MC_AUTH=off`, secrets sealed, `/sync` + `/ws` from a script with a live event, R15 console. **Last milestone R17–R19 done 2026-11-30:** dev→v3 merge of the startup contact fixes (bff3f48); R17 notification dispatcher on the server (`app/domain/notify_rules.py` + `services/notifications.py`: one decision per message, Socket.IO `new_message.notify`, live-only `notify` frames on `/api/v1/ws`, per-device switch and sound in the server DB, `/api/v1/notifications/settings`, `/notification-profiles`, `PATCH /channels/{id}`, `attention_count`; app.js no longer matches profiles); R18 room servers (`services/rooms.py`, radio migration 0002 `rooms` + post author prefix, `/api/v1/rooms` login/logout/settings, posts as `d:<key>` conversations with authors, radio-clock post timestamps, auto re-login, per-room viewer sharing hidden/read/post, room notifications); R19 dead weight removed (v1 `.msgs` reader and import, JSON migrations, `.msgs` archive job, `check_compat.py`, dead methods/listeners/deps; 3.0 refuses a legacy data directory), `docs/architecture.md` rewritten. Security review on R17 and R18, findings fixed. Live-checked on the local container with the radio: notify frames for owner and viewer, room login/posts/authors/sharing/logout with "MarWoj Mobile Observer". 2334 → 2595 tests (after the 5f33602 merge), pins 90 → 87 items. Next: stage 4 (Flutter mc-app); release gate items in [release-notes-3.0.md](release-notes-3.0.md) |
| 3b | `/api/v1` gaps before stage 4 | [comparison with the feature baseline](api-v1-gaps.md); client-safe sends, missed notifications, message details, channels, regions, contacts, paths, own device, search, profiles, settings, repeater operations | **built 2026-12-01** (J1-J9, J11, J12, G1-G9 API; console and log over WebSocket left for later). Radio schema 4. Security review of every area, findings fixed. Live-checked on the local radio except what the release gate in [release-notes-3.0.md](release-notes-3.0.md) lists; repeater operations not live |
| 4 | mc-app Android | first release (remote mode), 1.0 | **4.1 done 2026-12-05**: notification measurement (Galaxy S20 FE, Android 13, One UI 5.1; Oppo, ColorOS 13): the Flutter foreground service passes **with the battery-optimisation exemption** (5.2 h on battery, deep Doze 116 min: 29/29 live, max 0.3 s) and fails without it on Samsung (36/36 delivered via the `/notifications` catch-up, only 2 live, up to 56 min late: Samsung's freezer ignores foreground services; the wrapper's Kotlin service was frozen the same way). Oppo: the service alone is enough. Kotlin fallback not needed. Report: PM side-session notes `stage4-1-notify-spike.md`; spike and evidence in `F:\Dev\mc-app-spike` (local). **4.2 done 2026-12-05**: skeleton in `MarekWo/mc-app` (private, MIT, `main` f242973, CI green, 48 tests): Riverpod, `MeshBackend`, client generated from `openapi-v1.json` at 44a08f8, drift DB per server and radio, QR pairing with proxy Basic auth, offline cold start, background service with the battery-exemption settings route, reconnect on network return, catch-up shown once; checked on the S20 FE against the test server. Server changes asked for: notify-only `/ws` mode, `NotifyFrame.ts` unit, radio key in notify items, the enum value `value` in `RepeaterSettingRead.status`. Report: PM notes `stage4-2-skeleton.md`. **4.3 done 2026-12-06**: mc-app 1.0.0-beta.1 (id `it.wojtaszek.mc.wrapper`, versionCode 7, signed with the published key) uploaded by Marek to Play internal testing, testers not invited yet; sending with safe repeat, delivery states, byte counter, read markers, paging, one MessagingStyle notification per conversation with tap-to-open, full web UI view, wrapper import, release flavour. Battery night on the release build passed every 4.1 criterion (35/35 live, median 1.7 s, app about 0.01 %/h). `MarekWo/mc-app` public since 2026-12-06 (`main` a93965b). Server notes: an open web UI window marks new DMs read at once; DMs from prefix-only senders have no conversation. `/api/v1` revision 3 (notify-only `/ws`) in 6cb1d07, app not using it yet. Report: PM notes `stage4-3-test-release.md`. **4.4 done 2026-12-07**: contacts (search, filters, details, favourite, add by QR/link/key, share, pending and auto-add, paths, cache), map (`flutter_map`, OSM tiles, clustering, filters, phone GPS without Google services), rooms (login/logout), theme choice, background socket on the notify-only `/ws` mode; checked on the S20 FE; battery night 34/34 live, app about 1.3 mAh at most. Betas 2 to 4 (versionCode 8 to 10) on Play internal testing, testers invited by Marek (guide at meshcore.marwoj.net/mc-app). `/api/v1` revision 4 (DMs from prefix-only senders) and the dispatcher fix (330ee34..3f7bcaf) on `v3`. Open: a tile provider with an SLA before a public 1.0; server notes (switch state and read markers in notify mode, contact change feed, `last_advert` clock, auto-add in one place). Report: PM notes `stage4-4-contacts-map-rooms.md`. Next, in this order (Marek, 2026-12-07): **4.4.1 chat parity with the web UI**: mentions shown as highlighted `@[name]`, `@` autocomplete, reply and quote; message actions (reply, quote, details with the echoes and paths the message came by, analyzer links, block sender) opened by a **short tap** on the bubble, no buttons under each bubble; a status line under a message (SNR, hops, route count, hash size, region); avatars or coloured names; composer state (connection, region). No map link or Path Analyzer from the paths list yet (a larger module for later). The API already has these fields (`Message`, `/messages/{id}/echoes`, analyzers, blocklist). **4.4.1 done 2026-12-07**: shipped as 1.0.0-beta.5 (versionCode 11) on Play internal testing, `main` 1e62d3f, 158 tests; checked side by side with the web UI on the S20 FE; also fixed `message.echoes_changed` being ignored by the app's sync. Server notes: chat settings (`quote_max_bytes`) not in `/api/v1`, own echo badge needs `/echoes` per message, channel region not writable from the app, the web UI enlarges digit-only messages, analyzer list has no disabled flag. Report: PM notes `stage4-4-1-chat-parity.md`. Fix after it: a channel deleted on the server stalled the app's sync on a 404 re-read (app b118886, server test ad4cc3c; notes `fix-deleted-channel-sync.md`), shipped as 1.0.0-beta.6 (versionCode 12, aea371b). **4.5 done 2026-12-07** (mc-app aea371b..44abbda, 190 tests, CI green; notes `stage4-5-radio-tools.md`): Radio tab with own radio settings, stats, clock, reboot; trace (with a hop picker by name, key or map) and ping; telemetry of contacts, own radio and repeaters; contact permission flags; repeater login/status/telemetry/clock with "More in the web UI". Checked live on the local tester and on Marek's phone against the test server. Shipped as 1.0.0-beta.7 (versionCode 13, c27670e) on Play internal testing 2026-12-07. Server notes for a later revision: `GET /repeaters` shows sessions of saved repeaters only; repeater requests can take 150 s; `read_at` is a float. Gap list to an Android 1.0 in the report: about 12-18 session-days (channel management, message search and notification profiles are the big items), about 6-9 if search, notification profiles, contact cleanup and path-on-map stay in the web UI view for 1.0; desktop builds after. **Demo box to v3, 2026-12-07:** first switch rolled back after 11 min because every viewer was thrown to `/console` "Owner only" (eager console iframe + frame-buster on the 403 page); fixed on v3 in bdd89b0 and 62cc517 (notes `demo-v3-upgrade.md`, `fix-console-viewer.md`); **second switch done 15:26** (62cc517, 19 s outage, counts identical, demo guard re-checked on all 267 routes, mc-app paired and syncing). The demo now tracks `v3`: `dev`-only pushes no longer reach it. **"Try the demo" live on the demo 2026-12-07** (v3 3d6ea11, `/api/v1` revision 6; notes `try-demo.md`): with MC_DEMO a public `POST /api/v1/auth/demo-device` returns a viewer token without a pairing code (14 days idle expiry, 30 joins per address per hour, 60 demo devices in total), button in mc-app 1.0.0-beta.8 (versionCode 14, 7ed2be9). beta.8's bundle shipped without `libsqlite3.so` and `libfzx.so` (two builds ran at once), so the app could not open its database; replaced by **1.0.0-beta.9 (versionCode 15)**, the same code, working on Play. The release script now refuses a bundle without those libraries, and only one build may run at a time (mc-app bedbccb). Tester guide published with the demo path. **1.0.0-beta.10** (2026-12-08, notes `mc-app-ui-fixes.md`): four UI fixes from Marek (rename a server, jump-to-latest button in chats, repeater count right-aligned on own messages, theme selector labels no longer wrap); on Play internal testing, guide updated. **Revision 7 done 2026-12-08** (v3 7891707..6cbfa1d, notes `v3-api-rev7.md`; test server and demo box deployed): `GET`/`PATCH /settings/chat` (`quote_max_bytes`), `repeaters` on own channel messages (no per-message echo query), `GET /repeaters/sessions` and `/repeaters/{key}/session` for any repeater, demo-join limit behind a proxy (`MC_DEMO_PROXIES`, `MC_DEMO_CLIENT_IP_HEADER`, set on the demo), web UI no longer enlarges "73". Channel region from the app already existed (`PATCH /channels/{id}` since revision 2), so the server has everything stage 4.7 needs. Kept by decision: repeater request timeout (the library ends sooner itself) and shared read markers, also for demo devices (Marek: option A). **4.6 done 2026-12-08** (mc-app 129c491..88fe045, 234 tests; notes `stage4-6-polish.md`): drafts per conversation, share contact / channel / position from the composer, stop DM retries, "both sides must add each other" banner, blocked list with unblock, contact telemetry cache; released as **1.0.0-beta.11 (versionCode 17)**. **4.7 done 2026-12-08** (mc-app 88fe045..d436cb6, 272 tests; notes `stage4-7-channels.md`): native channel management: add a hashtag or private channel, join by QR, link or name + key, join from a #hashtag in a message, share by QR / link, delete, region per channel, chat list search and sort; no server change needed. Released as **1.0.0-beta.12 (versionCode 18)**. **The 1.0 gap list is closed**; Marek then widened the scope before a production 1.0 (see "Before a production 1.0" below). Release work still to do: mc-webui 3.0 itself (users need a v3 server), a map tile provider with an SLA, the store listing and the production track, a testers' feedback round. Server note from 4.6: live DM retry progress has no `/api/v1` event. Open findings: read markers are server-wide, so demo testers share them; with MC_TRUST_PROXY off every tunnel visitor shares one address for the join limit; the app now needs a server at revision 4 or newer |
| 5 | mc-app Windows/Linux | may merge with 4 if one cross-platform stack is chosen | not started |

## Before a production 1.0: differentiators, native or hybrid (Marek, 2026-12-09)

mc-app stays on Play testing until the features that set mc-webui apart are reachable from the app. Survey with API status and sizes: `native-differentiators.md` in the PM notes. "Hybrid" means a server web UI screen opened inside the app (single sign-on from the app's token, deep link to the exact place, app theme and language, back button, checked on a narrow screen).

| Stage | Content | Server |
|---|---|---|
| 4.8a | Image previews in chat for image URLs, keeping the aspect ratio (the web UI stretches portrait images). **Done 2026-12-09** (mc-app 888fe2c, notes `stage4-8a-images.md`; the web UI stretch is a one-line CSS fix in `.message-image-container`) | none |
| 4.8 | Notification profiles and mute, message search, room session switches, paired devices: native. **Done 2026-12-09** (mc-app 888fe2c..9e24dbe, CI green; notes `stage4-8-notify-search.md`). The server decides what the phone announces (one rule set, `notify_rules.py`, for badges, web UI and `notify` frames), so the app only sets mute and profiles | none |
| 4.9 | **A message's route on the map, native** (what the web UI shows on tapping a message's path; Marek uses it all the time), echo paths and trace on the map, discover nearby nodes. **Done 2026-12-10** (mc-app 9e24dbe..863fbd5, 346 tests; notes `stage4-9-route-map.md`): route resolution as pure functions copied from path-analyzer.js (direct-mode ready), compared with the web UI on the phone; shipped as **1.0.0-beta.13 (versionCode 19)**. Server notes for a later revision: `mesh.discover` returns no names or owner info, its result shape is not in the OpenAPI, and echoes have no "decoded" flag (clients guess from hops + SNR) | none (`/messages/{id}/echoes`, contact positions) |
| 4.10 | Hybrid: single sign-on into the web UI view, deep links into the rest of Path Analyzer, full repeater settings / regions / neighbours, contact cleanup, analyzer templates, archives, and the admin screens (observer, diagnostics, log, backups, updater, console) | token to web session exchange, deep-link parameters, narrow-screen fixes |
| 4.10 server | **Done 2026-12-10** (v3 1bb7375..396245e, `/api/v1` revision 8, notes `stage4-10-hybrid-server.md`, contract `docs/v3/web-ui-deep-links.md`): `POST /api/v1/auth/web-session-code` (single-use, 60 s) redeemed at `/auth/app-signin` into a web session with the device's role (at most 3 per device), deep links, `embed=app`, narrow-screen fixes, web UI portrait images no longer stretched. Server DB schema v5 (rollback needs the pre-migration backup). Test server and demo box deployed. No independent security review is recorded in the report | done |
| 4.10 app | Open the hybrid screens from the right places in mc-app with sign-on, theme, language and back navigation. **Done 2026-12-11** (mc-app 863fbd5..7b738aa, 380 tests, CI green; notes `stage4-10-hybrid-app.md`): logout then form-POST sign-on, deep links for every table row, "Web UI tools" list (admin items owner-only), McApp `closed` channel, live theme and language, old behaviour below revision 8; checked as owner and demo viewer, stale owner cookie on a viewer device comes up as viewer. Security review of the server sign-on (`stage4-10-security-review.md`): **F1 medium** (cross-site form POST to `/auth/app-signin` replaces an owner's browser session with a viewer one: forced downgrade, no escalation), F2-F4 low (login CSRF, GET puts the code in proxy logs, global code cap lets demo devices evict others), F5 info (cookie max_age): **server fixes pending** | uses revision 8 |
| rev 9 | **Done 2026-12-11** (v3 e236df5..9396e0f, notes `fix-signin-security.md`, `device-stats-battery.md`; test server and demo deployed, demo copy `/data/pre-rev9-20261211/`): sign-on review findings F1-F5 fixed (cross-site and GET sign-on refused, per-device code cap, cookie lifetimes), `battery_read_at` in `GET /device/stats` with a background battery read every 5 min, `Conversation.favorite` from the contact flag for direct and room. mc-app **1.0.0-beta.14 (versionCode 20)** on Play with Marek's UI notes (battery under 90 %, chat filter, message hits in chat search, channel favourites; notes `mc-app-ui-notes.md`). Open: Marek's phone sign-on check after F1. Still for a later revision: DM retry progress event, `mesh.discover` names and shape, a decoded flag on echoes | done |

Later, native if wanted: the full Path Analyzer (with the analysis moved to the server), full repeater administration, ACL and room administration (no web UI screens exist), live packet view, telemetry history.

**Direct mode (1.x) is coming** (plan accepted 2026-12-23, stages D0-D6, D0 to D5 done 2026-12-28, first beta 1.1.0-beta.1 on Play internal testing, ships as 1.1 after or alongside the server-mode 1.0: [direct-mode-plan.md](direct-mode-plan.md)): USB / BLE / Wi-Fi radios attached to the phone. Native features must keep going through the `MeshBackend` interface, so direct mode can serve them from local data. Hybrid screens are server-only by nature. That is acceptable for history-based tools (full Path Analyzer, observer, archives), but a feature needed without a server must be native.

## Planned after 1.0: native versions of what 1.0 may leave to the web UI view

Marek, 2026-12-07: the 1.0 scope cut is not decided yet. These four items **may** stay in the app's "Full web UI" view for 1.0, but each **must be built natively later**; they are planned work, not dropped. Sizes from the stage 4.5 gap list (`stage4-5-radio-tools.md`).

| Item | Native target | Size |
|---|---|---|
| Message search | search across chats and DMs (`/search` API exists) | M |
| Notification profiles | per-channel all / mentions / none, mention and keyword profiles, per-conversation mute (server API exists) | M |
| Contact cleanup | cleanup tool with preview | M |
| Paths on the map | path viewer on the map, trace result on the map | M |

Unchanged: a map tile provider with an SLA is needed before a public 1.0. Full repeater and room-server administration screens also come right after 1.0 (decision 15).

## Branching

- `v3` was cut from `dev` at 51ba773 (2.20.0-dev). `main` is untouched. `VERSION` is `3.0.0-dev` since the merge of 2.20.0.
- Web UI fixes keep landing on `dev`; `dev` is merged into `v3` regularly
  (dev→v3 is allowed; only main→dev is banned).
- Every v3 stage session works on `v3`, not `dev` — the project CLAUDE.md says
  `dev`, so stage briefs name the branch explicitly.

## Decisions from stage 0

Each ADR ends with its own questions. The ones that blocked later stages:

| # | Decision | Proposal | ADR | Blocks |
|---|---|---|---|---|
| 1 | Client stack | Flutter. **Accepted 2026-11-27** | [001](adr-001-client-tech-stack.md) | stage 4 |
| 2 | Background notifications in 1.0 | Foreground service holding a WebSocket to the user's server; UnifiedPush/ntfy opt-in later; no FCM unless iOS forces it (row 3). **Foreground service accepted 2026-12-01, on condition of the phone measurement, which is the first work of stage 4** | [001](adr-001-client-tech-stack.md) | stages 3, 4 |
| 3 | Is a Google/Firebase dependency ever acceptable? Will mc-app ever be commercial? | No Google services in the Android app; the iOS push path stays open for the iOS stage. Commercial use is assumed possible, so no library limited for for-profit use. **Accepted 2026-12-01** | [001](adr-001-client-tech-stack.md) | stage 4 |
| 4 | Protocol core | Python stays on the server; a Dart core is added in the app for direct mode; one client-side `MeshBackend` interface and one local data model. **Accepted 2026-11-27** | [002](adr-002-protocol-core.md) | stages 1, 3 |
| 5 | Stance on meshcore-open (MIT Flutter client): reuse code, contribute, or independent | Own Dart core; meshcore-open (MIT) as a reference and a source of small, attributed pieces. **Accepted 2026-12-23** | [002](adr-002-protocol-core.md) | 1.x |
| 6 | Auth model | Single-owner server, per-device tokens, QR pairing, owner password for the web UI, `owner`/`viewer` roles. **Accepted 2026-11-27** | [003](adr-003-server-api-auth.md) | stages 1, 3 |
| 7 | Multi-user server (household / club) in 3.0? | No. **Accepted 2026-11-27** | [003](adr-003-server-api-auth.md) | stage 3 |
| 8 | API and realtime | `/api/v1` with OpenAPI, cursor-based sync feed, plain WebSocket; Socket.IO retired after the web UI migrates. **Accepted 2026-11-27** | [003](adr-003-server-api-auth.md) | stages 1, 3 |
| 9 | Auth mandatory on upgrade to 3.0.0, with an `MC_AUTH=off` escape hatch? | Yes to both. **Accepted 2026-11-27** | [003](adr-003-server-api-auth.md) | stage 3 |
| 10 | Repository layout | New `MarekWo/mc-app` repository; server and web UI stay in `mc-webui`. **Accepted 2026-11-27** | [004](adr-004-repository-layout-naming.md) | stage 4 |
| 11 | Server naming | "mc-server" in docs and UI; repository and Docker image keep the name `mc-webui` for 3.0. **Accepted 2026-11-27** | [004](adr-004-repository-layout-naming.md) | stage 3 |
| 12 | mc-app licence, public from day one or not, store title | MIT; private until the first test release, then public; store title "mc-app for MeshCore" from the production rollout. **Accepted 2026-12-01** | [004](adr-004-repository-layout-naming.md) | stage 4 |
| 13 | Play listing | Update the existing listing (`it.wojtaszek.mc.wrapper`), server 3.0 first, legacy fallback for 2.x servers. **Accepted 2026-11-27** | [005](adr-005-play-listing-strategy.md) | stage 4 |
| 14 | Publish wrapper 2.1 to Play now as a probe of the foreground-service review? Drop Android 5 and 6? | Wrapper 2.1 is live: the public Play page showed 2.1, updated Nov 27, 2026 (checked 2026-12-01), so Play accepted the `remoteMessaging` service. minSdk 24 (Android 7+). **Accepted 2026-12-01** | [005](adr-005-play-listing-strategy.md) | stage 4 |
| 15 | Scope of 1.0 | The "1.0" and "1.0 + server" rows of the [feature baseline](feature-baseline.md); room server chat and an offline-capable client stay in 1.0. **Accepted 2026-12-01 with the split in the [baseline](feature-baseline.md) ("Scope of 1.0"): full repeater and room-server administration screens right after 1.0, and a "Full web UI" view in the app for what is not native yet** | [baseline](feature-baseline.md) | stages 3, 4 |

## Criteria for the stage 1 audit (proposed by stage 0)

Audit the backend against the target in ADR-002 and ADR-003, not in the
abstract. For each area report what exists, what blocks the target, and the
size of the change.

1. **Service extraction.** Which domain services can be cut out of
   `device_manager.py` and `routes/api.py` (messaging, DM retry, echo
   correlation, contacts and cache, paths, regions, repeater admin, observer),
   and what they share (locks, globals, the event loop bridge).
2. **API readiness.** Map every existing route to a `/api/v1` resource or mark
   it web-UI-only. List routes that block on the radio and must become
   operations with events.
3. **Event model.** Every place state changes and how it is announced today
   (Socket.IO emit, polling endpoint, nothing). Can each change get a cursor?
   What would an event log table cost in writes?
4. **Auth surface.** Every entry point (HTTP, Socket.IO namespaces, updater
   port 5050, health endpoints, static files), the demo guard, the hardcoded
   `SECRET_KEY`, secrets stored in plain text (repeater and MQTT passwords).
5. **Console-only capabilities** that the baseline needs as structured
   operations: trace, ping, telemetry requests, room server login and
   messages, contact flags, auto-add policy, cancel retry.
6. **Per-client vs server-wide state**: language, notification profiles
   (evaluated in Python and again in JavaScript), read markers, UI settings.
7. **Data model fit**: can messages, echoes, contacts and paths be keyed by
   radio identity so a second radio's history can be merged later?
8. **Testability**: what must change for pytest to run on the host and in CI
   (input to stage 2), and which behaviours need characterization tests before
   the refactor (retry engine, echo correlation, `pkt_payload`).
9. **Dead weight**: `meshcore-bridge/`, dead templates, stale docs (the
   Socket.IO event names in `docs/architecture.md` do not match the code).

## Known facts for the audit (from the PM survey, 2026-11-27)

- God modules: `app/routes/api.py` 7577 lines, `app/device_manager.py` 4331,
  `app/database.py` 1822.
- ~3100 lines of tests, but pytest runs neither on the host nor in the
  container out of the box.
- `meshcore-bridge/` holds only `__pycache__` (v1 leftover).
- "No authentication, trusted network" is a deliberate v2 decision that cannot
  survive remote clients.
- Out of backend scope but pending: `app/static/js/app.js` is 8595 lines.

## Model allocation

| Role | Model |
|---|---|
| PM session | Opus 5.5 |
| Stage 0, audit | Fable 5.2 |
| Refactor, apps | Opus 5.5 |
| Tests, docs, mechanical moves | Sonnet 5.5 |
| Code search subagents | Haiku 5.5 |
