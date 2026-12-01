# Feature baseline: official MeshCore app vs mc-webui

Stage 0 deliverable. The official MeshCore app is the feature baseline for
mc-app: mc-app must not lack anything it has, and must beat it on UX and on the
basics. This document lists what the official app does, what mc-webui does
today, and what that means for mc-app.

- **Official app surveyed:** v1.52.0 (23 Nov 2026), web build at
  https://app.meshcore.nz/, surveyed 2026-11-27.
- **mc-webui surveyed:** branch `v3` at 81b11cb (2.20.0-dev, feature set of 2.19.0).

## How this was built

| Tag | Evidence |
|---|---|
| **O** | Observed in the official web build, 2026-11-27. First disconnected (cached data), then with a Heltec V3 companion connected over BLE, and logged in as admin to one repeater. Read-only: nothing was sent or saved except that login and one status request. |
| **CL x.y** | The app's own changelog, https://app.meshcore.nz/assets/CHANGELOG.md. Versions 1.0.8 to 1.52.0 were read verbatim; references to 1.0.0 to 1.0.7 come from a summarised reading of the same file. The version is where the feature first appears. |
| **FAQ** | MeshCore firmware repository, `docs/faq.md` and `docs/qr_codes.md`. |
| **I** | Inferred (stated absence: no trace in the changelog or in any screen seen). |

mc-webui's side comes from `docs/user-guide.md`, the templates and the route
list (code, not memory). The absences that feed the backend backlog (room
chat, trace, ping, contact telemetry, contact favourites, auto-add policy,
cancel retry) were re-checked by searching the route decorators: no such
routes exist.

Not observed, changelog only: room server chat, sensor nodes, ACL editing,
region editing, the Android/iOS notification behaviour, the in-app purchase
screen, USB and Wi-Fi connections.

## Facts about the official app that shape the plan

- **It is a Flutter app** (CL 1.48 "updated from flutter v3.29.0 to v3.44.9";
  the web build is a stock Flutter web bundle). One codebase ships Android,
  iOS, Windows, macOS, Linux and web.
- **Closed source, free, one paid item.** "Remote Management" (admin of
  repeaters and room servers over RF) is an in-app purchase on Android and iOS
  with a 10-second wait screen otherwise (CL 1.19, FAQ). In the web build the
  admin login worked without a purchase prompt (O).
- **It is a direct-mode app only.** It talks to one companion over BLE, USB or
  Wi-Fi/TCP. When the phone is out of range of the radio nothing is received;
  history is whatever the phone saw. There is no server, no account, no sync
  between devices. That is the gap mc-app 1.0 fills.
- **Offline behaviour is good.** The last database opens without a radio:
  chats, contacts, channels, map and the Tools menu all work disconnected (O,
  CL 1.22, 1.24, 1.43).
- **Android background** is a foreground service with a persistent notification
  (CL 1.13), fixed several times since (CL 1.18, 1.32, 1.45).
- **About 25 UI languages**, Polish since CL 1.42.
- **UI model:** four bottom tabs (Chats, Contacts, Channels, Map), search bar on
  every list, `⋮` item menus, heavy use of long-press, settings as a long list
  of sub-screens (O).

## Priority key

| Priority | Meaning |
|---|---|
| **1.0** | Must be in mc-app 1.0 (remote mode). |
| **1.0 + server** | Must be in 1.0 and the server lacks it today: backend work for stage 3. |
| **later** | After 1.0. Not needed to match the daily-use experience. |
| **direct** | Only meaningful with a radio attached to the client. Arrives with direct mode (1.x). |
| **ours** | mc-webui has it, the official app does not. Keep and show it off. |

In remote mode "the device" is the home radio owned by the server, so a device
feature counts as 1.0 only where it makes sense to drive the home radio from a
phone.

### Scope of 1.0 (Marek, 2026-12-01)

The priorities in the tables below stand, except:

