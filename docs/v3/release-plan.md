# Release plan: mc-webui 3.0 and the production mc-app

Written by the PM session on 2027-01-01 and **accepted by Marek the same day
with every recommendation in section 7**. **3.0 is not released before about 2027-01-08**, and only after
users' remarks are in. Accepting the plan approves no single step: every
push, merge, release, deploy and Play upload still needs Marek's own yes.

## 1. Where we stand (checked 2027-01-01)

| Fact | Source |
|---|---|
| Released: 2.20.2 (2026-11-30). `dev` is 2.21.0-dev with 15 unreleased commits | git |
| `v3` is 392 commits ahead of `main` and merges into it without conflicts today | `git merge-tree` |
| `dev` into `v3` conflicts in 5 files (`database.py`, `observer.py`, `routes/api.py`, `whatsnew.md`, `test_observer_auth.py`). By commit subject only 77114c2 (observer status in demo mode) has no counterpart on `v3` | git |
| `main` alone holds f30e813, the privacy policy for mc-app. It survives the merge | git |
| **The last test run on `v3` (bad50f6) is red: 1 failed, 4796 passed.** A fault of the test, not of the code, see A1 | CI log |
| 2.x has no protection against 3.0: the Update button compares commits only, and 2.x opens a 3.0 database without a word | code of `origin/main` |
| `v3` already refuses a database newer than itself | `storage/migrations/runner.py` |
| Docker Hub has `latest`, `dev`, `v3` and one tag per build; no version tags | Docker Hub |
| mc-app: 1.1.0-beta.4 (33) on internal testing, B22 merged after it, CI green, target SDK 36 | mc-app `main` c16229a |
| The Docker Hub updater works on a real host: Jpx updated with the button on 12-18, 12-19 and 12-22 (64-bit Pi) | memory, install notes |

## 2. Order

| Step | What | When (proposal) | Waits for |
|---|---|---|---|
| A | 2.21.0, the last 2.x, which knows about 3.0 | 5 to 8 January | Marek's yes |
| B | Remarks end; only fixes go to `v3` | 8 January | users |
| C | Audit, rehearsals, documents for 3.0 | 8 to 15 January | B for the final round |
| D | **mc-webui 3.0.0** | from 16 January, at least a week after A | A, C |
| E | mc-app release candidate, tested against the released 3.0 | the week after D | D |
| F | mc-app in production: 10 %, 50 %, 100 % | from about 30 January | two quiet weeks of 3.0 |
| G | D6 and the other later work | after F | |

Why a week between A and D: the warning in 2.21.0 helps only those who installed
it. Whoever jumps from 2.20.2 straight to 3.0 gets no warning, and nothing we
release can change that. So 3.0 must also be safe for someone who read nothing
(rehearsal C2).

## 3. Step A: 2.21.0 on `dev`

