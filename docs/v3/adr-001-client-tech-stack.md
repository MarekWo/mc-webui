# ADR-001: Technology stack for mc-app

- **Status:** stack accepted by Marek on 2026-11-27 (Flutter).
  Notification mechanism 1 and the measurement spike accepted by Marek on
  2026-12-01; questions 2 and 4 below answered the same day
- **Date:** 2026-11-27
- **Stage:** 0

## Context

mc-app must run on Android first, then Windows and Linux, with iOS later. One
developer builds it, strong in Python, comfortable with JavaScript, working
with AI assistance. Requirements that separate the candidates:

1. **Android background delivery.** The current WebView wrapper needs a
   foreground service *and* a two-minute nudge, because Chromium suspends a
   hidden page even while the process is alive (measured 2026-09-06: silent
   after 56 minutes without the nudge; with it, delivery held for 5 hours but
   the nudge timer slipped to 4 to 12 minutes under light Doze). A stack whose
   UI is a WebView inherits this.
2. **Direct mode later**: BLE (Nordic-UART-style GATT), USB serial (CDC/ACM)
   and TCP to a companion radio, on every platform, from a shared protocol
   core (ADR-002).
3. **Maps** in the Leaflet/OSM style, offline tiles later.
4. **Linux desktop** as a first-class target.
5. **A local database** for offline use (see `feature-baseline.md`, gap 1).

Evidence gathered on 2026-11-27 (primary sources, URLs in the options below):

- The official MeshCore app is Flutter and ships all six platforms from one
  codebase.
- **meshcore-open** (https://github.com/zjs81/meshcore-open) is an MIT-licensed
  Flutter client, active (last commit 2026-11-27, release BETA-99.0.4 on
  2026-11-23). Its README lists BLE on Android, iOS, Linux, Windows, macOS;
  USB everywhere except iOS; TCP on all native platforms. It uses
  `flutter_blue_plus`, a vendored `flserial`, `flutter_map`,
  `flutter_local_notifications`, `flutter_foreground_task`.
- Meshtastic's Android app moved to Kotlin Multiplatform + Compose with desktop
  builds, using Kable for BLE.

## Options

### A. Flutter (Dart)

| Aspect | State |
|---|---|
| Platforms | Android, iOS, Windows, Linux, macOS, web from one codebase |
| BLE | `universal_ble` 3.4.2 (BSD-3, all six platforms, published 2026-11-27); `flutter_blue_plus` 2.3.15 (all platforms, **custom licence**, see risks) |
| Serial | `usb_serial` 0.6.0 (Android only, BSD-3); `flutter_libserialport` 0.6.0 (desktop, MIT, no release since 2025-08); meshcore-open vendors `flserial` instead |
| Android background | `flutter_foreground_task` 11.0.3 (MIT): a Dart isolate inside a foreground service holds the socket. No WebView, so no page suspension |
| Notifications | `flutter_local_notifications` 23.0.4 (BSD-3), all platforms |
| Maps | `flutter_map` 8.3.2 (BSD-3), Leaflet-like, raster OSM tiles |
| Fit for this developer | Dart is close to JS/TypeScript; hot reload; AI tools handle it well |
| iOS path | Same code |

Risks:

- `flutter_blue_plus` is free only for personal, nonprofit and educational
  use; any use "by or for a for-profit company" needs a paid licence, and the
  term "personal" is undefined. Avoid it: use `universal_ble`. This matters
  only from direct mode on.
- Desktop serial libraries are thin. Mitigation: prototype early in direct-mode
  work; fall back to Dart FFI over libserialport.
- No mature Dart MeshCore library on pub.dev (`meshcore_dart` is immature).
  See ADR-002.
- Background isolates need care on aggressive OEM builds (Samsung, Xiaomi).
  Same class of risk as any native app; no worse than Kotlin in principle,
  but one more layer.

### B. Kotlin Multiplatform + Compose Multiplatform

Best Android citizen (native services, WorkManager). Desktop runs on the JVM.
iOS is stable since Compose Multiplatform 1.8.

Risks: Kable's JVM-desktop BLE is labelled experimental; MeshCoreKmp (the only
Kotlin MeshCore library) covers BLE on Android and iOS only; Meshtastic reports
offline maps not working on desktop; Kotlin, Gradle and KMP source sets are a
new and steeper toolchain for this developer.

### C. Rust core + native or Flutter UI

A Rust protocol core (`btleplug`, `serialport`, `uniffi` or
`flutter_rust_bridge`) under one or more UIs. Technically clean, and
`meshcore-rs` exists (0.2.0). For a solo developer it means two or three
languages, bridge code in both directions and per-target cross-compilation.
It pays off only if the core must serve several different UIs, which is not
the plan.

### D. Tauri 2 (web UI + Rust)

Highest reuse of mc-webui's frontend (Leaflet, existing JS). But the UI is
still a WebView, mobile BLE and background support rest on small community
plugins, and it repeats the exact problem that motivates mc-app.

### E. React Native, Capacitor, .NET MAUI

No credible Linux desktop story (RN, MAUI); Capacitor is a WebView. Rejected.

## Decision proposal

**Flutter.** It is the only option where the whole target matrix, including
direct mode on every platform, is already demonstrated by two MeshCore clients,
one of them open source under MIT. It removes the WebView from the background
path. It gives one codebase with first-class Linux.

Supporting choices, proposed with it:

