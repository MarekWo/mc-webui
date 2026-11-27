# ADR-003: Server API contract, authentication and realtime channel

- **Status:** accepted by Marek on 2026-11-27 as proposed (single owner,
  per-device tokens, `/api/v1`, plain WebSocket, auth mandatory from 3.0.0
  with the `MC_AUTH=off` escape hatch). Question 2 (may a `viewer` send
  messages) has no proposal and stays open
- **Date:** 2026-11-27
- **Stage:** 0
- **Depends on:** ADR-002

## Context

State of the server today (branch `v3`, 2.20.0-dev):

- **API:** about 7,600 lines of routes in `app/routes/api.py`, unversioned,
  shaped by what the web page needed at the time. No schema.
- **Auth:** none. Anyone who reaches port 5000 controls the radio. The Flask
  `SECRET_KEY` is a public constant. Protection is external (reverse proxy
  with Basic auth, bind to localhost). Demo mode (`MC_DEMO`) is a default-deny
  guard on writes with an unlock code or trusted networks.
- **Realtime:** Socket.IO (python-socketio 5.10, engineio 4.8.1), namespaces
  `/chat`, `/console`, `/logs`, plus polling fallbacks every 20 to 60 seconds.
  Event names in `docs/architecture.md` are out of date; the code is the truth.
- **Per-client state:** language is server-wide; theme is per browser.

mc-app connects from the internet, keeps a local database, and must receive
messages in the background. "Trusted network" cannot survive that.

## Decision proposal

### 1. API shape

A new, versioned, domain-level HTTP API under `/api/v1`, described by an
OpenAPI document kept in the server repository and checked in CI.

- JSON over HTTPS. Resources follow the app's data model (ADR-002):
  `conversations`, `messages`, `contacts`, `channels`, `paths`, `device`,
  `repeaters`, `regions`, `settings`, `operations`.
- **Long operations** (trace, ping, telemetry request, repeater login, CLI
  command) return an operation id immediately; progress and result arrive as
  events. No request blocks on the radio.
- **Sync feed:** `GET /api/v1/sync?since=<cursor>` returns ordered change
  events (message added, echo added, ack, contact changed, read marker moved)
  and a new cursor. The app's local database is built only from this feed, so
  being offline for a week and being offline for a second are the same code
  path.
- **Capabilities:** `GET /api/v1/server` (unauthenticated) returns server
  version, API version, supported features and auth methods. The app uses
  capabilities, not version comparisons, to enable features.
- The existing unversioned `/api/*` stays for the web UI during the refactor
  and is retired route by route as the web UI moves to `/api/v1`. The web UI
  becomes an ordinary client; no private endpoints.

Alternatives considered: GraphQL (flexible, but more machinery than one
developer and two clients need); gRPC (poor fit for a browser client and for
reverse proxies people already run).

### 2. Authentication

**Model: one owner, many devices.** A server instance belongs to the person
who owns the radio (one MeshCore identity). There are no user accounts in
3.0. What is authenticated is each *device* (phone, desktop app, browser).

| Element | Proposal |
|---|---|
| Owner secret | An admin password set at first run (or via env var for headless installs), stored as an Argon2 hash |
| Device pairing | Web UI shows a QR code / short code (valid a few minutes) carrying server URL, a one-time pairing token and the TLS certificate fingerprint. The app scans it and receives a long-lived device token |
| Pairing without a browser | App asks for server URL + owner password, receives a device token. Password is never stored on the device |
| Token | Random 256-bit, stored hashed (SHA-256) server-side. Named per device, with last-seen time, revocable from a "Devices" screen. Sent in a dedicated header (`X-MC-Token`), not in `Authorization`, so that a reverse proxy doing Basic auth in front of the server can keep using `Authorization` for itself |
| Web UI | Login form with the owner password, session cookie (HttpOnly, SameSite=Lax), CSRF protection on writes. A per-instance random `SECRET_KEY` generated at first start |
| Roles | `owner` (everything) and `viewer` (read, and optionally send messages). Demo mode becomes "anonymous visitors get the viewer role", replacing the route-level guard |
| Realtime | The WebSocket authenticates with the same token (first message, not URL query) |
| Upgrade path | An existing 2.x install upgrades to "auth not configured": the web UI demands that a password be set before anything else works. An explicit `MC_AUTH=off` keeps the old behaviour for people who rely on a proxy, with a visible warning |

