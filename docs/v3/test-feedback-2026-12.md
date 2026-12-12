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
