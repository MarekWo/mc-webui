# 3.0 release notes (draft, collected during stage 3)

Kept here rather than in `docs/whatsnew.md` so the regular dev→v3 merges do not
conflict; folded into whatsnew when 3.0 is cut. 3.0 is a **MAJOR** release: the
upgrade needs manual steps.

## Manual upgrade steps

1. **Coming from v1 or an early 2.x? Go through the latest 2.x (2.19 or later) first** (R19).
   3.0 no longer imports v1 `.msgs` files or the v2.0 `.webui_settings.json` /
   `.read_status.json`. A data directory that still holds them (a `.msgs` file next to a
   database without messages, `.read_status.json`, or `.webui_settings.json` while the
   database has no settings yet; with settings there it only logs a warning) makes
   3.0 refuse to start: the log says `Refusing to start: the data directory ... holds
   data that mc-webui 3.0 no longer imports` and lists the files; the container exits
   (and restarts into the same message). Install the latest 2.x release, start it once,
   then upgrade again. A file that 2.x left behind although it already ran there (or data
   you do not need): move it out of the data directory, or rename the JSON file to
   `.json.bak`. The leftover `*.contacts_cache.jsonl`, `*.adverts.jsonl` and similar files
   are no longer deleted at startup; delete them by hand if you like.
2. **Set the owner password** (R13). After the upgrade every page asks for it. Get the
   one-time setup code from `docker logs mc-webui 2>&1 | grep "SETUP CODE"` (or
   `setup-code.txt` in the data directory), or set `MC_OWNER_PASSWORD` in `.env` before
   upgrading. Forgotten later: `docker exec -it mc-webui python -m app.auth reset-password`.
3. **Behind your own protected proxy and want no login?** Set `MC_AUTH=off` (a warning
   banner stays on every page). Not possible in demo mode.
4. **Demo instances:** remove `MC_DEMO_UNLOCK_CODE` and `MC_DEMO_TRUSTED_NETS` from `.env`
   (ignored, the log warns); sign in with the owner password instead of the unlock code.
5. **HTTPS proxy:** set `MC_PUBLIC_URL` (e.g. `https://mc.example.org`) so the pairing QR
   carries the address the app should use; `MC_TLS_FINGERPRINT` only for a self-signed
   certificate.
6. **Re-run the updater installer** on the host, or the **Update** button stays off with
   a "reinstall" hint (updating by hand still works). Git checkout:
   `cd ~/mc-webui && sudo ./scripts/updater/install.sh`. Docker Hub install, from the
   folder with `docker-compose.yml`:
   `curl -fsSL https://raw.githubusercontent.com/MarekWo/mc-webui/main/scripts/updater/install.sh | sudo bash`
   (`MC_DATA_DIR=/path` in front of `sudo` when the data folder is not `./data` and the
   container is not running). It writes `<data>/server/updater.token`; nothing to restart.
7. **Keep `server/instance.key` with your backups.** Saved repeater and MQTT passwords and
   the diagnostics upload token are encrypted with it; a backup restored without it loses
   them (re-enter them). Rolling back to 2.x also loses them.
8. **Old backups still hold plaintext passwords**: backups made by 2.x (and the
   `backups/*.pre-v0001.db` copy taken at the first 3.0 start). Delete them or keep them
   private.
9. **Self-hosted diagnostics upload:** add `MC_DIAG_UPLOAD_HOSTS=host[:port]` to `.env`;
   otherwise captures upload only to `share.marwoj.net`.
10. **The first 3.0 start can take a minute or two longer** on a large database: after
   encrypting the saved passwords it compacts the file once (VACUUM) so no old plaintext
   page remains (68 s for a 120 MB database on a Synology bind mount).

## Release gate: not yet checked live

- **Android wrapper** (`it.wojtaszek.mc.wrapper`, WebView + background connection for
  notifications) against a server with auth on: login works in the WebView, the session
  cookie survives app restarts, background notifications still arrive.
- The updater v3 on a real host (source and Docker Hub installs, `install.sh` re-run,
  a 2.x updater refused with the reinstall hint).
- The arm/v7 image on real hardware (the Dockerfile builds and the app imports under QEMU,
  2026-11-30; the published multi-arch build has not run), and the NPM HTTPS profile.
