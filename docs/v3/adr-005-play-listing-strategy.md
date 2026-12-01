# ADR-005: Google Play listing strategy

- **Status:** option A accepted by Marek on 2026-11-27 (update the existing
  listing). Questions 2 to 4 answered 2026-12-01; wrapper 2.1 is live on Play
- **Date:** 2026-11-27
- **Stage:** 0
- **Depends on:** ADR-001, ADR-003

## Context

Facts about the existing Android app (from `android/`, `docs/android-app.md`
and the publication record):

- Application id `it.wojtaszek.mc.wrapper`, store title "mc-webui". An
  application id can never be changed for a published app.
- Published on Google Play since 2026-09-05 (personal developer account, full
  rollout). The first publication took 17 days, most of it the mandatory
  closed test: 12 testers for 14 days, required for personal accounts created
  after 13 November 2023. Whether a *second* app on an account that already
  has one in production must repeat it is **not confirmed**: Google's help
  page (answer 14151465) does not say; production access is applied for per
  app from that app's dashboard, which suggests it is per app. Check in the
  Play Console (create a draft app and look at its dashboard) before choosing
  option B.
- Play version is 2.0 (versionCode 5). Version 2.1 (versionCode 6, with the
  foreground service for background notifications) exists as a signed APK in
  the repository. (Written 2026-11-27; 2.1 has been live on Play since that day.)
- Signed with the developer's own key, registered with Play App Signing, so
  the Play build and the GitHub APK update each other in place.
- The app is a WebView around the user's server. It stores one thing of value:
  the server address list (SharedPreferences), plus the WebView's cookies and
  localStorage.
- minSdk 21 (Android 5.0). Flutter 3.50 supports Android API 24 and newer
  (docs.flutter.dev, supported platforms), the same floor the official app
  moved to.

mc-app is a different program (Flutter, native UI) and needs a 3.0 server
(ADR-003). The wrapper works with any 2.x server.

## Options

### A. Ship mc-app as an update of the existing listing

Same application id, same signing key, new binary.

- Pro: keeps installs, reviews and the tester group; no second 14-day closed
  test; updates are reviewed in hours; one listing to maintain; users get
  mc-app automatically.
- Con: the id says "wrapper" forever (visible in the Play URL and in system
  app details, nowhere else); users on a 2.x server receive an app that cannot
  talk to their server unless a fallback exists; devices on Android 5 and 6
  stop receiving updates; rollback to the wrapper is not possible once a
  higher versionCode is live (only a re-release of the old code with a newer
  versionCode).

### B. New listing with a clean id, wrapper kept alive

A new app (for example `it.wojtaszek.mcapp`) next to the existing one.

- Pro: clean id; the wrapper keeps serving 2.x servers untouched; the two can
  coexist on one phone during the transition; no forced migration.
- Con: probably the full new-app process again (12 testers, 14 days,
  production review; see the unconfirmed point above); installs and reviews start from zero; two listings to maintain and
  eventually one to deprecate; users must find and install the new app and
  re-enter their server.

### C. New listing, wrapper unpublished immediately

Same as B without the overlap. Loses users for no benefit. Rejected.

## Decision proposal

**Option A: update the existing listing**, with a rollout that never strands a
2.x user:

1. **Server first.** Server 3.0 (API v1, auth) is released and has been
   available through the one-click updater for a few weeks before mc-app
   reaches the production track.
2. **Testing tracks first.** mc-app goes to the internal and closed testing
   tracks of the existing listing while production stays on the wrapper. The
   existing tester group is reused.
3. **Legacy fallback inside mc-app.** On connecting, the app reads
   `GET /api/v1/server`. If the server is older than 3.0 it explains that the
   server needs updating and offers to open the web UI in an embedded WebView
   in the meantime (plain view, without the wrapper's notification bridge).
4. **Data migration.** On first start after the update, native code reads the
   wrapper's SharedPreferences and imports the saved server addresses, so the
   user lands on a "pair this device with <server>" screen instead of an empty
   form.
5. **Staged production rollout** (10%, 50%, 100%) with the GitHub APK of the
   last wrapper version kept available for anyone who wants to stay on it.
6. Store listing text, screenshots and title are updated at production
   rollout; the application id stays.

Why A over B: the cost of B is paid up front and in calendar time (most
likely another closed test with real, active testers), and its only lasting
benefit is an identifier that users do not see. If the Console shows that a
second app skips the closed test, B becomes cheaper, but it still splits
installs and reviews, so the proposal stands. The cost of A is the fallback and migration
code, which is small and is also good behaviour for anyone connecting mc-app
to an old server for other reasons.

When B would be the better choice: if mc-app is meant to be a visibly new
product with its own listing history, or if the wrapper should remain an
officially supported product for 2.x servers indefinitely.

## Consequences

- minSdk rises to 24. Users on Android 5 and 6 keep the last wrapper version;
  that should be stated in the release notes.
- The published wrapper should receive version 2.1 (foreground service) before
  mc-app arrives (done). It tells us whether Play accepts the `remoteMessaging`
  foreground-service declaration for this use, which mc-app depends on
  (ADR-001), at a point where a rejection costs little.
- Play policy items to redo for mc-app in any case: Data safety form, the
  foreground-service declaration (with video), app access instructions for
  reviewers (the public demo server must run 3.0 and offer a reviewer login or
  pairing code), target API level.
- The signing key stays the single point of failure it already is. Nothing
  changes there.
- F-Droid or IzzyOnDroid and direct APK downloads remain open as additional
  channels; they do not depend on this decision.
- If option B is chosen instead, the 12-tester closed test should start as
  soon as there is a build that does anything, because the 14 days run in
  parallel with development.

## Questions for Marek

1. Update the existing listing (A) or open a new one (B)?
2. If A: is an embedded-WebView fallback for 2.x servers worth building, or is
   "please update your server" enough given the one-click updater?
   **Answered: yes, the "Full web UI" view of 1.0 serves as the fallback
   (2026-12-01).**
3. Publish wrapper 2.1 to Play now, as a probe of the foreground-service
   review? **Done: submitted 2026-11-27; the public Play page shows 2.1, updated
   that day (checked 2026-12-01).** mc-app will still get its own review.
4. Dropping Android 5 and 6: acceptable? **Answered: yes, Android 7+
   (2026-12-01).** The share of such installs was not looked up.