- **Section 8 (remote management):** native in 1.0 are only login, status and
  telemetry. Settings forms, regions, neighbours, command line, passwords and
  room server administration follow right after 1.0; their API exists.
  The lost-reply behaviour of settings batches is to be fixed on the server first.
- **Console (local command line, section 7)** stays in the web UI for now.
- **"Full web UI" view:** mc-app replaces the wrapper on Play, so it opens the
  server's web UI for everything not native yet (Path Analyzer, console, logs,
  observer, backups, updates, diagnostics, repeater settings). The view must
  allow logging in to the web UI. It is also the fallback for 2.x servers.

Room chat and the offline cache stay in 1.0. The first test release comes after
pairing, sync, conversations and notifications.

## 1. Connection and platforms

| Feature | Official app | mc-webui today | Gap / advantage | Priority |
|---|---|---|---|---|
| Platforms | Android 7+, iOS 15+, Windows, macOS 12+, Linux, web (CL 1.8, 1.25, 1.37, 1.48) | Any browser; PWA; Android WebView wrapper on Play | Native app on desktop is new for us | 1.0 Android, then Windows/Linux |
| Connect to a home server | None | The whole product | Our core | **ours** / 1.0 |
| BLE to a companion | Scan, bond, PIN, auto-reconnect, background (O connect screen; CL 1.0.9, 1.11, 1.32) | Server-side only (container owns the radio) | Client-side BLE missing | direct |
| USB serial | Web (CL 1.9), Android (1.37), desktop (1.44) | Server-side only | Same | direct |
| Wi-Fi / TCP | Android/iOS (CL 1.11), history (1.35), auto-reconnect (1.44) | Server-side only | Same | direct |
| Connect screen with BLE / USB / Wi-Fi tabs, remembers last type | O, CL 1.37, 1.40 | Server address form (wrapper), up to 6 recent servers | Needs a server picker with history | 1.0 (server form), direct (tabs) |
| Onboarding / first-run setup, setup by deep link or QR | CL 1.45, 1.52 | Address form only | Pairing by QR fits the auth design (ADR-003) | 1.0 |
| Works without a connection (cached history) | O | No: the page needs the server (PWA shell only) | Needs a local cache in the client | 1.0 |
| Sync progress / connection state in the app bar | O ("Rozłączono", battery, device name), CL 1.25 | Status indicator in navbar | Parity | 1.0 |
| Bluetooth PIN, Wi-Fi SSID/password of the companion | O (settings entries), CL 1.11, 1.50 | None | Local-radio provisioning | direct |

## 2. Messaging: channels