| # | Work | Done when |
|---|---|---|
| A1 | Fix `test_verify_token_accepts_the_right_key_only` on `dev` and `v3`. It replaces the end of a signature with `00`, which an Ed25519 signature already has in about 1 of 16 runs | the changed byte always differs; CI green |
| A2 | **The Update button knows a MAJOR release.** `/api/check-update` also reads `VERSION` of the branch; a higher MAJOR shows a warning with a link to the upgrade guide, and the update starts only after a separate confirmation. The server checks it too, not only the page | tests; seen in a browser with a faked version |
| A3 | `scripts/update.sh` stops before the pull when the MAJOR number rises, unless told to go on (`--major`). The updater passes that on after the confirmation in A2 | tried on a throwaway checkout |
| A4 | **2.x refuses a 3.0 database:** `PRAGMA user_version` above 0 means 3.0 wrote it. It stops with a clear message and the way back | test with a database migrated by `v3` |
| A5 | The same A2 and A3 on `v3`, for a future 4.0 | tests |
| A6 | Community pull requests [37](https://github.com/MarekWo/mc-webui/pull/37) (0-hop DM retries, a backport of 7d9a386) and [36](https://github.com/MarekWo/mc-webui/pull/36) (dependencies, smaller image): review, merge if sound | Marek's decision on each |
| A7 | whatsnew: what 2.21.0 brings, and that 3.0 is next and needs preparation | |
| A8 | Release 2.21.0 by the usual full cycle, then merge `dev` into `v3` (5 conflicts) | CI green on both |

Limits to say openly: `docker compose pull` by hand, or a tool such as
Watchtower, takes `latest` whatever we do. In a Docker Hub install the update
script sits on the host and is renewed only by its installer, so there the guard
is the one in the app (A2).

## 4. Step C: before 3.0.0

### C1. Security audit (ADR-003 asks for it)

Reviewed so far: R16 to R18, every area of the `/api/v1` gaps, and the app
sign-on (F1 to F5, fixed). Not reviewed as a whole. One fresh, read-only session
over `v3`: login and setup code, roles on all routes, `/api/v1` and its
WebSocket, pairing, the updater, what has been added since revision 9, and the
dependencies (`pip-audit`, which is only advisory in CI). Gate: no open finding
of medium or higher.

### C2. Rehearsals

| # | Rehearsal | State today |
|---|---|---|
| 1 | 2.21.0 to 3.0 from a git checkout with the **Update button**, without reading the guide | not done from 2.21.0 |
| 2 | The same from Docker Hub, image `latest` to 3.0, then the updater installer | updates within v3 proven on Jpx's Pi; the step from 2.x not |
| 3 | The upgrade guide followed word by word by someone who did not write it, with the way back | not done since 2026-11-30 |
| 4 | A v1 or early 2.x directory: 3.0 refuses, 2.21.0 imports, 3.0 starts | not done on real data |
| 5 | The watchdog running during a migration | not seen covered |
| 6 | arm/v7 on real hardware | never run. Without a volunteer: say so in the notes, do not hold the release |
| 7 | A link to the radio that really breaks (T38) | tests and six quiet hours only |

VM 170 suits 1 to 5 and 7. VM 172 is somebody's live server and stays out of it.

### C3. Images and tags

- Publish `3.0.0`, `3.0` and `3` next to `latest`, as a new name for the image
  already built from the release commit, not as a second build.
- Tag 2.21.0 the same way, so the way back is `mawoj/mc-webui:2.21.0` and not a
  date with a hash.
- Keep `:v3` alive for now: see section 6.

### C4. Documents

- `release-notes-3.0.md` becomes the 3.0.0 section of `docs/whatsnew.md`. It is
  a draft grown in stages and has aged: the way back still names 2.20.1, the
  schema is given as 4 (it is 7 now), pairing "for the coming app". The
  backup it calls `pre-v0002` carries the newest schema number, so now
  `pre-v0007`. Read all of it against the code.
- The upgrade guide gets a page of its own, `docs/upgrade-to-3.0.md`: the
  warnings in 2.21.0 link there, so **its address must be fixed before A2**.
- User guide, architecture, watchdog, troubleshooting (skill `update-docs`);
  README without "3.0 preview"; the ufw rule for the updater on port 5050.
- An announcement in Polish and English: what is new, what to do, how to go back.

### C5. Gate for 3.0.0

All of these, or it waits:

1. 2.21.0 out for at least a week.
2. No open remark that loses data, locks the owner out or stops messages.
3. C1 without an open finding of medium or higher.
4. Rehearsals 1 to 4 passed, one way back included.
5. CI green on the release commit.
6. The test server and the demo on that commit for three days.

## 5. Step D: release day of 3.0.0

1. `v3`: `VERSION` 3.0.0, whatsnew titled and dated; push; CI green.
2. Merge `v3` into `main`; push. This alone offers 3.0 to every 2.x user and
   moves `latest`, so do it in the morning, on a day with time to help.
3. Wait for the image (three platforms), check that it starts, then
   `./scripts/release.sh --dry-run` and the real run; the version tags (C3).
4. Update the test server from `main` and try login, sending and pairing.
5. Publish the announcement. Close issue
   [32](https://github.com/MarekWo/mc-webui/issues/32) (health check port, done
   in T37).
6. First days: only fixes, as 3.0.1 and so on.

**If it goes wrong:** the faulty commit is fixed forward on `main`. Users go back
with the copy from the guide and the 2.21.0 image. In an emergency `latest` is
pointed back at 2.21.0, which stops new Docker Hub updates at once; git users
need a revert on `main`.

## 6. Branches after 3.0.0

- **`dev` is again the only working branch.** After A8 `v3` contains all of
  `dev`, so `dev` moves forward to `v3` without a merge from `main`, and opens
  as 3.1.0-dev.
- **`v3` stays as a follower of `main`** for about three months. Its users (git
  and `:v3`) keep getting releases and no surprises; whatsnew asks them to change
  to `main` or `MC_IMAGE=mawoj/mc-webui:latest`. Those we know are told directly:
  Jpx (waits for Marek's word), Daniel, mixterek, Kocel's VM 172.
- **2.x:** security fixes only, for three months, on a `2.x` branch cut from
  v2.21.0 when first needed.
- The project CLAUDE.md, memory and the demo box (tracks `v3`) follow.

## 7. Decisions (all accepted by Marek, 2027-01-01)

| # | Question | Decision |
|---|---|---|
| 1 | mc-app: 1.0 (server only) or 1.1 first? | **1.1.** Testers use it; a 1.0 would be cut from the old 48322b0 and tested again. Replaces the 1.0-first order in the roadmap |
| 2 | Release 2.21.0 first, already next week? | **Yes.** It is the only way to warn 2.x users, and its fixes are ready |
| 3 | Dates: 3.0.0 from 16 January, mc-app from 30 January? | **Yes, as the earliest dates**; the gate decides |
| 4 | Map tiles | **Stay with OpenStreetMap**, prepare a way out (E2) |
| 5 | Branches as in section 6? | **Yes** |
| 6 | Pull requests 36 and 37 in 2.21.0? | **37 yes; 36 after a review** |

## 8. Steps E and F: mc-app 1.1.0

### E. Release candidate

| # | Work | Note |
|---|---|---|
| E1 | 1.1.0 from `main`: B22, remarks from B23 on, leftovers chosen from the beta.4 notes | versionCode 34 or higher |
| E2 | **Map tiles.** The OSM policy allows distributed apps, but without any guarantee: access "may be blocked without prior notice". So: a setting for the tile address, which the policy recommends, and a check of our User-Agent, now flutter_map's `flutter_map (it.wojtaszek.mcapp)`, against its demand to name the app | |
| E3 | A phone with the wrapper 2.1 from the store updates to the candidate: saved address imported, a 2.x server opens as a web view, a 3.0 server pairs | the largest risk: every wrapper user gets this |
| E4 | Background messages overnight and a direct radio for a day on the signed build | |
| E5 | The reviewer's way in: demo on 3.0.0, English, text under "Sign in details" (500 characters) rewritten for mc-app | |
| E6 | Play listing in two languages: "mc-app for MeshCore", descriptions, screenshots, contact address | |
| E7 | Data safety as proposed in the PM notes (`before-production.md`): Marek's answers, saved together with the release | today's form says "collects nothing" |
| E8 | Result of the location and foreground service declarations | sent about 2026-12-29 by Marek's account; look in the Console |

On tiles, prices read on the providers' pages on 2027-01-01: Stadia Maps
200,000 credits a month free for non-commercial use, then $20 a month; MapTiler
100,000 requests free, then from $30; Thunderforest 150,000 requests free, then
$125. All of them mean an account and a shared quota for all users.
OpenFreeMap is free without a key, but its page describes vector tiles only,
which the app does not draw. Their full terms were not read. The OSM policy warns
services that seek donations in particular, and the repository has a funding link.

### F. Production

1. Promote the candidate that was tested; do not build again.
2. 10 % for three days, 50 % for three days, then 100 %. Stop the rollout on
   crashes, lost pairing or missing notifications. There is no way back to the
   wrapper except its code under a higher versionCode.
3. Keep the wrapper 2.1 APK on GitHub; say that Android 5 and 6 stay on it.
4. `docs/android-app.md`, the tester guide and the README speak of mc-app.

A closed test should not be needed again: production access for this listing was
granted on 2026-09-05. That is a conclusion from the record, not a check in the
Console.

## 9. Who does what

One session at a time per repository, each with its own brief.

| Session | Repository | Content |
|---|---|---|
| S1 | mc-webui, `dev` | Step A |
| S2 | mc-webui, `v3`, read-only | C1 audit |
| S3 | mc-webui, `v3` | Findings, remarks from T39 on, C2 to C4, then D |
| S4 | mc-app | E, then the builds for F |

S2 can run beside S1. Marek: the yes at each step, keystore passwords, the Play
Console, announcements, messages to users.

## 10. Not in this release

D6 (offline maps, several radios at once, Windows and Linux), iOS, change times
of contacts (T35), Unraid
([34](https://github.com/MarekWo/mc-webui/issues/34)), power in mW
([35](https://github.com/MarekWo/mc-webui/issues/35)).
