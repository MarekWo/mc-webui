# Direct mode: mc-app connected straight to a radio

- **Status:** accepted by Marek on 2026-12-23 with all five recommendations (last section)
- **Goal:** mc-app talks to a MeshCore companion radio over BLE, USB or IP, with
  no mc-webui server, and keeps as many of the server version's good solutions
  as a phone can carry.
- **Builds on:** [ADR-002](adr-002-protocol-core.md) (Dart core behind
  `MeshBackend`), [feature baseline](feature-baseline.md) (official app 1.52.0).
- **Read for this plan:** MeshCore companion firmware 1.19.0 source, mc-webui
  `v3` at 626e05d, mc-app `main` at afacf33 (beta.23). Measured on hardware in
  D0 (one phone, two radios): see "Result of D0".

## Summary

- Most of it can be done. The app's screens already go through `MeshBackend`,
  so chats, contacts, channels, the route map and the repeater screens are
  reused. The new work is underneath: the protocol, a local store that is no
  longer a copy of the server's, and logic the server does today.
- Everything on Marek's list is feasible, with limits set by the radio
  firmware (next section).
- The main unknown was Android: who owns the radio link while the app is in the
  background, and whether the link survives a night. D0 answered both: the
  foreground service owns it, and it does.
- What cannot be replaced is the server itself: hearing the mesh 24/7, one
  state on several devices, and history from when the phone was away.

## What the radio's firmware dictates

