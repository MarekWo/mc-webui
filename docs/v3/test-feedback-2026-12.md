# Test feedback, 2026-12-11 to ~2026-12-18

One week of testing of mc-webui v3 (`/api/v1` revision 9) and mc-app
1.0.0-beta.14 (versionCode 20) by Marek and his testers, before the release
work. Remarks are logged here as they come in; fixes land on the
`claude/v3-test-feedback-*` branch and are fast-forwarded into `v3`.

- **Area:** server (server / web UI), app (mc-app), both
- **Severity:** blocker / bug / polish / idea
- **Status:** new → diagnosing → fixed in `<commit>` / handed to mc-app / deferred / won't fix

| Id | Date | Remark (short) | Area | Severity | Status |
|---|---|---|---|---|---|
| T1 | 2026-12-11 | mc-app contact list: every repeater shows the same "5 min ago · flood" (tester screenshot, 16:24) | server | bug | fixed in `50a6cf6` |
| T2 | 2026-12-13 | Chats tab menu: "Mark all as read" with a confirmation | app | idea | in mc-app `1b3b254` (+`59c7826`), released in 1.0.0-beta.16 |
| T3 | 2026-12-13 | Chats list: swipe actions (mark read, delete channel with confirmation) | app | idea | in mc-app `b7456ab` (+`59c7826`), released in 1.0.0-beta.16 |
| T4 | 2026-12-13 | Contacts list: swipe actions (device/app storage toggle, map, repeater admin, ping) | app | idea | in mc-app `e05eb0c` (+`59c7826`), released in 1.0.0-beta.16 |
| T5 | 2026-12-13 | Conversation screen: horizontal swipe opens the neighbouring chat in the Chats order | app | idea | in mc-app `567f630` (+`59c7826`), released in 1.0.0-beta.16 |
| T6 | 2026-12-13 | Tester Daniel: app opens only the web UI ("web UI only", server 2026.12.06+f47d26e) | both | polish | diagnosed: server on `dev`, not `v3`; app re-probe idea open |
| T7 | 2026-12-13 | Many users run the published Docker image, not a source build; no image exists for `v3` | server | bug | fixed in `c1207ff` (needs a `v3` push to publish) |
| T8 | 2026-12-14 | Web Socket.IO `observer_status` went to every client, demo viewers included (from the rev 10 session, via PM) | server | bug (security) | fixed in `afa09f7` (v3, pushed, on the test server and the demo box) and `77114c2` (dev) |
| T9 | 2026-12-14 | Contact path editor ("Set path") takes only typed hex hops; pick repeaters by name search and on the map, as in Trace path | app | polish | released in 1.0.0-beta.17 (`8e1c328`) |
| T10 | 2026-12-15 | WebView → mc-app migration, part 1: native repeater CLI console (history, clear, results) instead of the web one | app | idea | released in 1.0.0-beta.17 (`8e1c328`) |
| T11 | 2026-12-15 | WebView → mc-app migration, part 2: native repeater neighbours ("Sąsiedzi") | app | idea | released in 1.0.0-beta.17 (`8e1c328`) |
| T12 | 2026-12-15 | Repeater console title "<name>: Command line" is cut off on a phone (same fix as the neighbours two-line title) | app | polish | released in 1.0.0-beta.17 (`8e1c328`) |
| T13 | 2026-12-15 | WebView → mc-app migration, part 3: native repeater settings ("Ustawienia": name, radio, adverts, passwords) | app | idea | released in 1.0.0-beta.18 (`ff04537`); read checked on a real repeater, write not tried on air |
| T14 | 2026-12-15 | Migration part 4: native repeater regions; repeater page tidied (only SESSION and DIAGNOSTICS, (i) tooltips); route map without labels, tap bubble, thinner lines (briefed by Marek in the mc-app changes session) | app | polish | released in 1.0.0-beta.19 (`c7b7691`) |
| T15 | 2026-12-15 | App language cannot be changed: switching the web UI to English leaves mc-app in Polish | app | polish | in mc-app `e9d04bf`..`9d17657` on branch `claude/app-language`, 539 tests pass, phone-checked (Android 13, sync both ways, service notification language); not merged, no release |
| T16 | 2026-12-15 | App Settings screen: move the hint texts (e.g. under Notifications, image previews) behind the (i) tooltip icon to save space | app | polish | in mc-app `9154c18` on branch `claude/app-language`, phone-checked; not merged, no release |
| T17 | 2026-12-15 | Repeater screens show every tool whatever the login (admin / guest / none); gate them by role as the official MeshCore app does | both | bug | app: `d405397`, `f9036fd`, `8df7aaf` on branch `claude/repeater-roles` (on top of T15/T16), 554 tests pass; phone test pending. Server: T18 |
| T18 | 2026-12-15 | Server side of T17: repeater role label, fw_ver_level, owner info + version (0x07), anonymous clock, stale-session hint, web UI blank guest password | server | bug | new (API revision 11 expected) |

## T1: every contact shows the same "last seen"

mc-app shows `last_seen` from `/api/v1` contacts (server clock) and sorts the
list by it. `upsert_contact` set `last_seen = now` on every write, and
`DeviceManager._sync_contacts_to_db` upserts every device contact on each
connect or reconnect, so after a restart, deploy or TCP/BLE reconnect all
device contacts had the same `last_seen`.