| Feature | Official app | mc-webui today | Gap / advantage | Priority |
|---|---|---|---|---|
| Public channel, private channels, #hashtag channels | O, CL 1.5, 1.28 | Yes, plus an all-zero key guard | Parity | 1.0 |
| Add / share channel by QR or link, with region scope attached | CL 1.5, 1.47, 1.48 | QR and key; share cards carry the scope | Parity | 1.0 |
| Channel list: search, sort by recent or A-Z, unread badges | O, CL 1.23, 1.36 | Sorted by latest, badges, favourites (pinned) | We have favourites, they have A-Z sort and search | 1.0 |
| Unified Chats tab (channels and DMs in one list, unread filter, new chat button) | O, CL 1.52 | Channels and DMs are separate pages | Navigation gap | 1.0 |
| History kept for deleted contacts and channels | CL 1.52 | Deleting a channel wipes its history | Gap | later |
| Message bubbles with avatars, coloured names, date dividers | O, CL 1.6, 1.15, 1.27 | Bubbles; no avatars | UX gap | 1.0 |
| Unread divider, open at oldest unread | O (setting), CL 1.27, 1.40, 1.52 | Yes (divider, scroll to first unread) | Parity | 1.0 |
| Mentions: type `@`, long-press to reply, highlight when tagged | CL 1.27, 1.44 | Reply inserts `@[name]`, mention badges | Parity; add `@` autocomplete | 1.0 |
| Quote | None found (I) | `>` quote with configurable length | Advantage | **ours** / 1.0 |
| Hops and path-hash size under a message | O, CL 1.36, 1.43, 1.51 | SNR, hops, copies heard, hash size, region | We show more | 1.0 |
| "Heard N repeats", list of repeaters, full path on tap | CL 1.16, 1.18.1, 1.21 | Every echo listed, path copy, link into Path Analyzer and external analyzers | Advantage | 1.0 |
| Resend when no repeats heard | CL 1.35 | Resend of the same packet (fw 1.16+) | Parity | 1.0 |
| Region scope per channel, default scope, unscoped send | O (default scope field), CL 1.38, 1.43, 1.44 | Region registry, per-channel override, default pushed to firmware | Parity | 1.0 |
| Region name on received messages | O (setting), CL 1.49 | Yes, for locally known regions | Parity | 1.0 |
| Discover regions from nearby repeaters | O (Tools), CL 1.39, 1.45 | Console `req_regions` only | GUI gap | later |
| Byte counter that accounts for name and scope | O ("0/135"), CL 1.16, 1.42 | 140-byte counter | Check ours accounts for scope (10 bytes) | 1.0 |
| Clickable URLs, e-mails, coordinates, #hashtags | CL 1.19, 1.28, 1.38, 1.44 | URLs, image previews from URLs, share cards | Add e-mail, coordinates, hashtag links | 1.0 |
| Share contact / channel / position from the composer | O (⊕ button), CL 1.44, 1.47 | Yes (＋ composer, share cards with actions) | Parity, our cards do more | 1.0 |
| Drafts saved per conversation | O (setting), CL 1.33 | None | Gap | 1.0 |
| Quick (canned) messages | CL 1.51 | None | Gap | later |
| Search in messages | CL 1.43 | Global full-text search (FTS5) across channels and DMs | Advantage (server-side, whole history) | 1.0 |
| Per-channel notifications: all / mentions / none | O (item menu), CL 1.15, 1.27 | Off / every message / profile with mention, keyword and sender rules | Advantage | 1.0 |
| Block a channel sender, blocked list | CL 1.18, 1.33 | Block by key and by name | Parity | 1.0 |
| Channel settings: rename, participants list | O (item menu), CL 1.33, 1.46 | None | Gap (participants can be derived from history server-side) | later |
| Retention / auto-delete per channel | CL 1.46 | Global retention, daily archives browsable by date | Different model; ours keeps everything | **ours** |
| Edit (copy back to composer) | None found (I) | Yes | Advantage | 1.0 |
| Message deletion | Delete with confirmation (CL 1.4.1) | None | Gap | later |
| Reactions, images, voice, threads | None (I) | None | Neither | not planned |

## 3. Messaging: direct messages and rooms

| Feature | Official app | mc-webui today | Gap / advantage | Priority |
|---|---|---|---|---|
| DM with delivery status | O, CL 1.4 | Pending / delivered (SNR, route, hops) / unknown / failed | Parity, ours shows the route | 1.0 |
| Auto-retry: N direct then N flood, configurable | O (4 + 4), CL 1.4, 1.51 | Four-scenario engine incl. rotation through saved paths, grace period, live "attempt n/N" | Advantage | 1.0 |
| Cancel retries | CL 1.51 | None | Gap | 1.0 + server |
| Force direct or flood for one message (long-press Send) | CL 1.21 | Per-contact "keep path"; no per-message choice | Small gap | later |
| Multi-ACK setting | O, CL 1.22 | Shown in device info, not settable in GUI | Gap | later |
| "Mark delivered faster" | O (setting), CL 1.36 | n/a (server correlates ACKs) | n/a | n/a |
| Banner: both sides must add each other | CL 1.51 | None | Cheap UX win | 1.0 |
| Room server chat (posts, offline cache, notifications, read-only handling) | CL 1.3, 1.31; notification setting seen (O) | **None**: login/msg from the console only | **Largest messaging gap** | 1.0 + server |
| Sensor alert messages in chats | CL 1.52 | None | Gap | later |
| Remote CLI between companions (fw 1.18) | O (contact permission), CL 1.50 | Console `cli`, Remote CLI badge, labelled refusals | Parity | later |