| Fact (firmware 1.19) | Consequence for the app |
|---|---|
| One BLE client at a time; a new TCP client kicks the old one | The official app must be disconnected first. If the radio is the one a paired server uses, the app warns before it connects |
| Since 1.17 some builds serve BLE and Wi-Fi together, but share one message queue and send every reply to both | A radio used by a server and a phone at once is not supported: each would take messages from the other |
| With the phone away, messages wait in the radio's RAM: 256 in most builds, 128 in some, 16 where the build sets nothing. A reboot loses them. When full, the oldest channel message is dropped | Catch-up works, within that size. The app says so |
| Queued messages carry SNR and hop count, but no path, no RSSI and no time of receipt | A route on the map only for messages received while connected |
| The radio removes a message from its queue before the phone confirms it | The app stores each message before asking for the next; a link lost at that very moment can still lose one |
| Packets over 173 bytes are not reported in the RX log (MeshCore #3022) | Long messages have no copies, no route and are missing from the observer feed. "Not heard" must not be shown for them |
| One path per contact on the radio, overwritten whenever a new one arrives | Several paths live in the app, which writes the chosen one before each attempt, as the server does |
| The firmware sends a DM once; retrying is the client's job | The retry engine runs on the phone, so it stops if Android kills the app. State is stored and repaired at the next connection |
| One region scope for the whole radio | The app sets it before every send, under one lock with the send |
| Replies carry no request number | One command at a time, through a single queue |
| Contact deletions are not reported by an incremental sync | A full contact read now and then; 21 s for 350 contacts over BLE on an ESP32, under 1 s over TCP or USB (measured) |

## What can be done

Stage numbers refer to the plan below.

### Marek's list

| Wanted | Verdict | How | Stage |
|---|---|---|---|
| Several radios, easy switching from the start screen | Yes | A "Devices" section next to "Servers", with **+ Add device** beside **+ Add server**. One entry per radio, recognised by its public key, with one history whichever way it is connected (BLE, USB, IP). History opens without a connection | D1-D2 |
| Mobile observer | Yes, while the radio is connected and the phone has internet | Every packet from the RX log goes to the MQTT brokers in the server's format, with the same presets; the login token is signed by the radio. Runs in the background. No packets over 173 B | D4 |
| Same analyzers as in mc-webui | Yes | A settings library on the phone shared by all devices, filled from a paired server (see "Settings shared with mc-webui") | D3 |
| Route of an incoming message on the map | Yes, for messages received while connected | RX log copies matched to the message; the app's route resolver and map are reused | D3 |
| Several paths per contact, retry settings | Yes | The server's engine (current path, saved paths in turn, flood, back to the primary) ported to Dart, with the same settings screen | D3 |
| Images and links | Yes, images need internet on the phone | Already done in the app, unchanged | D2 |
| Search in all channels | Yes, in what this phone has stored | Full-text index in the local database | D3 |
| Notification profiles | Yes | The server's rules (mute, mention, keyword, sender) ported; profiles can come from the server | D3 |
| Everything the official app does | Yes, in steps; exceptions below | See the next table | D2-D6 |

### Official app features

| Area | Features | Stage |
|---|---|---|
| Connection | BLE scan, pairing with PIN, USB, IP, auto-reconnect, background, cached history without a radio | D2 |
| Channels | Public, private, #hashtag, QR and links, region scope, mentions, drafts, unread, byte counter | D2 (scope D3) |
| Direct messages | Delivery status, automatic retry, cancel | D2 simple, D3 full |
| Contacts | List, favourites, details, QR and links, `meshcore://`, adverts heard, auto-add rules, per-contact permissions | D2 |
| Own radio | Name, position, radio presets, power, path hash size, telemetry modes, adverts, reboot, battery, statistics, clock, Bluetooth PIN | D2 |
| Map | Nodes, clustering, filters, phone position | D2 |
| Tools | Trace, ping, discover, telemetry of contacts, resend when not heard | D3 (resend), D5 |
| Rooms | Login, posts, read-only handling | D5 |
| Repeaters | Login, status, telemetry, console, settings, regions, neighbours, owner, clock (paid in the official mobile app) | D5 |
| Local-only | Wi-Fi settings of the radio, identity key export and import, factory reset, position from the phone's GPS, console of the own radio, live RX log | D5 |
| Extras | Config import and export, internet map, line of sight, coverage, quick messages, extra map layers | D6, one by one |

### Kept from the server version, beyond the official app

Notification profiles, several saved paths with rotation, automatic channel
resend, every heard copy with its route, analyzers, observer, search, quoting,
channel favourites, share cards, contact cache larger than the radio's memory,
ignore / block / protect, cleanup with preview, forward-only clock sync,
repeater administration without a fee.

### Not possible, or only partly

| Feature | Why | What is left |
|---|---|---|
| Hearing the mesh while the phone is away | Nothing stores it but the radio's small queue | Queue catch-up; the home server for the rest |
| Route, RSSI and observer data from that time | Not kept by the radio | Hop count and SNR |
| Read state, history and settings shared by several phones | No server between them | Server mode; uploading pocket history to the server stays a later idea |
| Full Path Analyzer, archives, diagnostics, updater, web UI | Server features | A small analyzer over the phone's own history could come in D6 |
| "Not heard" for long messages | Firmware limit | Shown as "cannot tell" |
| Unattended start over USB after a phone restart | Android asks for USB permission | Reconnects when the cable is plugged in |
| iPhone | No iOS build yet | The protocol core is written to allow it |

## How it is built

1. **`mc_protocol`, a pure Dart package:** framing, commands, replies, packet
   parsing and encryption, one command queue, transports behind an interface.
   Tested against a simulated radio and recorded frames, without hardware.
2. **Radio engine:** one per device; owns the link, the queue and the local
   database, and runs retries, echo matching, notification rules and the
   observer. Proposal: it lives in the foreground service's isolate, so it
   survives the screen being closed; the UI reads the database and sends
   commands to it. Today's design (one connection for the UI, one for the
   service) cannot work with a radio that accepts a single client. D0 confirmed
   it: a link held by the UI isolate died when the app was swiped away, one held
   by the service did not.
3. **`DirectBackend`:** the second implementation of `MeshBackend`. Ids keep the
   same format (`c:`, `d:`, `cm:`, `dm:`).
4. **Capabilities:** the backend says what it can do, so a screen hides or
   explains what this connection lacks. Web UI, paired devices and viewer roles
   disappear for a device.