Fix: `upsert_contact(..., heard=True)`. Only writes from the air (advert,
NEW_CONTACT from an advert, incoming DM) move `last_seen`. The device sync,
the manual add (web and service), the protect toggle, contact approval, the
`/api/v1` contact admin writes and the DM-recipient resolution pass
`heard=False` and leave it as stored. `lastmod` still moves on every write,
so the contacts change feed is unchanged. A new row that was not heard takes
its `last_advert` as `last_seen` when that is sane (after 2020, not in the
future), else now.

The web UI's contact list shows `last_advert`, not `last_seen`, so it does
not change; the cached-contacts list and the map popups become more accurate.
No API change, no new revision, no app build. Rows already stamped by
earlier syncs keep their shared value until the contact is heard again.

## T2-T5: mc-app gestures and bulk read (2026-12-13)

Marek's proposals (not bugs), to be built, tried on his phone, then released
as a new beta once he confirms.

- **T2** Chats tab overflow menu gets "Mark all as read"; asks first, then
  clears the unread markers of the conversations the current view shows.
  The Chats tab holds channels and DMs; rooms have their own tab.
  Proposal: include DMs (the goal is clearing the badges you see), follow
  the active filter. Server: `POST /api/v1/conversations/{id}/read` per
  conversation, no API change needed.
- **T3** Chats list swipe: two actions fire directly (proposal: swipe right
  = mark read, swipe left = delete channel after a confirmation; channel
  settings stay on long press). More than two would reveal up to 3 icons.
- **T4** Contacts list swipe: device/app storage toggle, show on map,
  repeater admin and ping (repeaters only). Proposal: swipe right = the
  storage toggle, swipe left = up to 3 icons by contact type.
- **T5** Conversation screen: a horizontal swipe opens the previous/next
  chat in the Chats tab order. Must not clash with Android's edge back
  gesture or existing in-chat gestures.

mc-app branch `claude/focused-dewdney-3a65db` (not pushed), dev build on
Marek's phone 2026-12-13. Deviations: no left swipe on DMs (nothing safe to
delete); ping offered for every contact on the radio, as on the contact page;
"mark all read" follows the search text too; the chat-to-chat swipe works only
from the Chats list and ignores swipes starting within 24 dp of the edges.

## T6: "web UI only" for a tester on the latest server

Not the IP address or plain HTTP. The app probes `GET /api/v1/server`; a 404
without JSON makes it a legacy server, saved with `webOnly`, which opens the
web UI only (`server_probe.dart`). Build `2026.12.06+f47d26e` is a `dev`
first-parent commit: the tester runs the 2.x line, which has no `/api/v1`.
"Latest version" there means the latest `dev`, not `v3`.

Fix on his side: switch the install to `v3` and rebuild, then remove the
server in the app and add it again, because `webOnly` is stored and never
probed again. App idea: re-probe a `webOnly` server when it is opened or
from its menu, and say in the legacy subtitle that `/api/v1` needs v3.

## T7: no published image for v3

`docker-publish.yml` built images only for `main` (`:latest`) and `dev`
(`:dev`), so a tester who installed from the image could not run v3 without
building it from source. `v3` is added to the workflow's branches: every
push to `v3` publishes `mawoj/mc-webui:v3` and `ghcr.io/marekwo/mc-webui:v3`
(plus `v3-<build>`). An image user switches with `MC_IMAGE=mawoj/mc-webui:v3`
in `.env`, the compose file downloaded from the `v3` branch, then
`docker compose pull && docker compose up -d` (README).

## T8: observer_status broadcast to every web client