- The web UI's notification popups now follow the server's decision (R17): check in a
  browser and in the Android wrapper that a profile channel alerts on a passing message
  only, a muted one not at all, and a DM always.
- Room auto re-login after a radio reconnect and the 3-hourly pass (R18), and the
  legacy-data refusal on a real 2.x data directory (R19).

## New

- Built-in login: owner password, 30-day browser sessions, **Menu → Devices** (paired
  devices, pairing QR, password change, sign out other browsers, *Viewers may send
  messages*). Owner and viewer roles. `/api/v1/auth/*` for apps.
  See [authentication.md](../authentication.md).
- `python -m app.auth reset-password | status | logout-browsers | revoke-tokens`.
- **Notifications decided by the server** (R17): one evaluation of channel mute and
  notification profiles per incoming message. Apps get live `notify` frames on
  `/api/v1/ws` (not replayed after a reconnect; use the new `attention_count` of
  `/api/v1/conversations`), and each paired device has its own switch and sound
  (`/api/v1/notifications/settings`, or the owner on `/api/v1/auth/devices/{id}`).
  Viewers and demo visitors get notifications only for what they may read. New:
  `GET /api/v1/notification-profiles`, `PATCH /api/v1/channels/{id}` (mute, favourite,
  profile). The browser's notification switch stays in the browser.
- **Room servers** (R18): every room server contact is a resource in `/api/v1`:
  `GET /api/v1/rooms` and `/rooms/{key}` (session state, role, can post),
  owner `PATCH /rooms/{key}` (saved password, auto-login, muted, what viewers may do:
  `hidden` (default) / `read` / `post`), `POST /rooms/{key}/login` (an operation;
  the guest password logs in read-write) and `/logout`. Posts are the room's
  conversation `d:<key>` (`kind: "room"`): `GET /conversations/{id}/messages` with each
  post's `author` (resolved from the signed 4-byte prefix), sending via
  `POST /conversations/{id}/messages` (409 `login_required` / `read_only`). The server
  holds the session: with auto-login and a saved password it logs in again after the
  radio connects and every `MC_ROOM_RELOGIN_HOURS` (default 3; 0 stops only the periodic pass). Post
  timestamps follow the radio clock, since a room drops a post dated before the login. Room posts
  notify with reason `room`; a muted room and the backlog right after a login do not
  alert. Logging out is local to the radio (the room is not told and may keep sending;
  those posts are still stored). The web UI shows rooms
  to owners only, in direct messages, now with each post's author (or the author's key
  prefix when no contact matches).

## Changed
- **`/api/v1`** (R16): versioned API for native clients, described by
  `GET /api/v1/openapi.json` (snapshot `docs/v3/openapi-v1.json`): `/server`, `/sync`,
  conversations, messages, contacts, channels, device, sending, read markers, operations,
  and the live stream `/api/v1/ws`. The 2.x `/api/*` stays for the web UI.
- The web UI no longer evaluates notification profiles itself: it alerts on the server's
  decision carried by each live message (`notify.attention`). Unchanged behaviour: a muted
  channel counts its badge without alerting, a profile channel counts and alerts only for
  passing messages.
- Viewers and demo visitors may DM only chat contacts (a DM to a repeater is run there as
  an admin CLI command), on `/api/dm/messages` too.
- `POST /api/read_status/mark_read` validates `channel_idx` / `conversation_id` and clamps
  timestamps to now + 60 s.
- Behind a proxy without `MC_TRUST_PROXY`, all clients share one address: at most 8
  `/api/v1/ws` connections in total then.

- Operations (R15, [operations.md](operations.md)): `node_discover rep|room|sensor` gets
  replies now (bitmask filter); a refused trace or path discovery says why; `advert_path`
  with no advert heard says so clearly; console telemetry/neighbours wait for a running
  repeater request instead of corrupting it; contact flag changes are stored; new console
  command `ping <name>`.

- The container runs **gunicorn** (gthread, one worker) instead of the
  Werkzeug development server (ADR-006). `docker stop` still takes about a second; the
  log no longer has Werkzeug's per-request lines. 192 threads by default. Live connections (104),
  requests without a login (24) and viewers' requests (16) have limits of their own, so
  that none of them takes the threads kept for the owner. `python -m app.main` remains for
  development.
