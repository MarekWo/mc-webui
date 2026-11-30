# Demo Mode

Since 3.0 the server has a login (see [Authentication](authentication.md)), so a visitor
who is not signed in sees nothing. Demo mode is for the instance you hand to people you
have never met — to show the project off, to collect feedback, or because Google Play
wants twelve testers who use the app for a fortnight.

With `MC_DEMO=true`, a visitor who is not signed in gets the **viewer** role without
logging in: reading and chatting work, and everything that reconfigures the radio,
deletes data or reaches this server is refused. Visitors see the whole interface, greyed
out where it would bite. You, the owner, sign in with the password as on any 3.0 server.

Everything here is opt-in. Skip this document and nothing about your installation changes.

---

## What it stops

The viewer role is **default-deny** for reads as well as writes: a route a viewer may use
is listed in `app/auth/roles.py`, and a test fails when a new route is in no list. An
endpoint added to mc-webui next month is locked the day it is written, not the day
someone remembers to lock it.

**Refused for a visitor:**

| Area | Examples |
|---|---|
| Device configuration | Name, coordinates, advert location policy, path hash mode |
| Radio | Frequency, bandwidth, spreading factor, coding rate, TX power |
| Device actions | Reboot, advert, flood advert |
| The console and the system log | Both are owner-only since 3.0, including read-only console commands |
| Channels | Create, join, delete, change region scope |
| Contacts | Delete, bulk cleanup, push to device, block, ignore, protect, path edits |
| Repeaters | Login, settings, CLI, reboot, **power off**, stored passwords, and every query that goes out under your login (status, telemetry, settings, regions, neighbours, clock) |
| This server | Update trigger (rebuilds the containers), backups, database vacuum, retention settings |
| External publishing | Observer/MQTT settings and brokers, diagnostics capture and upload |
| Shared preferences | UI language, chat settings, toast notification settings, DM retry policy, analyzer and region registries |
| Secrets | Channel keys (the channel list comes without them, the QR code is refused), repeater passwords, backup downloads, diagnostic captures, the server log |

**Still works:**

- Reading everything — messages, channels, contacts, the map, the path analyzer
- **Sending messages**, in channels and as DMs, and resending. DMs go to chat contacts only:
  a repeater, room server or sensor runs a plain-text DM from a client that is admin on it
  as a command (`reboot`, `password ...`), so visitors, like every viewer, cannot DM them
  and do not see the DM threads with them (list, messages, unread badges, search, live
  updates)
- Marking messages read
- Every preference that lives in the visitor's own browser, because changing it affects
  nobody else: theme, desktop notification permission, the sidebar layout breakpoint,
  whether the quick-access bar is shown, where each item sits (bar or menu), and the
  bar's size, spacing and position

Two of those deserve a note. **Sending is allowed on purpose** — a demo nobody can type
into is not much of a demo — but it does mean visitors transmit from your node, under
your node's name. Channel keys are left out of the channel list and the channel QR code
is refused, so a visitor cannot copy a private channel.

Language is locked because mc-webui stores it server-side: one visitor switching to Polish
switches it for everyone. Theme is not, because that one is per-browser.

---

## Turning it on

Edit `.env` in your mc-webui directory:

```bash
MC_DEMO=true
```

Then rebuild as usual:

```bash
docker compose up -d --build
```

The log says what it decided, once, at startup:

```
Demo mode ON: anonymous visitors are viewers (read, and send messages); the owner signs in with the password
```

`MC_AUTH=off` is ignored in demo mode (the log says so as an error): a demo with auth off
would hand the radio to the internet.

---

## Keeping full access for yourself

Sign in: **Settings → Sign in** at the bottom of the Settings panel, or open `/login`. The
first time, set the owner password with the setup code from the log
([Authentication](authentication.md)). **Settings → Sign out** returns you to the
visitor's view.

### Upgrading a 2.x demo

`MC_DEMO_UNLOCK_CODE` and `MC_DEMO_TRUSTED_NETS` are **retired in 3.0** and ignored; the
log warns while they are still set. Remove them from `.env`, set the owner password once
(setup code or `MC_OWNER_PASSWORD`), and sign in instead of typing the unlock code. Old
unlock cookies no longer mean anything.

---

## What a visitor sees

Locked controls are **greyed out, not hidden**. The instance is shared to show mc-webui
off, and a feature nobody can see is a feature nobody is impressed by — so the Settings
panel still lists every tab and the radio fields still show the real values.

- A yellow **DEMO** badge sits next to the version in the menu, so it is obvious at a
  glance which instance a screenshot or a bug report came from
- A short notice at the top of Settings explains why things are grey
- Clicking a locked control produces a toast rather than a silent no-op
- Advert, flood advert, the console and the system log are removed from the menu and the
  quick-access buttons entirely — a greyed-out floating button reads as broken rather
  than deliberate

---

## Notes

**The frontend is not the guard.** Greying out is a courtesy; the refusal happens on the
server, in one guard in front of every route and at every socket connect. A stale page, a
crafted request or a direct `curl` all get the same 403.

**A demo is public by design.** Visitors read your messages and contacts, because that is
the point of the demo. Do not run a demo on the radio that carries your private
conversations.
