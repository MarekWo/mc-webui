# Web UI inside mc-app: sign-on, deep links, embed mode

API revision 8, features `auth.web_session` and `web.embed` in `GET /api/v1/server`.
Revision 9 (no new feature) tightened the sign-in page: form POST only, requests sent by
another site refused (section 1).
For the web UI screens mc-app does not have natively ("hybrid" screens, stage 4.10).

## 1. Sign-on from the device token

1. The app calls `POST /api/v1/auth/web-session-code` with its `X-MC-Token` (body `{}`).
   Answer `201 {"code", "expires_in": 60, "signin_path": "/auth/app-signin"}`, `Cache-Control: no-store`.
2. The web view opens `signin_path` with these fields **as a form POST** it loads itself
   (`application/x-www-form-urlencoded`; webview_flutter `loadRequest(uri, method: post, body: ...)`).
   Since revision 9 a GET, or a code in the query string, signs nobody in: it is treated like a
   bad code (the code would otherwise land in proxy access logs and history):

   | Field | Required | Meaning |
   |---|---|---|
   | `code` | yes | the one-time code |
   | `next` | no | where to go: a same-site path with its query, e.g. `/repeaters/manage?pubkey=...`. Default `/` |
   | `embed` | no | `app` hides the web UI's own navigation (section 3); `off` ends it |
   | `theme` | no | `light` or `dark` |
   | `lang` | no | a UI language code (`en`, `pl`, ...) |

3. The server answers `302` to `next` and sets its normal session cookie
   (`mc_session_<instance>`, HttpOnly, SameSite=Lax, Secure over HTTPS) plus the embed cookies.

Rules:

- The session has **the device's role, read at every request**: an owner device gives an owner
  session, a viewer device a viewer session, a demo device (`paired_via: demo`) a demo viewer.
  Changing the device's role changes the session's at once; live sockets reconnect.
- The code is **single-use, valid 60 s, bound to the device** that asked for it. Only a device
  token may ask (`403 token_required` for a browser session or the anonymous demo visitor).
  Stored only as a SHA-256 hash, in memory (a server restart voids outstanding codes).
- **Sent by another site: refused** (revision 9), before the code is looked at, with the same
  redirect as a bad code. `Sec-Fetch-Site` decides when present: only `none` (a URL the web view
  or the user loaded) and `same-origin` pass, `same-site` and `cross-site` do not. Without it
  (browsers send it only over HTTPS and to localhost), a foreign `Origin` is refused and a
  missing or `null` one passes. Reason: a cross-site form POST arrives without the browser's
  SameSite=Lax session cookie, so an owner session in that browser could not be seen and would
  be replaced by someone else's viewer session (login CSRF). Residual: on a plain-HTTP instance a
  sandboxed frame (`Origin: null`, no `Sec-Fetch-Site`) still passes; plain HTTP has no
  protection against a network attacker anyway.
- **Bad, used or expired code:** no error page, the redirect to `next` goes ahead unsigned, so the
  guard decides there (login page, or the anonymous viewer on the demo). The app can check the
  outcome with `GET /api/v1/auth/me` from the page if it needs to.
- `next` is a same-site relative path only. Anything else (`https://...`, `//host`, a backslash,
  control characters, spaces) becomes `/`.
- A browser already signed in **as the owner** keeps that session when a viewer code is redeemed
  (the code is spent). A previous app session in the same web view is ended when a new one starts.
- App sessions last 12 hours, sliding. They end when the device is revoked, dropped (demo idle
  expiry or eviction), or by "revoke all devices", the owner's "log out other browsers" and a
  password change. Their sockets are closed with them.
- Rate limit: 30 codes per device per 10 minutes, then `429 too_many_attempts` with `Retry-After`.
- At most 3 unused codes per device: a new one voids the device's oldest unused code (revision 9;
  before, a server-wide cap of 500 dropped the oldest code of any device, so free demo devices
  could void other people's). A server-wide bound of 1000 stays; past it a mint is refused
  with 429, nobody's code is dropped.
- The session cookie of an app session has `Max-Age` 12 hours, the session's own life (revision 9;
  it was 30 days, the password session's). The embed cookies get `Secure` behind a TLS proxy too.
- At most 3 app sessions per device: a fourth sign-in ends the oldest. Expired sessions are purged
  every 10 minutes.