## 4. Contacts

| Feature | Official app | mc-webui today | Gap / advantage | Priority |
|---|---|---|---|---|
| Contact list with search, type filter, favourites filter, last heard, path | O | Yes, plus capacity counter and activity dots | Parity | 1.0 |
| Item menu: details, share, set path, reset path, ping (0-hop), trace path, delete, favourite | O | Details, paths, delete; no ping, trace or favourite in GUI | Gaps listed below | 1.0 |
| Favourites | O, CL 1.16 | Console `change_flags` only | GUI gap | 1.0 + server |
| Custom contact name, avatars (initials, emoji, colour) | O, CL 1.15, 1.26 | None | Gap | 1.0 (avatars), later (custom names) |
| Contact details: key, type, position, distance, path hash size, quick actions, view on map | CL 1.9, 1.10, 1.18, 1.29, 1.41 | Contact info modal | Mostly parity; add distance | 1.0 |
| Discover list (recent adverts), map, filters by type / hops / hash size, multi-select | O (menu), CL 1.10, 1.30, 1.38, 1.43 | Pending list with filters and batch approve/ignore, unlimited DB cache of every advert | Advantage: ours persists on the server and is not limited to "while connected" | 1.0 |
| Auto-add all / selected types / max hops / overwrite oldest | O | Manual approval toggle, auto-ignore, suppress notifications | Per-type and max-hop auto-add missing | 1.0 + server |
| Two-tier contacts (device + unlimited cache), push to device / move to cache | None | Yes | Advantage | **ours** / 1.0 |
| Protect / ignore / block, cleanup tool with preview, scheduled cleanup | Purge all, keep favourites (CL 1.12, 1.32) | Yes | Advantage | **ours** / 1.0 |
| Add contact: QR scan, link, clipboard, manual key | O (menu), CL 1.0.8, 1.6, 1.30, 1.34 | URI paste, QR scan (https only), manual key | Parity; native camera removes the https limit | 1.0 |
| `meshcore://` deep links from other apps, system camera | CL 1.47 | None (web) | Native-only feature | 1.0 |
| My contact QR / share link, share as zero-hop advert | O (menu), CL 1.6 | QR and URI | Parity | 1.0 |
| Per-contact permissions: telemetry, location, environment, remote CLI | O (settings), CL 1.12, 1.50 | Console `change_flags` only | GUI gap | 1.0 + server |
| Bulk export / import contacts, export discovered as JSON | CL 1.26, 1.42 | Console single-contact export/import | Gap; partly covered by server backups | later |
| Contacts-full notification | O, CL 1.38 | Capacity counter with colours | Parity enough | later |

## 5. Paths and diagnostics

| Feature | Official app | mc-webui today | Gap / advantage | Priority |
|---|---|---|---|---|
| Set / reset contact path with 1/2/3-byte hashes | O, CL 1.0.3, 1.41 | Yes, plus several saved paths per contact, primary, reorder, map picker | Advantage | 1.0 |
| Path viewer with map, copy path / reverse path | CL 1.34, 1.47, 1.52 | Route popup, copy, Path Analyzer map | Parity | 1.0 |
| Trace path: manual list, on map, SNR per hop, auto return path | O (Tools), CL 1.7, 1.40, 1.49 | Console `trace` only | **GUI gap** | 1.0 + server |
| Zero-hop ping of repeaters | O, CL 1.9, 1.42 | None in GUI | Gap | 1.0 + server |
| Discover nearby nodes (with owner info) | O (Tools), CL 1.34, 1.47 | Console `node_discover`; repeater neighbours discover | GUI gap | later |
| RX log (live packets, decoded) | O (Tools), CL 1.33 | Diagnostic capture to file, System Log, observer feed; no live packet viewer | Gap in live view, advantage in capture | later |
| Realtime noise floor | O (Tools), CL 1.38 | Noise floor in Device Stats | Small gap | later |
| Line-of-sight tool with elevation | O (Tools), CL 1.24 | None | Gap (works offline of the radio; needs elevation data) | later |
| Antenna coverage tool, layers import/export | O (Tools), CL 1.25, 1.28 | None | Gap | later |
| Debug logs screen | O, CL 1.14 | System Log viewer (live) | Parity | later |
| Path Analyzer (routes, repeaters, segments over days of history) | None | Yes | Advantage | **ours** |
| External packet analyzer links | None | Yes (Letsmesh, custom templates) | Advantage | **ours** |
| Multi-path DM routing with rotation | None | Yes | Advantage | **ours** |