The live observer state (broker names, `last_error`, the radio's public key)
was emitted to every `/chat` socket, demo visitors and viewers included,
while `GET /api/observer/status` is owner-only. Already fixed before it
reached this log: `afa09f7` on `v3` sends the topic to the `owners` room only
(`OWNER_TOPICS` in `app/web/socketio_bridge.py`, regression test
`test_observer_status_reaches_owners_only`); `77114c2` on `dev` sends it to
the `demo_owner` room in demo mode. `/api/v1/ws` already sent it to owners
only. `app/observer_auth.py` untouched. The test server runs `afa09f7`. The
demo box ran `9396e0f`, without the fix, until Marek's yes on 2026-12-14:
`mcupdate` brought it to `c2151a3` (fix included, healthy, radio receiving).

## T9: pick path hops by name or on the map

Contact page → Paths → "Set path" asks for hop hashes typed as hex
(`ee6ccf`, 1/2/3-byte width). Marek wants the same pickers the Radio tab's
Trace path tool has ("Add repeater" with a name search, "Pick on map"), for
every contact type with a path: repeaters, companions (DM) and rooms. Commit
only; the next beta waits for further changes Marek has planned.

## T10: WebView → mc-app migration, part 1 — repeater console

First item of a series that moves the web UI tools the app opens in a
WebView ("W interfejsie WWW" on the repeater page) into native screens. Part
1 is the repeater command line, the weakest web tool today. Wanted: like the
companion Console, with a remembered command history that can be cleared and
the results of the last commands in the console window. Commands go to the
repeater as typed, so custom firmware commands work too.

Server side exists: the `/api/v1` operation `repeater.cli` (owner, admin
login on the repeater) sends the text verbatim. It refuses only `region load`
(it would swallow the commands after it) and asks for `confirm_name` before
commands that can lock the owner out (`cli_needs_name`). Length is capped
per firmware (`check_command_length`). No API change expected.

T10 result: native console in `repeater_console_page.dart`, via the
`repeater.cli` operation; web CLI tile removed from the repeater page;
lock-out commands ask for the repeater's name; secrets masked and kept out
of the history; history button and a favourite-commands editor shared by all
repeaters. Series plan: `docs/webview-migration.md` in mc-app. Next part
named by Marek: repeater neighbours ("Sąsiedzi", operations
`repeater.neighbours` and `repeater.neighbour_remove`).

## T11: native repeater neighbours (migration part 2)

Native screen in place of the web "Sąsiedzi" tile: list (names from
contacts, SNR, heard ago), details with contact and map links, remove
(admin, only "applied" counts), discover and remove all (confirmed), a map
with SNR-coloured lines, and CSV export to the share sheet. Removal checked
on a real repeater with Marek's yes.

Server needs: the console (T10) and neighbours (T11) use `repeater.cli`,
`repeater.neighbours`, `repeater.neighbour_remove` and `repeater.action`
from mc-webui `b098ad6` (2026-12-01); the app checks no feature flag for
them. T2-T5 and T9 need nothing new. The native Observer and Analyzers
screens of beta.15 need revision 10 (current `v3`) and fall back to the web
UI without it.

## T13: native repeater settings (migration part 3)

The largest part so far. Server side exists in `/api/v1` operations:
`repeater.settings.read` (admin, progress, cancellable) and
`repeater.settings.write` (`check_write`: admin, each value checked and fitted
to the firmware's command length), plus `repeater.action` for actions. Phone
tests wait until Marek is back; no release until he says so.

T13 state (2026-12-15): native settings screen on `claude/webview-settings`
(26 fields of the web pane in six groups, read all/group/field with progress
and cancel, cached last reads per server and repeater, only changed fields
written after an old → new confirmation, radio changes need the repeater's
name, admin password typed twice; an actions menu: zero-hop and flood
advert, clock sync, reboot, power off). The app now handles the
`operation.progress` WebSocket frame. Regions stay a web tile (candidate
for part 4). No API change. Phone test pending.

T13 released 2026-12-15 in mc-app 1.0.0-beta.18 (versionCode 24, `ff04537`),
on Play internal testing, tester guide published. On PL-KRA Wegrzce 2 all 25
fields read; writing from the new screen was not tried on a real repeater.
Next candidate for part 4: regions (still a web tile).

## T14: native regions, repeater page layout, route map (2026-12-15)

Briefed by Marek directly in the "mc-app changes" session. Regions use
`repeater.regions.read` / `repeater.regions.edit` (no API change), with the
web UI's guards (no duplicate names, no move under itself, default scope only
after a good read, a possibly truncated last name locked). The repeater page
drops the "In the web UI" section; a tap-for-tooltip (i) icon is the new
app-wide convention. The route map (and Trace path) loses the name labels,
shows a bubble on tap and draws thinner lines. Phone test pending; region
writes only with Marek's yes per change.

## T15: no way to choose the app language

mc-app follows the phone's system language only (`MaterialApp` with
`supportedLocales` and no `locale`); the web UI's language cookie lives in the
WebView and does not reach the native screens. Android 13+ per-app language
(Settings → Apps → mc-app → Language) is not offered either, because the app
declares no `localeConfig`. Fix idea: a language setting in the app
(system / English / Polski), plus `android:localeConfig` so the system
per-app picker works too.

## T17: repeater tools by login role

Source: `mc-webui-materials/Analysis/CLIENT_FEATURE_repeater_guest_access_v1.19.0.md`
(firmware v1.19.0). A guest session gets four logged-in requests (status,
telemetry base values, neighbours, owner info + version), plus three
anonymous ones over a direct route; everything else times out silently. mc-app
shows every repeater tool whatever the session role. App part: gate the tools
by role (none / guest / read-only / admin). Server items named in the report,
to be handled in this thread when the app session reports them: blank-password
guest login, role from `acl_permissions & 3` (read-only is labelled GUEST
today) and `fw_ver_level` kept in the session, owner info + version via
request `0x07` (needs `meshcore>=2.3.20` or a raw frame), clearer stale-session
timeouts.

## T18: server items from T17 (from the mc-app session, 2026-12-15)

The app works with revision 10 today; none of these blocks it. Priority order:

1. **Role label.** `repeater_admin.login()` sets `role = 'admin' if is_admin
   else 'guest'` for repeaters, so read-only (1) and read-write (2) logins come
   back as `guest`. `RepeaterLoginResult.role` already allows `read_only` and
   `read_write`: fill it from `acl & 3` as rooms do (`role_from_login`).
   Optional: `RepeaterSession.role` (nullable on old firmware) and
   `last_login_role` widened in the DB, which is an enum change.
2. **fw_ver_level.** Dropped in `app/radio/repeater.py` `login()` and in the
   session dict. Keep it; expose `RepeaterSession.fw_ver_level` and
   `RepeaterLoginResult.fw_ver_level` (int, nullable). Gates 0x07 (>= 2).
