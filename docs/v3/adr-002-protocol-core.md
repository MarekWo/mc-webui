# ADR-002: Where the MeshCore protocol core lives

- **Status:** accepted by Marek on 2026-11-27. Question 2 (stance on
  meshcore-open) decided 2026-12-23: own core, their MIT code as a reference
- **Amended 2026-12-23** by the [direct mode plan](direct-mode-plan.md): direct
  mode gets the full DM retry with several saved paths, and an observer (MQTT)
  on the phone; the table below shows the original decision
- **Date:** 2026-11-27
- **Stage:** 0
- **Depends on:** ADR-001 (Flutter)

## Context

"Protocol core" means the code that speaks the MeshCore companion protocol to a
radio (frames over BLE, serial or TCP) and turns it into domain events:
messages, contacts, acks, adverts, paths.

Today that code is on the server only:

- the upstream Python library `meshcore` (meshcore_py, 2.3.x, released every
  few weeks, tracks firmware closely) does framing and commands;
- mc-webui adds a thick domain layer on top, inside `app/device_manager.py`
  (4331 lines): echo correlation, `pkt_payload` computation from channel
  secrets, the DM retry engine, path management, contact cache, region scopes,
  clock sync, observer feed.

The plan is server-first: mc-app 1.0 only talks to the server. Direct mode
(the app talks to a pocket radio itself) comes in 1.x, and the roadmap asks
that the core be "designed for it from day one".

The constraint is that the app is Dart (ADR-001) and the server is Python, so
"one shared core" is not free.

## Options

### A. Two implementations behind one client-side interface

The server keeps Python + `meshcore`. The app defines a `MeshBackend`
interface (domain-level: conversations, messages, contacts, channels, paths,
device, repeaters). 1.0 ships one implementation, `RemoteBackend`, backed by
the server API. Direct mode adds `DirectBackend`, backed by a Dart protocol
core with BLE / serial / TCP transports.

- Pro: nothing blocks 1.0; each side uses the language its ecosystem supports;
  the server keeps riding upstream `meshcore` updates.
- Con: the companion protocol is implemented twice (Python upstream, Dart
  ours or adapted). Domain logic that exists only on the server is either
  reimplemented for direct mode or absent there.

### B. One Rust core, bound into both Python and Dart

A Rust crate (framing, commands, transports) with PyO3 bindings for the server
and `flutter_rust_bridge` for the app.

- Pro: one implementation of the protocol.
- Con: replaces a maintained upstream library with our own Rust port on the
  server for no user-visible gain; third language; cross-compilation for five
  targets; Android BLE from Rust (`btleplug`) is the weakest link. Highest
  cost, and the cost lands before 1.0.

### C. Embed Python in the app

Run `meshcore` and our Python domain layer inside the app (Chaquopy on Android,
bundled interpreter on desktop).

- Pro: reuses the server code as is.
- Con: no realistic iOS path, heavy binaries, BLE would still need native
  bridges per platform, awkward background behaviour. Rejected.

### D. Rewrite the server in Dart

One language everywhere.

- Con: throws away a working backend and the upstream Python library, and the
  server's needs (MQTT, SQLite analytics, Docker) are well served by Python.
  Rejected.

## Decision proposal

**Option A**, with three rules that make "designed for direct mode from day
one" concrete:

1. **The client never sees companion frames in remote mode.** The server API
   (ADR-003) is domain-level. The app's UI and local database depend only on
   `MeshBackend`, never on HTTP or on the protocol. Direct mode then plugs in
   underneath without touching the UI.
2. **The app's local data model is the contract.** Tables for conversations,
   messages, echoes, contacts, channels, paths are designed once and filled by
   whichever backend is active. A message has the same shape whether it came
   from the server or from a pocket radio. Each record carries the identity of
   the radio it belongs to, because the two modes mean two radios.
3. **Domain logic is assigned a home explicitly**, instead of drifting:

| Logic | Home | In direct mode |
|---|---|---|
| Framing, commands, events | Python `meshcore` (server) / Dart core (app) | Dart core |
| DM send with retry and flood fallback | Server | Reimplemented in Dart, simple version (N direct + N flood), not the four-scenario engine at first |
| Echo correlation, `pkt_payload`, heard-repeats | Server | Reimplemented in Dart when needed (the official app shows that RX-log correlation is feasible client-side) |
| History, search, archives | Server DB | App's local DB only |
| Path Analyzer, observer/MQTT, analytics, backups | Server only | Not available: these are server features by definition |
| Repeater administration | Server | Dart core, later |

For the Dart core itself, decide by a spike at the start of direct-mode work,
not now. Candidates: adapt meshcore-open's MIT protocol code, or port from
meshcore_py with the upstream `docs/companion_protocol` as the spec. Put it in
a pure-Dart package (`mc_protocol`) with transports behind an interface, with
tests driven by recorded frames. The server's diagnostic capture tool can
supply those recordings.

## Consequences

For the existing Python backend (input to stages 1 and 3):

- `device_manager.py` must be split so that domain services (messaging, retry,
  echo correlation, contacts, paths, regions, repeater admin) are separable
  from Flask, from Socket.IO and from the transport. They become the things
  the versioned API exposes.
- Operations that today exist only as console commands need structured
  service methods (trace, ping, telemetry, room login, flags). See
  `feature-baseline.md`, last section.
- The server must be able to describe every state change as an event with a
  monotonically increasing cursor, so a client with a local database can
  resynchronise after being offline.

For the app:

- 1.0 contains no protocol code at all. That keeps it small and is why 1.0 is
  achievable.
- Direct mode is a second backend, a real project of its own, and will not have
  feature parity with remote mode. That must be said plainly in the UI
  ("connected to radio directly: no history sync, no analyzer").
- Syncing pocket-radio history to the home server (roadmap, "later") becomes an
  upload of local records tagged with a different radio identity. The data
  model rule above is what keeps that possible.

Accepted cost: two implementations of the companion protocol will exist. The
protocol is still marked "in development" upstream, so the Dart side will need
maintenance with each firmware release, as the Python side does today.

## Questions for Marek

1. Accept two implementations (Python on the server, Dart in the app) instead
   of a shared Rust core?
2. Stance on meshcore-open: reuse its MIT protocol code in direct mode,
   contribute to it, or build independently? (No decision needed before 1.0.)
3. Confirm that direct mode may launch with a reduced feature set (no
   analyzer, simple retry).