## 6. Map and location

| Feature | Official app | mc-webui today | Gap / advantage | Priority |
|---|---|---|---|---|
| Map of contacts with labels and last heard | O | Leaflet map, cached contacts toggle | Parity | 1.0 |
| Clustering, search, filter by favourites / type | O | None of these | Gap | 1.0 |
| Tile layers: OSM, OpenTopo, Esri satellite, NZ topo | O (layers button), CL 1.5, 1.12, 1.24 | OSM only | Gap | later |
| Jump to phone GPS position | O, CL 1.51 | None | Native feature | 1.0 |
| Set own position: map long-press, lat/lon, GPS mode | O, CL 1.9, 1.12 | Lat/lon with map picker | Parity for a fixed home radio | 1.0 (picker), direct (GPS mode) |
| Share position in adverts (with confirmation) | O, CL 1.18.1, 1.36 | Yes (`advert_loc_policy`) | Parity | 1.0 |
| Internet map: browse public nodes, upload self/contacts, adopt radio settings | O (menu), CL 1.7, 1.10 | None | Gap; third-party service | later |
| Offline map tiles | None (I) | None | Chance to lead | later |
| Bad-coordinate filtering | CL 1.46 | Yes | Parity | 1.0 |

## 7. Own device (radio) settings

| Feature | Official app | mc-webui today | Gap / advantage | Priority |
|---|---|---|---|---|
| Name, public key, position | O | Yes | Parity | 1.0 |
| Radio: preset picker, frequency, BW, SF, CR, TX power | O | Yes (regional presets) | Parity | 1.0 |
| Default path hash size, default region scope | O | Yes | Parity | 1.0 |
| Companion repeat mode | O (checkbox), CL 1.40 | None | Gap | later |
| Battery, storage used, channel and contact counts, model, firmware | O | Device Info and Stats tabs (more counters) | Parity | 1.0 |
| Own telemetry view (battery, temperature) | O, CL 1.16 | Console `self_telemetry` | GUI gap | 1.0 + server |
| Telemetry permissions: nobody / everyone / selected contacts, for base, location, environment | O | None in GUI | Gap | 1.0 + server |
| Send advert: zero-hop, flood, copy to clipboard | O | Zero-hop and flood | Parity | 1.0 |
| Reboot | O | Yes | Parity | 1.0 |
| Local command line (fw 1.18+) | O, CL 1.50 | Full console with history and transcript | Advantage | 1.0 |
| Identity key import/export | O, CL 1.0.4, 1.17 | None | Sensitive; local-radio operation | direct |
| Config import/export (JSON), app database export | O, CL 1.11, 1.43, 1.50 | Server backups (nightly, download) | Different model; ours is automatic | later (official JSON import) |
| Factory reset, clear data | O, CL 1.20 | None (deliberately) | Dangerous remotely | direct |
| Buzzer alerts (fw 1.19+) | CL 1.51 | None | Gap | direct |
| Clock handling | Uses app clock; experimental companion-clock options (O) | Automatic forward-only sync from the host, labelled clocks | Advantage | 1.0 |

## 8. Repeaters, room servers, sensors (remote management)