3. **Owner info + firmware version.** New operation `repeater.owner_info`
   `{public_key}` → `{firmware_version, name, owner}` via request `0x07`
   (`meshcore>=2.3.20` `req_owner_info_sync`, or a raw `CMD_SEND_BINARY_REQ`)
   under the repeater lock; need login, no rooms, cancellable; feature string
   `repeater.owner_info`. Today's `repeater.owner` is the anonymous 0x02
   (no version, direct route only, rate-limited).
4. **Clock.** `repeater.clock` needs a login, but the firmware answers it
   anonymously (direct route only, rate-limited). Relax it with a feature
   string, or fall back to the login's `server_timestamp`.
5. **Stale session (optional).** A session field such as `unanswered` or
   `last_answer_at`, so clients can tell an evicted guest session.
6. **Web UI.** The legacy `POST /api/repeaters/<pk>/login` and
   `repeater-manage.js` `doLogin` cannot send a blank password (report §3.1),
   so a guest cannot log in to a repeater with default settings from the web
   UI. The app's `repeater.login` already accepts "".

New fields reach the app only through the typed models generated from
`docs/v3/openapi-v1.json`: ship them in revision 11, with a feature string
for each new operation or relaxed gate.

T17 app state (2026-12-15): role from the session's ACL byte
(`permissions & 3`); guest / read-only / read-write keep status, telemetry,
clock and neighbours (export only), while console, settings and regions are
greyed out with "needs an admin login" under (i). Not logged in: every tool
asks to log in first. Two unanswered status/telemetry/neighbour requests
offer "log in again" (clock excluded, it goes anonymous on air). Note: a
blank password gives the role the repeater keeps for this radio's key in its
ACL; only a repeater that does not know the key makes it a guest. Owner info
+ version waits for T18 item 3.

T18 item 3 is now the one that matters (2026-12-15): Marek, logged in as a
guest on PL-KRA Wegrzce 1, saw neither the owner nor the firmware version.
Contract agreed with mc-app (`f461dfd` on `claude/repeater-roles` already
uses it): operation kind `repeater.owner_info`, feature string
`repeater.owner_info` in `GET /api/v1/server` features, params
`{public_key}`, result `{name, owner, firmware_version}` (all strings), for
any logged-in role. Without the feature the app falls back to the anonymous
`repeater.owner` (`{contact}` → `{name, owner}`, no version).

**T18 done on the server (2026-12-16), `/api/v1` revision 11**, one commit per
item on `claude/hopeful-bun-b50b74`:

| Item | Commit | What |
|---|---|---|
| 3 owner info | 238d000 | `repeater.owner_info` `{public_key}` → `{name, owner, firmware_version}`, any logged-in role, not for rooms, feature `repeater.owner_info`. meshcore stays 2.3.19: request 0x07 is sent raw (`send_binary_req` + generic `BINARY_RESPONSE`), the library's `req_owner_info_sync` is used once present |
| 1 role | a0eda92 | Login `role` from `acl_permissions & 3` (admin, read_write, read_only, guest); new `RepeaterSession.role` (null on old firmware). `last_login_role` stays admin/guest: v1 cannot widen that enum |
| 2 fw_ver_level | 0584dd5 | `RepeaterLoginResult.fw_ver_level`, `RepeaterSession.fw_ver_level` (nullable); `owner_info` refused without sending (RadioRejected) when the login said level < 2 |
| 4 clock | 0091c50 | `repeater.clock` needs no login (anonymous 0x03), feature `repeater.clock.anonymous` |
| 5 stale session | 577567d | `RepeaterSession.last_answer_at` and `unanswered`: the session's own requests (status, telemetry, mma, acl, neighbours, owner_info; the login counts), not the anonymous ones |
| 6 web UI | b1b0842 | An empty password in either web UI login prompt (and in `POST /api/repeaters/<pk>/login`) is a blank guest login, never saved; no password still means the saved one |