5. **Local store:** its own database per radio (keyed by public key), not an
   extension of the server cache, which is disposable by contract. New: raw
   packets, copies with paths, retry state, saved paths, channels, regions,
   search index, retention. Passwords and channel keys go to secure storage.
6. **Profiles:** devices are a separate list in the app's config, so an older
   build still reads the servers.

Libraries: `universal_ble` (BSD, all platforms), `usb_serial` (BSD, Android),
`mqtt_client` (MIT/BSD), `pointycastle` (MIT). Rejected: `flutter_blue_plus`
(licence terms for commercial use, ADR-001) and `meshcore_dart` (GPL-3.0, does
not fit an MIT app).

**meshcore-open** (MIT, BLE/USB/TCP, active): recommendation is **our own core**,
with meshcore-open as a reference and a source of small, attributed pieces. Its
connection logic is one 412 KB class tied to its own UI state and to
`flutter_blue_plus`, while our rules already exist in Python with tests that can
be reused as vectors.

This changes two rows of ADR-002, which expected a simple retry and no observer
in direct mode; the ADR carries a note.

## Settings shared with mc-webui

The phone keeps one library used by all its devices: **analyzers, notification
profiles, observer brokers, regions**. For each kind the user picks:

- **Own:** edited on the phone.
- **From a server:** choose a paired server; the app copies its settings and
  refreshes them whenever that server is reachable. One way, the server wins,
  read-only on the phone. Unlinking keeps the last copy.

Existing API is enough, with no server change. One exception by design: the
server never gives out broker passwords, so a broker with a password needs it
typed once; the presets log in with a token signed by the radio and need none.

Separately, a one-time **"copy to this radio"** from a server: channels with
their keys and regions (owner only), chosen contacts and their saved paths.

Two-way sync is left out: it needs conflict rules and server work, for settings
that rarely change.

## Stages

Sizes compare the stages with each other (S, M, L). Each ends with something to
try on a phone.

| Stage | Content | Size | Done when |
|---|---|---|---|
| **D0 Trial** (done 2026-12-25: go) | Throwaway app: BLE, USB and IP on two phones; the link held by the background service overnight; reconnect after leaving range, after a radio restart and after swiping the app away; losses in the RX log; largest BLE frame | S | A written go / no-go and a decision on who owns the link |
| **D1 Foundations** (done 2026-12-25) | `mc_protocol` with the simulated radio; device profiles; common session for server and device; capabilities; local database | L | All existing tests pass, servers behave as before, a scripted conversation runs against the simulated radio |
| **D2 Everyday use** (done 2026-12-26) | Start screen with both buttons; add over BLE, USB, IP; contacts, channels, messages, simple retry, map, own radio settings, images and links; notifications (all / mute) in the background | L | A day of normal use instead of the official app, in the dev build |
| **D3 Our advantages** (done 2026-12-26) | Copies and routes on the map, several paths and the full retry, channel resend, region scope, search, notification profiles, analyzers, settings from the server | L | The same message shows the same route in mc-app and in mc-webui |
| **D4 Mobile observer** (done 2026-12-27) | RX log to MQTT, presets, signed token, status, counters, background work, data and battery use measured | M | Packets visible on a public analyzer during a walk with the screen off |
| **D5 Full parity, then the first beta** (done 2026-12-28) | Rooms, repeaters, trace, ping, discover, telemetry, local-only functions, live RX log | L | Every row of the baseline is done or listed as an exception |
| **D6 Extras** | Cleanup, config import and export, offline maps, line of sight, several radios connected at once, Windows and Linux | item by item | Chosen after D5 |

D4 needs D3's packet handling. D5 needs only D2, so it can run alongside D3 or D4
if they touch different files. A phone with Android 14 or later and BLE with an nRF52 radio, not covered by D0,
are tried in D2.

### Result of D0 (2026-12-24/25)

Full report: `d0-link-trial.md` in the PM notes. Galaxy S20 FE (Android 13) with
the battery exemption; Heltec V4 (BLE, TCP) and Xiao nRF52840 (USB), firmware
1.19.0.