- **Without a login** nobody receives live data or opens a live connection any more: the
  system log's stream reached connections that were about to be refused, and silent,
  slow or unfinished connections stopped the server. Request bodies are limited (1 MB;
  16 KB where no login is needed). What remains possible without a login and what a
  reverse proxy should do: [authentication.md](../authentication.md#what-the-server-withstands).
- A Socket.IO client must send its token in the `X-MC-Token` header of the HTTP request
  (`auth.token` alone is no longer enough). Browsers are not affected; apps use
  `/api/v1/ws`, where sending the header in the handshake is recommended.
- Socket.IO no longer accepts binary events; `/api/messages` and `/api/dm/messages` return at
  most 1000 messages; private answers carry `Cache-Control: private`; `X-Forwarded-Prefix`
  is ignored (the app never worked under a path prefix); an IPv6 /64 counts as one address.
- With `MC_TRUST_PROXY=true` the Socket.IO Origin check compares with the host the proxy
  reports (`X-Forwarded-Host`), as pages already did.

- Saved repeater and MQTT passwords and the upload token are encrypted at rest (R14);
  the first 3.0 start encrypts the existing ones (log: "Encrypted N stored password(s)").
- Diagnostics captures mask library secrets and the setup code; a capture uploads only
  to allowed hosts over HTTPS, without following redirects.
- The update service (v3) needs a token on every request except a bare liveness check;
  the `?token=` query and `UPDATER_TOKEN` are gone.
- Socket.IO accepts browser connections only from pages of the server itself (by host).

- Demo mode is the viewer role: visitors read and chat without logging in; the console
  and the system log are now owner-only (the read-only console commands are gone for
  visitors); the unlock box became **Sign in**.
- `/api/demo/unlock` and `/api/demo/lock` are removed.
- The nightly v1 `.msgs` archive job and `POST /api/archive/trigger` are removed (both
  copied a file nothing has written since v2; the trigger always answered 500). The
  archive view (`GET /api/archives`, `?archive_date=`) reads the database as before.
  `MC_ARCHIVE_DIR` and `MC_ARCHIVE_RETENTION_DAYS` are ignored. `MC_ARCHIVE_ENABLED=false`
  keeps its wider 2.x effect: no contact cleanup, message retention or backup schedules.
- Removed in 3.0 (R19): the v1 `.msgs` reader and import, the one-time JSON settings
  and read-status imports, the leftover `meshcore-bridge/` and
  `scripts/check_compat.py`, and the unused `python-dotenv` / `python-dateutil`
  dependencies. Without a database the 2.x routes answer 503 instead of reading files.
- With `MC_LOG_LEVEL=DEBUG` the frames sent to the radio are logged with their secrets
  masked (login passwords, remote and device CLI texts, the PIN, secret custom variables,
  channel keys, an imported private key), as in 2.20.0. Received frames are not masked: a
  DEBUG log can still show channel keys, an exported private key or a CLI reply that
  echoes a password.
- Dependencies updated (Flask, Werkzeug, requests, the Socket.IO stack); no known
  vulnerabilities in `requirements.txt` as of 2026-11-30. Two ways to exhaust the server
  over Socket.IO without logging in, and unlimited multipart forms on `/login`, are closed.
- QR codes are drawn without Pillow. **Fixes QR codes on arm/v7 (32-bit Raspberry Pi OS)**,
  broken in the published 2.20.0 image.
- The service worker no longer precaches pages (`/`, `/console`).
- Repeater requests that transmit (status, telemetry, settings, regions, neighbours,
  clock) need the page's CSRF value like writes do; the web UI sends it.
- A 401 never carries `WWW-Authenticate` (the Android wrapper would show a Basic-auth
  dialog).

## Earlier stage 3 items (R1–R12)

See `stage3-r1-r6-handover.md` and `stage3-r7-r12-handover.md` in the stage notes and
the ROADMAP stage 3 row: `docker stop` ~1 s, backup before upgrade, server DB, ERROR
replies to clock/set commands are failures, DM retries survive restarts and can be
cancelled, event log with cursors, stable channel ids.