T17 app part done (2026-12-16, mc-app `claude/repeater-roles` c3c9440, on top
of `claude/app-language`): checked on Marek's phone in every role. Admin: all
tools; guest / read-only / read-write: status, telemetry, clock, neighbours
(export only) and owner + version, the rest greyed out; not logged in: owner
and name through the anonymous `repeater.owner`, the anonymous clock. On air,
`repeater.owner_info` as a guest on PL-KRA Wegrzce 1 gave v1.14.1-467959c.
The revision 11 session fields (role, fw_ver_level, last_answer_at,
unanswered) are not used by the app yet. Going out as 1.0.0-beta.20 with
T15-T17 (Marek's yes).

Released 2026-12-16: mc-app 1.0.0-beta.20 (versionCode 26) with T15, T16 and
T17 on Play internal testing; mc-app `main` 12e0da4, tester guide updated.
Later, not urgent: use the revision 11 session fields in the app (needs a spec
regeneration in mc-app).

## T19: repeater screen, adverts and regions for every role (2026-12-18)

From Marek, with screenshots of PL-KRA Wegrzce 2 (admin session) in mc-app:

1. **Advert buttons missing.** The repeater screen has no "Advert" (zero-hop)
   and "Flood advert". Admin only. The server already has them:
   `repeater.action` with `zerohop_advert` and `flood_advert` (CLI
   `advert.zerohop` and `advert`), so this is app-only.
2. **Regions for non-admins.** Regions are admin-only today (the tree is read
   over CLI). Report §4.5: the anonymous request `0x01`
   (`ANON_REQ_TYPE_REGIONS`, `req_regions_sync`) works for anyone, logged in
   or not, and returns the repeater clock plus a flat, comma-separated list of
   the regions it forwards flood for (no hierarchy, no deny flags, no
   home/default marker). Direct route only, 4 anonymous requests per 3 minutes
   for all senders together. Needs a new server operation (revision 12) and a
   read-only list in the app for non-admins; admins keep the full tree and
   editing.

**Server, item 2:** `c8825ff` adds the operation `repeater.regions.anonymous`
(params `{public_key}`, result `{regions: [string], repeater_time}`), feature
`repeater.regions.anonymous`, API revision 12. No login, not rooms. meshcore
2.3.19's `req_regions_sync` drops the clock (reads it as a tag), so the server
waits for the BINARY_RESPONSE itself. Suite green except the known flaky
`test_ws_live` ping test. Not yet pushed or deployed.

T19 checked on Marek's phone (2026-12-18): the regions list for non-admins
and both adverts work. App change in mc-app `claude/repeater-adverts-regions`
0fb851e, not pushed, no beta yet.

## T20-T26: DM screens, DM details, channel auto-resend (2026-12-18)

From Marek, with screenshots (web UI DM chat, mc-app DM chat, contact,
paths, message details, route map, settings, channel bubble):

- **T20 (app) contact actions from the DM chat.** The web UI DM chat opens
  the contact info (paths, Direct/Flood, keep path, auto-retry) from an (i)
  button. mc-app's DM chat has only search. Add a three-dot menu next to it
  with what the contact screen has (paths, map, share, ping, trace...).
- **T21 (app) "Set Direct" in the Paths screen**, as the web UI contact info
  has (next to "Restore flood").
- **T22 (app) details of a sent DM** like channel message details: the route
  as a tappable path that opens the route map (one path, so no "All paths").
- **T23 (server + app) details of a received DM.** Today only sender, time,
  SNR, hops, hash size. Source: `mc-webui-materials/Analysis/
  CLIENT_FEATURE_dm_inbound_path_v1.19.0.md` (the inbound path from
  `RX_LOG_DATA`, correlated on the server).
  Server part done (2026-12-18, revision 13, feature `message.dm_echoes`):
  TXT_MSG frames to this radio are matched with the DM on sender hash, route
  (raw path_len byte) and SNR; an incoming DM has `echoes`, `packet_hash`
  (TXT_MSG type byte), `rssi`, and `GET /messages/dm:<id>/echoes` lists the
  copies (path sender to us). Direct-routed DMs: one copy, empty path.
  Offline-queued DMs: none. Web UI not changed. T21 needed nothing (`PUT
  /contacts/{key}/path` with `path: ""`), nor T24 (`dm_retry` in `/settings`).
- **T24 (app) DM retry settings in mc-app**, today web UI only (Settings >
  Messages). Proposed place: the Radio screen, "DM settings".
- **T25 (server + app) automatic channel resend.** When no echo comes back
  after the three checks, resend the same packet ("Repeat on air")
  automatically after a configurable delay (5-10 s), check three times
  again, and mark the message as failed (an icon instead of the repeater
  count) if still nothing.
  Server part done (2026-12-18, revision 13): the server waits 15 s for a
  repeater echo, then `channel_resend.delay` (default 10 s, on by default),
  resends once, waits 15 s more and sets `echo_state` failed (`waiting` /
  `resent` / `heard` / `failed`, `auto_resent`; message.updated). Web UI
  shows a small red icon instead of the count. Checked live on the local
  radio (heard path); failed path covered by tests/test_echo_state.py.
- **T26 (app) flicker.** The three echo checks after a channel send redraw
  the whole chat.

T23/T25 on `v3` 31dc074 (revision 13), on the test server. Follow-up for the
next version (Marek: keep it on the list): T25 `echo_state` "failed" means
"this radio heard no repeat", not "the mesh never got it". Seen at 18:05 on
#test (msg #163915): failed, yet the analyzer has the packet
(5E6468E775C91704) from 6 observers over 10 hops. Later resends make no echo
by design (repeaters drop a hash they already forwarded). To change: the
`echo_state` description in `app/api/v1/openapi.py` (regenerate the spec, no
revision bump) and the web UI tooltip `chat.msg.echo_failed_title` in
`app/translations/en.json` / `pl.json`, e.g. "No repeater was heard
repeating it (it may still have gone out)"; mc-app may want the same wording.
Done in the commit after a534b45 (spec text and both tooltips, no revision bump).

## T27-...: next batch (from 2026-12-22)

Collected for the next mc-app beta. **No beta until Marek says so**, after
all changes of this batch are done.

- **T27 (app + server) a DM to a contact that is not on the radio.** The
  bubble says "nie wysłano (not_found)". Diagnosed 2026-12-22 on DNL-b: Marek
  swapped the test server's board (Heltec V4 to V3, the V4 had a high noise
  floor); the identity moved, the contact list did not, so 20 contacts became
  cache only (`source='advert'`). `_resolve_dm_recipient`
  (`app/services/direct.py`) refuses correctly before sending; the message is
  the defect. App: say the contact is not on the radio (`errNotOnDevice`
  exists) and offer "Wgraj do radia" from the failed bubble; for older
  servers treat `not_found` with `onDevice == false` the same. Server: answer
  409 `not_on_device` instead of 404 `not_found`, for DM sends only
  (`message.resend` has its own `not_found`), with a note in the spec.
  Ideas, decided by Marek 2026-12-22: a hint above the message field before
  typing is T32; an offer to restore contacts to the radio after a board swap
  is deferred.
  Server part done (2026-12-22, revision 14, feature `dm.not_on_device`): 409
  `not_on_device`, nothing sent, the `client_id` stays free for a repeat after
  a push. Room posts get it too (same send path). The 2.x route keeps its 404
  and its readable text.