- **Go.** BLE held for a 6.2 h untouched night without a loss (whole phone
  98 to 88 %); in 24 h of normal use 12 losses, all repaired without help,
  usually within seconds of the radio being back.
- One service can hold the radio and a server socket together
  (`connectedDevice|remoteMessaging`).
- About 0.5 % of RX log frames missing, packets over 173 bytes included.

What it changes for the design:

1. **Timers do not run on time while the phone sleeps** (a 5-minute one ran every
   25-32 min); incoming frames do wake the app. DM retry, channel resend and
   observer keep-alives must not depend on Dart timers alone. D1 designs this,
   D3 measures it.
2. ESP32 radios cut BLE frames over 173 bytes. The end can be read back in
   nearly every case; otherwise the message is marked as cut.
3. After a reboot the radio queues messages in an older format until the app has
   said its version: both formats must be read.
4. Any reply can be lost without a sign (4-frame send queue on ESP32, from the
   source): every command has a timeout, and none waits forever.
5. USB: an attach filter is needed for unattended reconnects. The price is that
   the app comes to the front when the cable is plugged in.
6. The device info frame carries the Bluetooth PIN: never logged raw.

### Result of D1 (2026-12-25)

On mc-app `main` at 1dc92d4, CI green; dev flavour only, behind a hidden switch.
Design with reasons: `docs/direct-mode-design.md` in mc-app; report
`d1-foundations.md` in the PM notes.

- Built: `mc_protocol` with a simulated radio, the three transports, sessions
  and capabilities common to server and radio, device profiles, a database per
  radio, the engine in the service, a minimal `DirectBackend`.
- Checked: 686 app and 68 protocol tests; server mode on the S20 FE; receiving
  from a Heltec V4 over BLE for about 10 minutes (350 contacts in 23 s).
- Late timers: every deadline is stored and run by whatever wakes the app
  (radio traffic first). A short timed wake lock around a send comes in D2, an
  exact alarm in D3. Without the battery exemption, on a silent mesh in deep
  sleep, exact retries stay impossible, and the app must not promise them.
- Not tried on hardware: sending, direct messages, a lost link, USB and Wi-Fi.

Added to D2: the timed wake lock before the simple retry; screens that ask the
capabilities; the radio's clock set forward only; the pending contacts list;
contacts sorted by the radio's own change time instead of the node's clock.

### Result of D2 (2026-12-26)

All four parts (start screen and devices; contacts, channels, messages; own
radio and notifications; hardware trials) are on mc-app `main` at 4b8d295, CI
green, dev flavour only. Report `d2-everyday.md` in the PM notes.

- Redmi Note 13 Pro 5G with Android 16: a night of 8 h 33 min on battery with a
  Heltec V4 over BLE, link never lost, battery 100 to 98 %. The service also
  starts by itself after a phone restart.
- A direct message was retried on time with the screen off for 6 minutes.
- The same radio over BLE and Wi-Fi is one entry with one history. USB and BLE
  work with the Xiao nRF52840; a first pairing that Android dropped was fixed.
- Mute, block, a new PIN, a wrong PIN, a radio held by another app, an advert
  link and a flood advert were tried on the phone.
- Left for the trials of D3: a normal day with the phone carried in and out of
  range, and the current build on the S20 FE (Android 13). On Xiaomi phones the
  app must be opened once after an update (tester notes).

### Result of D3 (2026-12-26)

On mc-app `main` at c8213ab, CI green, version 1.1.0-beta.1 (versionCode 30)
prepared but not built for Play. Report `d3-advantages.md` in the PM notes.

- Copies and routes on the map, regions per channel, channel resend, several
  saved paths with the full retry and an exact alarm, search, notification
  profiles, analyzers, settings and a one-time copy from a server.
- **Direct mode is in the published build now**: the hidden switch is gone, so
  every build from `main` shows **+ Add device** and needs the new Play
  declaration (drafts in mc-app `docs/release/1.1.0-beta.1.md`). The last commit
  without it is 48322b0; a beta with server fixes only, or a 1.0 with server mode
  only, has to be cut from there.
