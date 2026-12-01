# ADR-004: Repository layout and naming of the server component

- **Status:** accepted by Marek on 2026-11-27 (separate `mc-app` repository;
  `mc-webui` keeps its repository and image name, "mc-server" in docs and UI).
  Questions 3 to 5 answered 2026-12-01
- **Date:** 2026-11-27
- **Stage:** 0
- **Depends on:** ADR-001, ADR-003

## Context

Today everything is in one repository, `MarekWo/mc-webui`: the Flask backend,
the web frontend, Docker files, the updater and watchdog scripts, the docs,
and the Android wrapper under `android/`. The repository name is also the
product name, the Docker Hub image name, the container name, and what the
updater, the install scripts and users' bookmarks point at.

v3 adds a Flutter app (ADR-001) with a different toolchain, CI, release cycle
(store releases) and issue audience. The roadmap uses `mc-server` as a working
name for the backend.

## Options for the layout

### A. Two repositories: server + web UI stay, mc-app is new

`MarekWo/mc-webui` keeps the server and the web UI. A new `MarekWo/mc-app`
holds the Flutter project.

- Pro: clean toolchains and CI; store release tags do not mix with server
  tags; app issues are separate; the server repo stays small for self-hosters
  who clone it to install.
- Con: an API change touches two repositories; the contract must be shared
  deliberately.

### B. Monorepo

`server/`, `web/`, `app/` in one repository.

- Pro: one pull request can change API and client together.
- Con: every self-hoster clones the Flutter project; the repo-mode updater
  (`git pull` on the user's machine) pulls app history; CI matrix grows;
  mixed version numbers (server 3.x, app 1.x) in one tag space.

### C. Three repositories (server, web UI, app)

- Con: the web UI is served by the server and versioned with it; splitting
  them buys nothing now.

## Decision proposal

**Option A.**

| Repository | Contents | Versions | Releases |
|---|---|---|---|
| `MarekWo/mc-webui` (existing) | Server, web UI, Docker, updater, docs, OpenAPI contract | 3.x SemVer, `VERSION` file as today | GitHub release + Docker image |
| `MarekWo/mc-app` (new) | Flutter app for Android, Windows, Linux (iOS later); the future `mc_protocol` Dart package as a sub-package | 1.x SemVer | Play, GitHub releases (APK, Windows installer, Linux AppImage/Flatpak) |

How the contract is shared: the OpenAPI document lives in the server
repository at a stable path and is attached to every server release. The app
repository pins an API version and generates its client from that file. App CI
runs contract tests against the published server Docker image.

The Android wrapper (`android/`) stays where it is until ADR-005 is resolved,
then is frozen or removed.

Branching for the app repository: `main` + short-lived branches is enough at
the start; no need to mirror the server's `dev`/`main` flow until there are
testers on a beta track.

### Naming

| Thing | Proposal | Why |
|---|---|---|
| Native app | **mc-app** (store title to be decided, see below) | Already decided |
| Server, as a concept in docs and UI | **mc-server** ("your mc-server", "connect to an mc-server") | Users need a noun for the thing the app connects to |
| Server repository, Docker image, container, updater paths | **Keep `mc-webui` for 3.0** | Renaming breaks image pulls, `mcupdate`, install scripts, watchdog unit names and external links for every existing install, for no functional gain. GitHub redirects repositories but Docker Hub does not redirect images |
| Web interface | "the web UI" of mc-server | It becomes one client among several |
| Python package directory `app/` | Decide in stage 3 | Internal; a rename is cheap then, pointless before |

A rename of the repository and image to `mc-server` can be reconsidered as a
separate, announced migration (publish both image names for a transition
period). It should not be tied to the 3.0 feature work.

Store title: "mc-app" is short and not descriptive in a store search. A title
such as "mc-app for MeshCore" keeps the name and says what it is. The official
app is called "MeshCore"; the title must not suggest it is the official client.

## Consequences

- Two issue trackers and two changelogs; the server's `docs/whatsnew.md` keeps
  covering server and web UI only.
- Cross-repository changes need discipline: API first (server release or
  pre-release), then the app. The capabilities endpoint (ADR-003) lets the app
  ship ahead of or behind a server feature safely.
- The app's licence must be chosen at repository creation. The server is MIT.
- Stage sessions for the app work in a different folder and repository than
  the server sessions; the roadmap stays in the server repository as the
  single plan.

## Questions for Marek

1. Separate `mc-app` repository: accept?
2. Keep the repository and image name `mc-webui` for 3.0 and use "mc-server"
   only as the name in docs and UI: accept, or do you want the rename now?
3. Licence for mc-app: MIT like the server, or something else (GPL would stop
   closed forks; MIT allows them)? **Answered: MIT.**
4. Public from the first commit, or private until a first usable build? **Answered:
   private until the first test release, then public.** Its history becomes
   public too, so keep it publishable from the first commit.
5. Store title wording. **Answered: "mc-app for MeshCore"**, from the
   production rollout (titles and trademarks were not searched).