- **T28 (app) repeater screen: a failed button keeps its name.** After a
  failure "Pobierz stan" turns into "Spróbuj ponownie", so one can't tell what
  would be retried. The same for telemetry, owner and version, clock and any
  other button there. Keep the original label; the red text already says to
  try again.
- **T29 (app) "Zachowaj ścieżkę" in the Paths screen.** The web UI contact info
  has two switches mc-app lacks:
  - *Keep path* (`no_auto_flood`, per contact): after the direct attempts and
    the saved paths fail, DM retries do not reset the path and do not fall back
    to flood. Ignored when the radio has no path for the contact: the first
    sends then flood anyway (`_retry_body`, scenarios 1 and 3). `/api/v1`
    already reads and writes it (`PATCH /contacts/{public_key}`,
    `no_auto_flood`), so no server change. mc-app only shows a lock icon when it
    is on; add a switch for owners, with the limits under (i).
  - *Auto retry* does nothing: it posts `{enabled}` to `/api/dm/auto_retry`,
    which only knows the numeric settings (400), and the GET has no `enabled`,
    so it always shows "on". The server always starts the retry task. Do not
    port it. Removed from the web UI 2026-12-22 (Marek's yes); the endpoint
    stays, Settings > Messages uses it. The attempt counts live in DM settings
    (T24).
- **T30 (server + web UI + app) contact cleanup: fix, extend, go native.** The
  mc-app menu item opens the web page (`/contacts/manage?section=cleanup`).
  - *Bug:* preview with "Ostatnia zmiana" fails with `int - str`.
    `ContactsService.device_contacts()` always returns `lastmod: ''`, and
    `_filter_contacts_by_criteria` (`app/routes/api.py`) subtracts it. It can
    never have worked since that field is empty; the nightly job fails the same
    way. **Do not "fix" it by reading '' as 0:** no timestamp counts as
    inactive, so every radio contact would match. Use `last_seen` ("Ostatnio
    słyszany", server clock) instead: `last_advert` is the sender's clock, and
    the DB's `lastmod` moves on every write.
  - *Today:* radio contacts only; name fragment, type, age. The delete runs the
    filter again, so it may delete other contacts than the preview showed.
  - *Test server, 2026-12-22:* 6446 contacts, 60 on the radio. Not heard for
    180+ days: 2314. No position: 1953. 300+ km from Kraków and silent for 30+
    days: 866. First and last heard on one day: 2286. Sender clock in the
    future or before 2024: 182. Names used by several keys: 292.
  - *Scope, accepted by Marek 2026-12-22:* scope (radio, app memory, both) with the
    matching `delete` scopes; filters: name contains / does not contain, type,
    last heard, farther than X km from own node, no position, heard on one day
    only, same name as a newer contact. Never matched: protected contacts,
    contacts with DMs, My Repeaters, repeaters in saved paths, logged-in rooms.
    Preview with ticks and reasons; delete exactly the ticked keys as a
    cancellable operation with progress, after a database backup. One filter
    engine on the server for `/api/v1`, the web page and the nightly job.
    Warn that a forgotten repeater shows as a hash in routes until heard again.
  - *Server and web UI done* (2026-12-22, revision 14, features
    `contacts.cleanup`, `contacts.cleanup.nightly` (GET/PATCH
    `/contacts/cleanup/settings`) and `operations.progress`): rules in
    `app/domain/contact_cleanup.py`, the rest in
    `app/services/contact_cleanup.py`; `POST /api/v1/contacts/cleanup/preview`,
    then `POST /api/v1/contacts/cleanup` with the keys (operation, backup
    first, exclusions checked again inside the delete). The 2.x routes
    `preview-cleanup` and `cleanup` are gone. On a copy of the test server's
    database (6440 contacts, throwaway container): a preview takes 0.3 s, the
    delete of cached contacts runs at about 330 a second.
  - *Added to the scope:* blocked contacts are kept back too, since forgetting
    one would unblock it. Ignored ones are deleted, with a warning. "Heard on
    one day only" leaves out contacts first heard today.
  - *Also kept back* (Marek, 2026-12-22): favourites (`favourite`, the
    contact's flag, which stays with a contact that is only in the app memory)
    and contacts with saved paths of their own (`own_paths`).
  - *Live delete test* (2026-12-22, local container with a real radio, own test
    contacts, run by the mc-app session): all three scopes, the kept-back
    reasons and a cancel during the backup and the delete behave as specified.
    About 2 contacts a second leave the radio. The backup took 30 to 38 s there
    (165 MB on a Windows bind mount); a cancel during it waits for its end and
    deletes nothing. Not tried live: a radio that stops answering, the nightly
    run.
  - *Nightly job, settings of 2.x:* `last_advert` goes on with both
    conditions (the old date and `last_seen`) until the filters are saved
    again, so it never deletes more than before; `lastmod` (failed every
    night) and settings without days are switched off with a note on the page.
    The job now has its own copy of the filters: editing the form no longer
    changes what goes at night.

T27-T30 checked by Marek on his phone against the test server (`v3` 502bf71,
revision 14), 2026-12-22 batch: everything works. App side on mc-app branch
`feat/t27-t30-batch`, not pushed; the beta waits for Marek's word.

Released 2026-12-22: mc-app 1.0.0-beta.22 with T27-T30 (mc-app `main`
550fa4e), uploaded to Play by Marek, tester guide updated. Demo box updated to
`v3` 502bf71 (revision 14), row counts unchanged, guests still get 403 on the
cleanup and settings writes. Its nightly cleanup (types 2, 3, 4, no number of
days) was paused by the update, as designed: the owner has to set the days and
switch it on again. The demo disk is 6.9 GB; the build filled it once.

## T31-...: next batch (from 2026-12-22)

- **T31 (app) hide "Porządki w kontaktach" from viewers.** A viewer (every
  demo guest) sees the item in the Contacts menu; it opens the web page and
  the server refuses the cleanup (403). Show it to owners only, there and in
  the web tools list if it is offered there. Marek's yes, 2026-12-22.
  Also waiting for the next release: guide fix b92bdac on mc-app
  `feat/t27-t30-batch`, committed and published, not pushed.
- **T32 (app) say before typing that a contact is not on the radio.** Follows
  T27: today the user learns it only from the failed bubble. When a DM
  conversation opens and the contact has `onDevice == false`, show a hint above
  the message field with the "Wgraj do radia" action T27 added; it goes away
  once the contact is on the radio. Marek's yes, 2026-12-22.
  Rooms get the same hint, in place of the "log in to post" banner; viewers
  see nothing, as they cannot push.

T31 and T32 are done in the app (2026-12-22, no server change): ff2b1bc and
fff9360 on mc-app `claude/t31-t32-batch-421257` (base b92bdac), 636 tests pass.
Checked by Marek on his phone (dev build of fff9360), 2026-12-22: works.

mc-app 1.0.0-beta.23 (versionCode 29) with T31, T32 and the guide fix b92bdac:
mc-app `main` afacf33, pushed 2026-12-23, 636 tests pass. Signed and checked
(signer of the published app, native libraries), files in
`F:\Dev\mc-app-release\1.0.0-beta.23\`. Tester guide published
2026-12-23 (previous page index.html.bak-beta22b). Uploaded to Play by Marek.

## T33-...: next batch (from 2026-12-25)

- **T33 (demo hosting) phones lose the demo's notify socket every 55 s** (close
  1006) and reconnect: battery for every demo user, no lost message known.
  Reported by the direct mode session, also in logs of 15 December; the test
  server is not affected.
  Diagnosis (from code and the demo's public answers; the 30 s limits were
  then found in HAProxy's defaults): the demo sits behind HAProxy on OPNsense, and the numbers fit an idle
  timeout of 30 s, HAProxy's usual client/server value, not 60 s. The server's
  first ping goes out 25 s after the connect; the interval the app asks for
  (`serverPing` = 60) counts only from then, so the next one is due at 85 s, and
  the app's own ping at 60 s. The link is silent from 25 s and is cut at
  25 + 30 = 55 s. The full stream (ping every 25 s) stays under the limit.
  Fix, set 2026-12-25 about 13:54 with Marek's yes: `timeout tunnel 1h` in
  OPNsense, HAProxy, backend `demo-mc-webui_pool`, "Option pass-through" (undo:
  clear the field, Apply). Confirmed the same day on the demo box (open sockets,
  read-only): a phone's two sockets stayed the same for 2 min 15 s, past two
  cuts of the old limit. Not checked: a long run in Doze, mobile data (that way
  also goes through Cloudflare). It needs
  no code, no release and no extra wake-ups. A 25 s ping would also work, but
  wakes every phone more than twice as often.
- **T34 (app) keep the notify socket alive behind a 60 s idle limit.** Follows
  T33: 60 s is exactly nginx's default idle limit, so testers with an own nginx
  may lose the link too. Set `serverPing` (`service_handler.dart`) and the app's
  own ping (`WsTiming.pingEvery`, `ws_client.dart`) to 50 s, with their comments
  and tests. No server change. Marek's yes for the next beta, 2026-12-25.
  Done the same day: 9b406df on mc-app `main`, pushed, 732 tests pass. The
  app checks its ping every 15 s, so 50 s would still have gone out at 60 s: it
  is due after 40 s instead, sent after 55 s at the latest. The server ping is
  50 s. Not checked on a phone or behind an nginx.

- **T35 (server texts, docs) a reboot rarely fixes a radio clock that is
  ahead.** mc-webui promised it would. Read in firmware 1.19: at boot the
  companion sets its clock to the newest `lastmod` of its contacts plus 1 s, and
  every advert, message or path received meanwhile stamped a contact with the
  future time. That also overrides a hardware clock; with no contacts, a
  hardware clock or the ESP32's memory keeps the wrong time over a restart. The
  way back: take every contact with a future change time off the radio, keep an
  older one, restart at once. A GPS fix sets the clock backwards too. A
  repeater has no contact list: `clkreboot`, then Sync clock.
  Done 2026-12-26: the hourly sync's log warning, `docs/troubleshooting.md` (new
  section "Radio clock is ahead"), user guide, operations, the old What's new
  entry, docstrings. The translations made no such promise. The steps come from
  the source code, not tried on a radio.
  Idea, not decided: the radio's contact change times in the API, so that the
  affected contacts can be listed (v1 leaves `lastmod` empty).

- **T36 (server) changing repeater settings and regions.** From an independent
  review of the same code in mc-app, passed on by the PM session 2027-01-01;
  each point checked in the code and in firmware 1.19. All five were real.
  1. Moving a region that denies flood: `region put` allows flood again, and when
     its answer was lost (or said nothing known, or the operation was cancelled)
     the deny was not put back. Now it is, asked for twice; when the node does
     not confirm it, the operation fails with `flood_unsure` (504), and the 2.x
     page shows the same in words.
  2. Numbers the firmware casts to one byte are refused before sending
     (`flood.max`, `.unscoped`, `.advert`, `path.hash.mode`, `multi.acks`,
     `int.thresh`, `agc.reset.interval`, `tx`), and text in them (read as 0).
  3. `owner.info` over 119 bytes is refused.
  4. Home or default set to another region than the one asked for is no success.
  5. A tree without its last newline, or one that fills the buffer, is reported
     as truncated; its last line is not used for a move.
  `/api/v1` revision 16, feature `repeater.checked_changes`.
  Tried by Marek on a real repeater through the web page, 2027-01-01: a region
  that denies flood still denies it after a move, and 130 characters of
  `owner.info` are refused. Not tried live: a lost answer to the move.
- **T37 (server, docs) another web port.** The health check in both compose files
  follows `FLASK_PORT`, read in the container; `update.sh` and `update-image.sh`
  ask the container for its port; "Changing the web port" in
  `docs/troubleshooting.md` (`.env` wins over the compose default, ports browsers
  block). An override file with its own health check still wins. The watchdog
  has no fixed port. Port 5000 in the HTTPS guide is the default and stays.
- **T38 (server) a dead TCP link is noticed sooner.** After 45 s without anything
  the liveness watcher (every 60 s) asks the radio for its time, twice at most,
  10 s each: no answer means a reconnect, so a dead link is found in about 1 to 2
  minutes instead of 5 to 6. A radio that answers is left alone, also after 300 s
  of a quiet mesh. It takes the send lock without waiting, so a running command
  is not disturbed; the 300 s rule is left for that case. The answer does not
  count for `/health/strict`. Tested on a fake radio only.

T36 to T38 are on `v3` (2c51962), on the test server and the demo since
2027-01-01. T38 in the first 6 hours there (14:12 to about 20:27, from the logs):
no reconnect on either, with 128 and 144 gaps of 45 s or more between logged
packets, the longest about 260 s. That the radio was asked and answered in them is
inferred (a good answer is not logged). A real dead link was not seen yet.

- **T39 (server) a slow link cost the app its pairing** (Marek, 2027-01-02, phone
  on LTE through a VPN; the app side is B23). `/api/v1/ws` waited 3 s for the
  auth frame, then closed with 4001, the code of a revoked token, even when the
  handshake carried a valid `X-MC-Token`. mc-app takes 4001 as final.
  - A valid `X-MC-Token` in the handshake is enough: `ready` comes at once. The
    auth frame installed apps still send is ignored, before or after the resume.
  - No auth frame in time: 1008, as for a late resume. Installed apps retry it
    with backoff. Something else as the first frame (junk, a resume): 1008 too,
    since no credential was presented, so none was refused.
  - 4001 is left for a credential that is refused (bad token, missing CSRF
    value) or revoked.
  - Unchanged: 3 s and the small pools for clients without a credential, the
    origin check, the CSRF value for a browser with a cookie (its cookie alone
    is not accepted), the second look-up after joining.
  - No new API revision or feature: no field was added and a client needs to
    test nothing. It keeps sending the auth frame.

  Live, both builds under gunicorn, the frame 4 s late with the token in the
  handshake: before, 4001 at 3.0 s; after, connected and live. Without the
  token: 1008 at 3.0 s. Not tried with a phone on a slow link yet.

Next beta with server-mode fixes only: do not build it from mc-app `main`, which
now shows direct mode in the published build (testers get that after D4 and D5,
Marek, 2026-12-27). Cut it from 48322b0 (T34 is in it) and bring the fixes to
`main` too. A release branch needs Marek's yes. versionCode 30 is taken in
`main`'s pubspec but was never uploaded: agree the numbers with Marek.

Demo box: the nightly contact cleanup stays off (Marek, 2026-12-22): more
contacts look better on the demo map.