| Area | Choice |
|---|---|
| State / architecture | Feature-first layout, a `MeshBackend` interface between UI and data (ADR-002), Riverpod or Bloc decided at project start |
| Local database | SQLite via `drift` (typed, migrations, desktop support) |
| HTTP / realtime | `dio` or `http` + plain WebSocket (ADR-003) |
| Maps | `flutter_map` with OSM tiles; offline tile cache later |
| BLE (1.x) | `universal_ble` |
| Serial (1.x) | Decide by prototype: `usb_serial` (Android) + `flutter_libserialport` or `flserial` (desktop) |
| Background | `flutter_foreground_task`, foreground service of type `remoteMessaging` holding the WebSocket |
| Notifications | `flutter_local_notifications`; grouped per conversation |

### Notifications when the app is not in the foreground

This is the headline feature of 1.0, so the mechanism is part of this ADR.

| Mechanism | How | Pro | Con |
|---|---|---|---|
| **1. Foreground service + WebSocket** | App keeps a socket to the user's server; persistent notification | No third party, works with any self-hosted server, same as the official app's model | Persistent notification; battery cost; OEM battery managers can still kill it; Play requires a foreground-service declaration with a video |
| **2. FCM** | Server posts to Firebase, Google wakes the app | Best battery, most reliable on Android | Every self-hosted server needs credentials for *our* Firebase project, or we run a relay service that sees metadata; Google dependency; nothing on Linux/Windows |
| **3. UnifiedPush / ntfy** | Server posts to the user's ntfy (self-hosted or ntfy.sh); a distributor app delivers | No Google, self-hostable, `unifiedpush` 6.2.1 is maintained (Android, Linux) | User must install and configure a distributor; no iOS |

Proposal: **mechanism 1 in 1.0**, built so the notification source is
pluggable; **mechanism 3 as an opt-in** soon after for users who want no
persistent service; **mechanism 2 only if iOS forces it** (iOS has no
equivalent of 1 or 3, so iOS will need APNs and therefore a relay; that is a
decision for the iOS stage, not now).

Note: the wrapper build that introduced the `remoteMessaging` foreground
service (versionCode 6) is live on Play since 2026-11-27, so Play accepted that
service type for the wrapper; mc-app gets its own review. The declaration form
frames `remoteMessaging` as device-to-device message continuity, which matches
a phone paired with the user's own server.

### Condition: measure before committing

That a Flutter foreground service keeps a socket delivering where the WebView
did not is expected, not measured. Before stage 4 builds on it, run a spike: a
minimal Flutter app with `flutter_foreground_task` holding a WebSocket to the
test server, on the same phone (Galaxy S20 FE) and with the same 5-hour
protocol and logcat instruments used for the wrapper on 2026-09-06. If it
fails, the fallback inside this ADR is a small native Kotlin service for the
socket and notifications under the Flutter UI; option B is the fallback
beyond that.

### Measurement result (2026-12-05)

Run on a Galaxy S20 FE (Android 13, One UI 5.1) and an Oppo (ColorOS 13) with
a spike app (`flutter_foreground_task` 11.0.3, `remoteMessaging`, WebSocket in
the service isolate, client ping, `/notifications` catch-up after every
reconnect). Condition met, with changes:

- **Samsung freezes the app despite the foreground service** unless it is
  exempt from battery optimisation (FreecessController). Without the exemption
  every alert still arrived once, through the catch-up, but only at Doze
  maintenance windows (up to 56 minutes late). With it: 29 of 29 live over
  5.2 h on battery with deep Doze, at most 0.3 s late. The wrapper's Kotlin
  service was frozen the same way, so a Kotlin service would not help.
- On Oppo the foreground service alone protects the process.
- A wake lock does not replace the exemption: on Samsung it got the process
  killed.

Consequences for mc-app: ask for the exemption during set-up and show when it
is missing; reconnect as soon as the network returns; keep the catch-up;
consider a notify-only stream for the background service to cut wake-ups
(battery cost not pinned down, upper bound about 1.2 %/h). Whether Play
accepts the exemption permission for this app is not checked; the settings
screen route needs no permission.

## Consequences

- A new language and toolchain (Dart, Flutter SDK, Android SDK, desktop build
  hosts). CI must build Android, Windows and Linux artefacts.
- No code reuse from the web frontend. The web UI stays as its own client of
  the server.
- The protocol core for direct mode will be Dart (ADR-002), which means the
  Python implementation on the server and the Dart one in the app coexist.
- meshcore-open becomes a reference for transports and protocol handling, and
  a possible source of MIT code. It is also a competitor in direct mode; mc-app
  differentiates on the server (remote mode), not on direct mode.
- iOS stays reachable without a rewrite, but needs a Mac, an Apple developer
  account and a push relay.

## Questions for Marek

1. Accept Flutter? **Answered: yes (2026-11-27).**
2. Is a Google/Firebase dependency acceptable at all (now or for iOS later), or
   is "no Google services" a principle of the project?
   **Answered: no Google services in the Android app; iOS is decided at the iOS
   stage (2026-12-01).**
3. Is a persistent "connected to server" notification acceptable in 1.0?
   **Answered: yes, on condition of the measurement (2026-12-01).** The
   notification disappears when notifications are switched off in the app; the
   measurement runs at least 5 hours off the charger.
4. Will mc-app ever be commercial (paid, in-app purchase, sold under the
   company)? It decides which library licences are safe. **Answered: assume it
   is possible; only libraries without for-profit limits (2026-12-01).** On that
   day pub.dev listed MIT, BSD-3-Clause or Apache-2.0 for every library proposed
   here except `flserial`, `http` and Bloc, not looked up (`flutter_map` checked in its repository), and an unknown licence for
   `flutter_blue_plus`.
