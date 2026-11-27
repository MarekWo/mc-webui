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

## Release sequencing (proposed)

1. **mc-app 1.0** — client of the server: native notifications, background
   operation, fast and friendly UI, using the existing backend.
2. **mc-app 1.x** — direct mode on a protocol core designed for it from day one.
3. **Later** — sync pocket-radio history to the home server; iOS.

## Stages

| # | Stage | Output | Status |
|---|---|---|---|
| 0 | Vision & target architecture | competitor/feature-gap survey vs the official app; ADRs: tech stack (iOS as a factor), protocol core placement, server API & auth, repo layout, Play listing strategy | not started |
| 1 | Backend audit against the target architecture | prioritized findings in `docs/v3/` | not started |
| 2 | Safety net | pytest runnable everywhere, CI, characterization tests | not started |
| 3 | Backend refactor on `v3` | split god modules, layering, versioned API contract | not started |
| 4 | mc-app Android | first release (remote mode) | not started |
| 5 | mc-app Windows/Linux | may merge with 4 if one cross-platform stack is chosen | not started |

## Branching

- `v3` was cut from `dev` at 51ba773 (2.20.0-dev). `main` is untouched.
- Web UI fixes keep landing on `dev`; `dev` is merged into `v3` regularly
  (dev→v3 is allowed; only main→dev is banned).
- Every v3 stage session works on `v3`, not `dev` — the project CLAUDE.md says
  `dev`, so stage briefs name the branch explicitly.

## Open decisions

- **Play listing:** the published app id is `it.wojtaszek.mc.wrapper` and cannot
  be renamed. Either ship mc-app as an update of that listing (keeps users,
  reviews, testers) or open a new listing with a clean id (fresh start, full
  review again — the first publication took 17 days).
- **Repository layout:** mc-app likely gets its own repository (different
  toolchain and release cycle); decided in stage 0.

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