Transport rules:

- HTTPS is the documented default for remote access. The existing Nginx Proxy
  Manager profile stays the recommended way.
- Plain HTTP is allowed on private address ranges, with a warning in the app.
  Token auth still applies; it stops casual access on a LAN, not a
  man-in-the-middle.
- Self-signed certificates: accepted only when the fingerprint was delivered
  by the pairing QR (pinning). Never "accept any certificate".

Alternatives considered:

- **Reverse-proxy auth only (status quo).** Works for a browser, breaks native
  apps (each proxy differs), and gives no per-device revocation. Rejected as
  the only mechanism. Still supported in front of the built-in one for HTTP
  Basic auth: the app stores optional proxy credentials per server (the
  wrapper already prompts for them) and sends them in `Authorization` next to
  the device token. Proxies that show an interactive login page (Cloudflare
  Access, Authelia) cannot be supported by a native client without their
  service tokens; that limit must be documented.
- **OAuth / OIDC with an external identity provider.** Out of proportion for a
  single-owner home server. Can be added behind the same token model later.
- **Full multi-user accounts.** A MeshCore radio has one identity, so several
  users would all speak as the same node. Deferred until there is a real use
  case (see questions).

### 3. Realtime channel

A plain WebSocket at `/api/v1/ws` carrying the same change events as the sync
feed, each with its cursor. On reconnect the client sends its last cursor and
the server replays what was missed, so the WebSocket is an optimisation of the
sync feed, not a second source of truth. Heartbeat ping every 25 to 30 s.

Why not keep Socket.IO for the app: the Dart client's compatibility with our
server versions is inferred from version tables, not verified; Socket.IO adds a
protocol layer with its own reconnection semantics, which is exactly what the
cursor model replaces; and a plain WebSocket is trivial for any future client.
The web UI keeps Socket.IO until it is migrated, then Socket.IO is removed.

Console and log streaming become event types on the same socket (owner role
only).

### 4. Push notifications

The server gains a notification dispatcher that evaluates the existing
notification profiles server-side (today they are evaluated in Python for
badges and again in JavaScript for popups) and emits `notify` events. Sinks:

- the WebSocket (app in a foreground service: ADR-001 mechanism 1);
- UnifiedPush / ntfy endpoint registered per device (opt-in);
- room for an APNs/FCM relay if iOS is ever built.

One evaluation, on the server, ends the duplicated matching logic.

### 5. Versioning and compatibility

- The API version is in the path. Within `v1` changes are additive only.
- The app declares the minimum API it needs; the server declares what it
  offers. On mismatch the app says which side must be updated.
- The server keeps the release cadence and SemVer of mc-webui. The first
  release with `/api/v1` and built-in auth is **3.0.0** (MAJOR: manual action
  on deploy, namely setting the owner password).
- The OpenAPI file is the contract. A Dart client is generated from it, and
  contract tests run against a real server container in CI.

## Consequences

- Stage 3 (refactor) has a concrete target: services behind `/api/v1`, an
  event log with cursors, an auth layer, a notification dispatcher.
- An event log table with cursors is new persistent state; retention must be
  bounded (clients older than the window do a full resync).
- Security becomes our responsibility: rate limiting on login and pairing,
  token storage, CSRF, security notes in the docs, and an audit before 3.0.
- Stored secrets on the server (repeater passwords, MQTT broker passwords are
  plain text today) should be reviewed in the same pass.
- The Android wrapper and old web clients keep working only against the old
  endpoints while those exist. See ADR-005 for the rollout order.

## Questions for Marek

1. Single-owner server with per-device tokens: accept? Or is a household /
   club server with several named users a goal for 3.0?
2. Should a `viewer` role be allowed to send messages (as demo mode allows
   today)?
3. `MC_AUTH=off` escape hatch for installs behind their own proxy: keep or
   refuse?
4. Must mc-app work through a proxy that adds its own HTTP Basic auth (as the
   wrapper does today)? The proposal says yes, via a dedicated token header.
5. Is 3.0.0 the right moment to make auth mandatory for upgrades, or should it
   be opt-in for one release first?
