# 3.0 release notes (draft, collected during stage 3)

Kept here rather than in `docs/whatsnew.md` so the regular dev→v3 merges do not
conflict; folded into whatsnew when 3.0 is cut. 3.0 is a **MAJOR** release: the
upgrade needs manual steps.

## Manual upgrade steps

1. **Set the owner password** (R13). After the upgrade every page asks for it. Get the
   one-time setup code from `docker logs mc-webui 2>&1 | grep "SETUP CODE"` (or
   `setup-code.txt` in the data directory), or set `MC_OWNER_PASSWORD` in `.env` before
   upgrading. Forgotten later: `docker exec -it mc-webui python -m app.auth reset-password`.
2. **Behind your own protected proxy and want no login?** Set `MC_AUTH=off` (a warning
   banner stays on every page). Not possible in demo mode.
3. **Demo instances:** remove `MC_DEMO_UNLOCK_CODE` and `MC_DEMO_TRUSTED_NETS` from `.env`
   (ignored, the log warns); sign in with the owner password instead of the unlock code.
4. **HTTPS proxy:** set `MC_PUBLIC_URL` (e.g. `https://mc.example.org`) so the pairing QR
   carries the address the app should use; `MC_TLS_FINGERPRINT` only for a self-signed
   certificate.
5. Back up `server/instance.key` together with your backups if saved repeater and MQTT
   passwords must survive a move to a new machine (R14).

## New

- Built-in login: owner password, 30-day browser sessions, **Menu → Devices** (paired
  devices, pairing QR, password change, sign out other browsers, *Viewers may send
  messages*). Owner and viewer roles. `/api/v1/auth/*` for apps.
  See [authentication.md](../authentication.md).
- `python -m app.auth reset-password | status | logout-browsers | revoke-tokens`.

## Changed

- Demo mode is the viewer role: visitors read and chat without logging in; the console
  and the system log are now owner-only (the read-only console commands are gone for
  visitors); the unlock box became **Sign in**.
- `/api/demo/unlock` and `/api/demo/lock` are removed.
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
