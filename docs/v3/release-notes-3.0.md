# 3.0 release notes (draft, collected during stage 3)

Kept here rather than in `docs/whatsnew.md` so the regular dev→v3 merges do not
conflict; folded into whatsnew when 3.0 is cut. 3.0 is a **MAJOR** release: the
upgrade needs manual steps.

## Upgrading from 2.x

Read this whole section first. Tested on a copy of a real 2.20.1 data directory
(66 000 messages, 73 MB database): nothing was lost, and with the copy from step 3 the way
back is complete. `<data directory>` below is what step 2 prints.

### Before

1. **Run the latest 2.x once, with the radio connected** (R19). Coming from v1 or an early
   2.x, the old files (`.msgs`, `.webui_settings.json`, `.read_status.json`) are imported by
   2.x only, and v1 messages **only after the radio has connected** (within a minute of the
   start; the log then says `v1 migration result`). 3.0 refuses to start on a directory that
   was never imported: see [If 3.0 does not start](#if-30-does-not-start).
2. **Check the disk.** The data directory is:

   ```bash
   docker inspect mc-webui --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}'
   ```

   The first start needs free space of about **3.5 times the size of the `mc_*.db` file**
   (a backup that stays; the rest is used for a moment by the migration and a compaction).
   Add the full copy from step 3 and, for a git checkout, about 2 GB for the image build.
3. **Stop and copy everything.** This copy is the way back to 2.x. `sudo` matters: the
   files belong to root.

   ```bash
   cd ~/mc-webui
   sudo systemctl stop mc-webui-watchdog     # only if you installed the watchdog
   docker tag "$(docker inspect mc-webui --format '{{.Image}}')" mc-webui-2x:rollback
   docker compose stop
   sudo cp -a <data directory> <data directory>-2x
   cp .env .env-2x
   ```

   The watchdog has to be off from here to step 9. It starts a container you stopped (then the
   copy is of a live database). The first 3.0 start itself it leaves alone: `/health` answers
   during the database upgrade.
4. **Decide about the login.** From 3.0 every page asks for the owner password. Pick one:
   - set it in the browser after the upgrade (step 6): you need a shell on the host to read
     the setup code;
   - or put `MC_OWNER_PASSWORD=...` in `.env` now (at least 8 characters; a shorter one is
     ignored with an error in the log);
   - or `MC_AUTH=off` when a protected proxy of your own is the only way to the server (a
     warning banner stays on every page; not possible in demo mode).

   If they apply, also set in `.env`: `MC_PUBLIC_URL=https://...` behind an HTTPS proxy (the
   address in the pairing QR), `MC_TRUST_PROXY=true` when that proxy is the only way in (port
   5000 bound to `127.0.0.1`): without it every client has the proxy's address and shares the
   login limits; `MC_TLS_FINGERPRINT` only for a self-signed certificate, and
   `MC_DIAG_UPLOAD_HOSTS=host[:port]` for a diagnostics upload server of your own (otherwise
   captures upload only to `share.marwoj.net`). **Demo instances:** remove
   `MC_DEMO_UNLOCK_CODE` and `MC_DEMO_TRUSTED_NETS` (ignored, the log warns); sign in with
   the owner password instead.

### Upgrade

5. Git checkout: `cd ~/mc-webui && ./scripts/update.sh` (or `mcupdate`).
   Docker Hub: `docker compose pull && docker compose up -d`. The compose file you have
   keeps working: the new variables reach the app through `.env`.

   Watch it with `docker logs -f mc-webui`. **Until the database is upgraded the page only
   says so** (503; `/health` answers 200 for up to two hours, so neither Docker nor the
   watchdog takes the upgrade for a hang); then the log says `mc-webui v2 started` (the name
   is a leftover). Measured:
   1 second for 73 MB on an SSD, 4 seconds on a small VM (2 minutes of downtime with the copy and
   the image build); 55 seconds for 73 MB and 7 minutes for 390 MB on a slow
   disk. Do not restart it meanwhile. If it is interrupted, the next
   start carries on: the schema upgrade happens completely or not at all, and no data is lost
   (only a compaction that was cut off is not repeated, see step 12).
6. **Set the owner password** (R13). Open the page; it asks for a one-time setup code:

   ```bash
   docker logs mc-webui 2>&1 | grep "SETUP CODE"
   ```

   or `sudo cat <data directory>/setup-code.txt`. Forgotten the password later:
   `docker exec -it mc-webui python -m app.auth reset-password`.
7. **Reload every open tab and restart the app on your phone.** A page that was open during
   the upgrade stays on 2.x: it shows "Disconnected", cannot send (`setup_required`; the
   typed text is lost), and raises no notifications until it is reloaded and you sign in.
8. **Re-run the updater installer** on the host, or the **Update** button stays off with a
   "reinstall" hint (updating by hand still works). Git checkout:
   `cd ~/mc-webui && sudo ./scripts/updater/install.sh`. Docker Hub install, from the folder
   with `docker-compose.yml`:
   `curl -fsSL https://raw.githubusercontent.com/MarekWo/mc-webui/main/scripts/updater/install.sh | sudo bash`
   (`MC_DATA_DIR=/path` after `sudo`, as in `sudo MC_DATA_DIR=/path bash`, when the data
   folder is not `./data` and the container is not running). It writes
   `<data directory>/server/updater.token`; nothing to restart.
9. `sudo systemctl start mc-webui-watchdog` if you stopped it.

**Menu → Devices → Pair a device** is for the coming native app; today's Android app and the
browser sign in with the owner password and need no pairing.

### After

10. **Keep `server/instance.key` with your backups.** Saved repeater, room and MQTT passwords
    and the diagnostics upload token are encrypted with it; backups made in the web UI do not
    contain it. A database restored without it has no readable passwords (the log says
    `saved password(s) cannot be read`); putting the key back brings them back. The file
    belongs to root (mode 0600): an archive made without `sudo` lacks it.
11. **Old backups still hold plaintext passwords**: the nightly ones made by 2.x (deleted
    after `MC_BACKUP_RETENTION_DAYS`), the `backups/*.pre-v0002.db` copy taken at the first
    3.0 start (the nightly cleanup never deletes it), the copy from step 3, and databases of
    other radios in the data directory until those radios are connected again. Delete them,
    or keep them private, once you no longer need the way back.
12. The first 3.0 start compacts the database once after encrypting the passwords. If the log
    says `Could not compact the database after encrypting` or the start was interrupted there,
    it is not repeated by itself: run **Menu → Backup → Optimize now** once.

### Going back to 2.x

Everything received on 3.0 stays behind with the 3.0 data. Use the copy from step 3:

```bash
cd ~/mc-webui
sudo systemctl stop mc-webui-watchdog        # only if you installed the watchdog
docker compose down
sudo mv <data directory> <data directory>-3.0
sudo cp -a <data directory>-2x <data directory>
cp .env-2x .env
```

Then start 2.x:

- Git checkout: `git checkout v2.20.1`, `python3 -m app.version freeze`,
  `docker compose up -d --build`. `update.sh` does not work on a tag; `git checkout main`
  and `update.sh` take you forward again.
- Docker Hub: in `.env`, `MC_IMAGE=mc-webui-2x:rollback` (the image kept in step 3) or the
  published 2.20.1, `MC_IMAGE=mawoj/mc-webui:2026.11.30-2ea7b01`; then `docker compose up -d`.

If you already re-ran the updater installer, run the one from 2.20.1 again
(`sudo ./scripts/updater/install.sh` in the `v2.20.1` checkout): 2.x does not know the token.

No copy? Use `backups/<name>.<date>.pre-v0002.db`: with the container stopped, move
`<name>.db`, `<name>.db-wal` **and** `<name>.db-shm` away, then copy the backup to `<name>.db`.
A leftover `-wal` file makes the restored database unreadable ("malformed"). An interrupted
start adds no second backup and leaves none that is incomplete (an unfinished one is called
`.part` and is deleted by the next start). Several mean several upgrades: after going back and
upgrading again the newest one is the 2.x database. The newest 3 are kept.

**Do not just start 2.x on the 3.0 data.** It starts without a warning and shows all messages,
but every saved repeater and MQTT password is now the encrypted text, which 2.x uses as if it
were the password (logins time out, brokers refuse). And after a second upgrade to 3.0 the
messages received in between appear in `/api/v1` (apps resync by themselves), channel messages
under the channel their slot holds then, room posts with their authors.

### If 3.0 does not start

The container restarts in a loop. The reason is at the end of a long traceback:

```bash
docker logs --tail 80 mc-webui 2>&1 | grep -A5 -E "Refusing to start|MigrationError|OperationalError|RuntimeError"
```

- `Refusing to start: the data directory ... holds data that mc-webui 3.0 no longer imports`
  lists the files: a `.msgs` file next to a database without messages, `.read_status.json`, or
  `.webui_settings.json` while the database has no settings yet (with settings there it only
  logs a warning). Go back to the latest 2.x (the image or tag named above), start it **with
  the radio connected**, check that the history is there, then upgrade again. A file that 2.x
  left behind although it already ran there (or data you do not need): move it out of the data
  directory, or rename the JSON file to `.json.bak`. The leftover `*.contacts_cache.jsonl`,
  `*.adverts.jsonl` and similar files are no longer deleted at startup; delete them by hand if
  you like.
- `Not enough free space in ... for a backup before the database upgrade`, `database or disk
  is full`, `No space left on device`: free
  space and start again. The data is intact.
- `Instance secret ... is truncated`: restore `server/instance.key` from a copy, or delete it
  and re-enter the saved passwords.

## Release gate: not yet checked live

- Android wrapper: login, session after a restart and background notifications confirmed by
  Marek on the test server behind Nginx Proxy Manager with Basic auth (2026-11-30).
- The updater v3 on a real host: source install, `install.sh` re-run and the Update button's
  API checked 2026-11-30; Docker Hub install and the reinstall hint not.
- The arm/v7 image on real hardware (the Dockerfile builds and the app imports under QEMU,
  2026-11-30; the published multi-arch build has not run), and the NPM HTTPS profile.
- Notification popups (R17): Marek reports browser and wrapper fine (2026-11-30); profile, muted
  and DM cases were not itemised.
- Pairing with a real app (none exists yet); a room's re-login after a radio reconnect.
- `/api/v1` writes: checked on the local radio (2026-12-01): device operations, send with
  `client_id`, echoes, resend, channel and contact lifecycle, search. Not live: DM delivery,
  reboot, radio parameters, approving pending contacts, viewer devices, a radio swap, and
  every repeater operation.
- Room auto re-login after a radio reconnect and the 3-hourly pass (R18), and the
  legacy-data refusal on a real 2.x data directory (R19).

## New

- Built-in login: owner password, 30-day browser sessions, **Menu → Devices** (paired
  devices, pairing QR, password change, sign out other browsers, *Viewers may send
  messages*). Owner and viewer roles. `/api/v1/auth/*` for apps.
  See [authentication.md](../authentication.md).
- **`/api/v1` can do what the app needs** (revision 2 in `GET /api/v1/server`): sends that are
  safe to repeat (`client_id`) and never reach another radio (`X-MC-Radio`), missed
  notifications (`GET /notifications?since=`), message details, echoes and resend, channels
  and regions, contacts, pending contacts, saved and device paths, the block list, own device
  settings and statistics, search, notification profiles, settings, and repeater and room
  administration as owner-only operations. Radio databases move to schema 4 (a backup is
  made first).
- `python -m app.auth reset-password | status | logout-browsers | revoke-tokens`.
- **Notifications decided by the server** (R17): one evaluation of channel mute and
  notification profiles per incoming message. Apps get live `notify` frames on
  `/api/v1/ws` (not replayed after a reconnect; use the new `attention_count` of
  `/api/v1/conversations`), and each paired device has its own switch and sound
  (`/api/v1/notifications/settings`, or the owner on `/api/v1/auth/devices/{id}`).
  Viewers and demo visitors get notifications only for what they may read. New:
  `GET /api/v1/notification-profiles`, `PATCH /api/v1/channels/{id}` (mute, favourite,
  profile). The browser's notification switch stays in the browser.
- **A channel can go by any of the notification profiles** (B16): one that passes is enough,
  also one made later. In the bell menu of Manage Channels from two profiles up; in `/api/v1`
  `notify_profile: "*"` (revision 15, feature `notify_any_profile`). Without any profile every
  message alerts, and the choice stays.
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
- **2.x routes** (web UI and console) changed where they were wrong, their answers keep their
  shape: a channel or join never takes a slot the radio could not read; a setting the radio
  refused is not stored; DM retries stop when another radio is connected, and count a
  Direct (0 hops) path as a known one (direct interval, then the flood fallback unless Keep
  path is on; before: every 60 s, never flooded); deleting a channel
  also deletes its messages stored under other slots; repeater and room sessions end when
  another radio connects; a path change is stored at once; the raw resend waits for a running
  channel send.
- **Update polls** (`/api/messages/updates`, `/api/dm/updates`) also take `POST` with the read
  markers in a JSON body, `{"last_seen": {...}}`, and the web UI uses it: the query of the GET
  grows with every conversation (6 KB with 70) and was refused with 400. The GET stays for older
  pages, up to 64 KB of request head. A viewer may make these POSTs; in a browser they need
  the page's CSRF value like every POST.
- A schema upgrade is one transaction: interrupted, it leaves the file as it was. The backup
  before it is written as `.part` and renamed when complete, and reused by the next start while
  the database still equals it.
- **`/health` during a long database upgrade** answers 200 (`/health/strict` too); everything
  else 503.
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

- Operations (R15, [operations.md](operations.md)): `node_discover rep|sensor` gets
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
- A browser that has logged in before is not delayed by a stranger's wrong passwords from the
  same address (proxy, tunnel); a new device still can be.
- A Socket.IO client must send its token in the `X-MC-Token` header of the HTTP request
  (`auth.token` alone is no longer enough). Browsers are not affected; apps use
  `/api/v1/ws`, where sending the header in the handshake is recommended.
- Socket.IO accepts messages of at most 64 KB and no binary events; `/api/messages` and `/api/dm/messages` return at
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
- **Contact cleanup rebuilt** (T30): it can also forget contacts that are only in the app
  memory, has more filters (distance, no position, heard on one day only, a newer contact of
  the same name), shows a preview to untick from, deletes exactly what is ticked, backs up the
  database first and never touches favourites, contacts with messages or saved paths, My Repeaters, repeaters of saved
  paths or rooms in use. Age goes by when this server last heard the contact.
  `POST /api/contacts/preview-cleanup` and `/api/contacts/cleanup` are removed: use
  `/api/v1/contacts/cleanup(/preview)`. `/api/contacts/cleanup-settings` has a new form.
- **The nightly contact cleanup after the upgrade:** one that went by *Last Advert* goes on
  and deletes at most what it deleted before (both that date and the new one must be old,
  until you save its filters again). One that went by *Last Modified* never worked; it is
  switched off, and the page says so. So is one without a number of days.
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
- The nightly retention no longer holds up every database write for many seconds: deleting
  messages scanned the echoes once per message for lack of an index.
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