- **No beta after D3** (Marek, 2026-12-27): the first one comes when direct mode
  is complete, after the observer (D4) and full parity (D5).

### Result of D4 (2026-12-27)

On mc-app `main` at ca701d1. Report `d4-observer.md` in the PM notes.

- The phone publishes to public analyzers with the radio's own signature. A small
  MQTT client of our own instead of `mqtt_client`, because of timers in sleep.
- Walk of about 2 h (S20 FE, nRF52 radio, one hour of it on mobile data): 1103
  packets at the analyzer, longest silence 92 s, Wi-Fi to mobile in 1.9 s.
- About 9.4 MB of mobile data a day for one broker.
- Left: a battery figure from a night off the cable.

### Result of D5 and the first beta (2026-12-28)

On mc-app `main` at 98b4d2b, CI green. **1.1.0-beta.1 (versionCode 30), the first
beta with direct mode, is on Play internal testing** (uploaded by Marek), with the
tester guide on meshcore.marwoj.net/mc-app. Report `d5-parity.md` in the PM notes.

- Rooms, repeaters (status, telemetry, neighbours, console, settings, regions,
  actions), trace, ping, discovery, telemetry of contacts, the own radio's
  console, Wi-Fi, key and factory reset, packets live. Each part was tried on a
  real radio.
- No row of the baseline is missing as a whole; the smaller gaps are listed with
  reasons in section 16 of mc-app `docs/direct-mode-design.md`. Rows marked
  "later" stay for D6.
- An update from beta.23 kept a server's data and settings (S20 FE).
- Remarks on the beta are collected in `test-feedback-1.1.0-beta.1.md`.
- Open: the Play declaration with a video if the Console asks for it; a battery
  figure for the observer; the choice of D6 items.

### Working method

- Work lands on mc-app `main` in small steps with **+ Add device** switched off,
  so betas for the server mode continue and no long-lived branch drifts away.
  Bluetooth and USB permissions stayed in the dev flavour until the end of D3; both flavours have them now.
- One mc-app session at a time per area; D1 is not split between sessions.
- The first beta needs a new Google Play declaration (foreground service type
  `connectedDevice`) with a **video of pairing and connecting inside the app**,
  recorded by Marek.
- Android shows one permanent notification for the service, for servers and
  radios together.

### Main risks

| Risk | Answer |
|---|---|
| The phone's system kills the link in the background (Samsung did that to the notification service without the battery exemption) | Did not happen in D0 with the exemption; other makers and Android 14+ still to be tried; reconnect and queue catch-up |
| BLE frames of 174-176 bytes cut on ESP32 | Confirmed in D0, with a working read-back; a firmware fix can be proposed upstream |
| DM retry late while the phone sleeps | Designed in D1, measured in D3 (see "Result of D0") |
| Retry interrupted halfway leaves a wrong path on the radio | Stored state, repaired at the next connection, as on the server |
| A phone observer reports under the wrong region when travelling | IATA code set per device, shown on the screen, observer off by default |
| Rules drift apart between Python and Dart | Shared test vectors exported from the Python tests |
| Firmware changes the protocol | Version read at connection; unknown frames are logged, never fatal |

## Decisions (accepted 2026-12-23)

| # | Question | Decision |
|---|---|---|
| 1 | Direct mode before or after a production 1.0? | Put 1.0 (server mode) into production first or alongside; direct mode ships as 1.1. D0 and D1 do not disturb the release work |
| 2 | Several radios connected at the same time? | At first one connected radio, next to any number of servers; the engine is built per device, so more can follow in D6 |
| 3 | Settings from mc-webui: one-way from the server, or two-way? | One-way |
| 4 | meshcore-open (roadmap decision 5) | Own core, their code as a reference |
| 5 | Order after D3: observer first, or full parity first? | Observer (D4): it is smaller, and neither the official app's changelog nor meshcore-open's code shows one (checked 2026-12-23) |