| Feature | Official app | mc-webui today | Gap / advantage | Priority |
|---|---|---|---|---|
| Login as admin or guest, remember password, direct or flood login | O, CL 1.1, 1.23 | Yes; passwords stored on the server | Parity. Ours is free, theirs is paid on mobile | 1.0 |
| Resume session without login | O ("Wznów sesję"), CL 1.48 | Saved password pre-filled | Parity enough | 1.0 |
| Status: battery, clock, uptime, airtime, RSSI/SNR, noise floor, packet counters, RX errors, queue | O | Yes | Parity | 1.0 |
| Manual status fetch to save airtime | O, CL 1.20 | Fields read on demand, cached values | Parity | 1.0 |
| Command line with help list and history | O, CL 1.3, 1.48 | Yes, quick chips, per-repeater history | Parity | 1.0 |
| Settings forms: name, radio, owner info, advert intervals, position, clock sync, repeat, network (hash size, region) | O | Yes, each field reports applied / reboot required / not supported | Parity, ours gives clearer feedback | 1.0 |
| Admin and guest password change | O | Yes (guest password in Basic settings, admin password write-only) | Parity | 1.0 |
| Access control list (repeater, room, sensor) | O (entry), CL 1.20, 1.29, 1.31 | Console `req_acl` only | GUI gap | later |
| Change identity key / prefix | O (entry), CL 1.39 | None | Gap, rarely used | later |
| Regions: fetch, edit, flood allow/deny, save, default | O (entry), CL 1.39, 1.40, 1.43 | Yes, full tree editor | Parity | 1.0 |
| Neighbours: list, map with SNR, discover, remove | O (entry), CL 1.11, 1.41 | Yes | Parity | 1.0 |
| Telemetry of the repeater (all LPP types) | O (entry), CL 1.14 to 1.37 | Yes | Parity | 1.0 |
| Advert, reboot, firmware version | O | Yes, plus power off with typed confirmation | Parity | 1.0 |
| Guest tools (status, owner info) | CL 1.29, 1.38 | Guest role detected | Parity | 1.0 |
| Room server admin (settings, read-only toggle, ACL) | CL 1.3, 1.31 | None dedicated | Gap, tied to room chat | 1.0 + server (with room chat) |
| Sensor node support | CL 1.20 | None | Gap | later |
| OTA | Sends `start ota` only; flashing is outside the app (FAQ) | Via CLI | Parity | n/a |

## 9. Telemetry of other nodes

| Feature | Official app | mc-webui today | Gap / advantage | Priority |
|---|---|---|---|---|
| Request telemetry from a contact, auto-refresh, cached values | CL 1.12, 1.15, 1.52 | Repeaters only (My Repeaters); no contact telemetry GUI | Gap | 1.0 + server |
| Contact position updated from telemetry GPS | CL 1.36 | None | Gap | later |
| Telemetry history / charts | None (I) | None | A server can store it: chance to lead | later (**ours** candidate) |

## 10. Notifications, background, app shell

| Feature | Official app | mc-webui today | Gap / advantage | Priority |
|---|---|---|---|---|
| Notifications for DMs, channel messages, room messages, new contact, contacts full, backlog on reconnect | O (six toggles) | DM and per-channel rules; new-advert suppression | Parity plus profiles | 1.0 |
| Grouped per conversation, tap opens it, dismissed on open | CL 1.17, 1.23, 1.27 | Wrapper: per-channel tag, deep link | Native grouping needed | 1.0 |
| Android background delivery | Foreground service holding the BLE link (CL 1.13) | Wrapper: foreground service plus a two-minute WebView nudge. Without the nudge the page went silent after 56 minutes; with it delivery held for 5 hours, but the nudge itself slips to 4 to 12 minutes under light Doze | **The reason mc-app exists.** Needs a real native connection, see ADR-001 and ADR-003 | 1.0 |
| Delivery while the phone is away from the radio | Impossible (radio must be in BLE range) | Server receives everything; client catches up | Our decisive advantage | **ours** / 1.0 |
| Web push | CL 1.48 | None | n/a for a native app | not planned |
| Light / dark / system theme | O | Light / dark | Add "system" | 1.0 |
| Languages | About 25, in-app selector (O) | en, pl; server-wide setting | Per-client language needed | 1.0 (en, pl), later (more) |
| Desktop: Enter sends, Shift+Enter newline, mouse back | CL 1.25, 1.34 | Enter behaviour differs by device | Parity needed on desktop | 1.0 desktop |
| Keep screen on in a conversation, autofocus composer | O (settings) | None | Small | later |
| Read state synced between devices | None (one device, one database) | Server-side read status | Advantage | **ours** / 1.0 |
| Error reporting opt-out (Bugsnag) | CL 1.32 | No telemetry at all | Advantage | **ours** |