- Failed redemptions are counted per client address only after the lookup, so a valid code is
  never delayed; past 20 failures in 10 minutes from one address they are no longer logged (the
  page is public and would otherwise flood the log). A code is 256 random bits, so guessing is
  not a concern; the cost of a lookup is one hash.
- `MC_AUTH=off`: the code endpoint still answers 201 with a code, and the sign-in page just
  redirects (everyone is the owner). Demo mode: as above, a demo device's session is a viewer.
- CSRF: an app session is an ordinary browser session; the pages carry their CSRF value as before.

## 2. Deep links (`next` values)

All paths are same-site; open them through the sign-in (`next=`), or directly once signed in.
"Owner" = the page refuses viewers (403 page).

| Screen | URL | Who | Parameters |
|---|---|---|---|
| Path Analyzer | `/path-analyzer` | viewer | `days=1..30` time range (default 3, saved choice otherwise); `token=<hop>` a repeater or contact on the route (hex prefix like `a3` / `a3f1`, or a name; `a3>5e` = a sequence); `sender=<name>` messages from a contact; `content=<text>`; `hops=any\|0\|1\|2\|3\|4+`; `hash_size=any\|1\|2\|3\|2,3`; `view=messages\|stats\|routes\|map`. Any of these replaces the saved filters for this visit |
| Path Analyzer, one message | `/path-analyzer?hash=<packet_hash>&path=<hex path>` | viewer | opens the map with that message and echo; looks back up to 30 days. `path` optional (shortest echo) |
| My Repeaters | `/repeaters` | viewer (login owner) | - |
| Repeater management | `/repeaters/manage?pubkey=<64 hex>` | owner | `tool=status\|telemetry\|neighbors\|cli\|settings\|regions\|actions` opens that pane after login (admin-only tools need an admin login) |
| Contact management | `/contacts/manage` | viewer | `section=cleanup` scrolls to contact cleanup with its filters open (native in apps since revision 14, features `contacts.cleanup` and `contacts.cleanup.nightly`) |
| Pending contacts | `/contacts/pending` | viewer | - |
| Existing contacts | `/contacts/existing` | viewer | `sort=`, `order=` |
| Analyzer templates | `/?open=settings&tab=analyzer` | owner to change | - |
| Observer / MQTT | `/?open=settings&tab=observer` | owner | - |
| Diagnostics capture | `/?open=settings&tab=diagnostics` | owner | - |
| Other settings tabs | `/?open=settings&tab=<tab>` | - | `device`, `messages`, `chat`, `interface`, `appearance`, `contacts`, `regions`, `notifications` |
| Archive for a date | `/?archive=YYYY-MM-DD` | viewer | `channel=<index>` the channel to show |
| System log | `/logs` | owner | - |
| Console | `/console` | owner | - |
| Backups | `/?open=backups` | owner | - |
| Updater | `/?open=updater` | owner | opens the menu header with the version and runs the update check; an update shows a link to the update dialog |
| Paired devices | `/devices` | owner | - |
| DM conversation | `/dm?conversation=<id>` | viewer | - |

`/?open=` also takes `path-analyzer`, `repeaters`, `logs`, `console`, `contacts`, `devices`,
`dm`, `search`, `channels`, `device-info` (the same panels inside the chat page); prefer the
direct URLs above, they are lighter. The `open`, `tab`, `archive`, `channel`, `embed`, `theme`
and `lang` parameters are removed from the address bar once read, so a reload does not reopen them.

## 3. Embed mode (`embed=app`)

Given on the sign-in or on any page URL; remembered in cookies, none of them credentials:
`mc_embed` and `mc_embed_theme` for the browser session (send them again at each sign-in),
`mc_lang` for a year. `embed=off` ends embed mode.

- Chat page (`/`): no brand, bell, menu button or floating buttons; the channel picker stays
  (for archives). Settings and backups fill the screen.
- Full-screen pages keep their own toolbars (Path Analyzer filters, repeater back/logout, log
  and console headers): they are the screen's content, not navigation.
- `theme=light|dark` overrides the browser's choice on every themed page (it is also written to
  the web UI's `mc-webui-theme` localStorage key). The console and the system log are always dark,
  as in a browser.
- `lang=` sets the ordinary language cookie `mc_lang` and applies to the same response.
- Closing a screen opened with `?open=` (settings, backups, the updater's menu, a panel) calls
  `McApp.postMessage('{"type":"closed","screen":"<name>"}')` when the page has a JavaScript
  channel named `McApp`. Register one in the web view to pop the screen; without it the chat page
  is left showing.