## Where mc-webui is already unique

Nothing below exists in the official app (no trace in the changelog or UI).

1. **Home server, always on.** The radio listens 24/7 in a good location; the
   client can be anywhere on the internet. The official app hears only what the
   phone is next to.
2. **Complete history.** Every message, echo, advert and path since install,
   with daily archives and full-text search over all of it.
3. **Several clients, one state.** Read markers, notification rules, saved
   paths, repeater passwords and the console transcript live on the server.
4. **Path Analyzer.** Routes, repeaters and segments across days of traffic,
   with a map and filters.
5. **Echo analytics per message.** Every heard copy with SNR, path and hash
   size; links into external analyzers (Letsmesh, custom).
6. **Observer / MQTT.** Every received packet forwarded to several brokers in
   the packet-capture format.
7. **DM delivery engine.** Four-scenario retry with multiple saved paths per
   contact, rotation, per-contact "keep path".
8. **Contact management at scale.** Unlimited server-side cache behind the
   350-slot device list, manual approval queue, protect / ignore / block,
   cleanup with preview and schedule.
9. **Repeater administration without a paywall**, with per-field apply
   feedback and a full region tree editor.
10. **Operations.** Backups, one-click updater, watchdog, diagnostic capture,
    system log, demo mode, health endpoints.
11. **Notification profiles** with mention, keyword and sender rules.
12. **Console** with the complete command set, history and persisted transcript.

## Where the official app is ahead (the 1.0 gap list)

Ordered by how visible the absence would be to someone switching.

1. **Works offline and opens instantly** from a local database. mc-app needs a
   local cache and a sync protocol, not just a live view of the server.
2. **Room server chat.** Not present in mc-webui at all.
3. **Unified Chats tab**, avatars and coloured names, drafts, `@` autocomplete.
4. **Trace path and zero-hop ping as GUI tools.**
5. **Telemetry of contacts** and the telemetry / permission settings.
6. **Favourites and auto-add by type / max hops.**
7. **Map**: clustering, search, filters, phone GPS position.
8. **Reliable background notifications**, grouped per conversation.
9. **System theme, per-client language, desktop keyboard behaviour.**
10. Later: line-of-sight and coverage tools, internet map, RX log viewer,
    extra tile layers, ACL editor, sensors, quick messages, config import.

Direct-mode-only items (BLE/USB/TCP connection, Bluetooth PIN, Wi-Fi setup,
identity key, factory reset, GPS mode, buzzer) are out of 1.0 by the release
sequencing in the roadmap.

## Backend work this implies (input for stages 1 and 3)

The server lacks an API for, or has only a console command for:

- room server sessions and room messages (login, sync, post, unread);
- trace path and ping as request/response operations with progress;
- telemetry requests to arbitrary contacts, own telemetry, telemetry and
  per-contact permission flags;
- favourite flag and other `change_flags` bits as structured fields;
- auto-add policy by type and hop limit;
- cancel of a running DM retry;
- an incremental sync feed (changes since cursor) for an offline-capable
  client, covering messages, echoes, contacts, channels, read state;
- per-client settings (language is server-wide today);
- everything in ADR-003: authentication, device pairing, a push path for
  notifications.
