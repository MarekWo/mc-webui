# Authentication (3.0)

From 3.0 the server has its own login. Whoever reaches the port no longer controls the
radio: the **owner** signs in with a password, and phones, tablets and desktop apps are
**paired devices** with their own token. Design: [ADR-003](v3/adr-003-server-api-auth.md).

## Roles

| Role | Who | Can |
|---|---|---|
| **owner** | you in a browser (password), or a device paired as owner | everything |
| **viewer** | a device paired as viewer, or any visitor of a demo instance | read messages, contacts, channels (without their keys), the map, the path analyzer; send messages only when *Viewers may send messages* is on (always on in demo mode) |

A viewer never gets channel keys, backups, the server log, the console, diagnostics,
MQTT broker details, the update button or the repeater requests that go out over the air.

## First start and upgrades from 2.x

Until a password exists, every page shows **Set the owner password**. It asks for a
one-time **setup code**, printed in the server log and written to `setup-code.txt` in the
data directory (readable by root only: `sudo cat`):

```bash
docker logs mc-webui 2>&1 | grep "SETUP CODE"
```

The code is deleted once the password is set. A visitor who reaches the port first cannot
take the server over without it.

Headless installs can skip the page: set `MC_OWNER_PASSWORD` in `.env`. It is applied at
every start when it differs from the stored one (browsers are then signed out), and the
password cannot be changed from the UI while it is set.

## Forgotten password

```bash
docker exec -it mc-webui python -m app.auth reset-password
```

It asks twice for the new password, signs every browser out and leaves paired devices
alone. Other commands: `status`, `logout-browsers`, `revoke-tokens`.

## Browser sessions

- The session lasts 30 days and is extended while you use it.
- **Menu → Devices** changes the password (other browsers are signed out, paired apps keep
  working) and has **Sign out other browsers**. **Settings → Sign out** ends this one.
- Writes carry a CSRF value from the page; a request from another site is refused.
- Two servers on one host keep separate cookies (the cookie name includes the instance id).
- Behind an HTTPS proxy the cookie is marked `Secure` when the proxy sends
  `X-Forwarded-Proto: https`.

## Paired devices (mc-app)

**Menu → Devices → Pair a device** shows a QR code valid for 5 minutes, once. Choose the
role (owner or viewer) and a name. The QR carries
`mcwebui://pair?v=1&url=<server>&code=<code>[&fp=<sha256>]`:

- `url` is `MC_PUBLIC_URL` when set, otherwise the address your browser used. Set
  `MC_PUBLIC_URL` when the app reaches the server under another name (e.g.
  `https://mc.example.org`).
- `fp` is added only when `MC_TLS_FINGERPRINT` is set: the SHA-256 fingerprint of a
  self-signed certificate in front of the server, so the app can pin it.

Without a camera the app can also ask for the server address and the owner password; the
password is not stored on the device.

Tokens do not expire. The Devices screen lists every device with its role and last use;
**Revoke** ends one at once (its open connections are closed), **Revoke all** ends all.
The role can be changed there too.

Apps send the token in the `X-MC-Token` header, not in `Authorization`, so a reverse proxy
with its own Basic auth in front of the server keeps working.

## Turning it off

`MC_AUTH=off` keeps the 2.x behaviour: everyone is the owner. Use it only when the server
is reachable exclusively through your own protected proxy. Every page then shows a warning
banner, and device pairing is refused (a token minted while auth is off would keep working
once it is switched back on). `MC_AUTH=off` is ignored in demo mode.

## Files

| File | What | Lose it and |
|---|---|---|
| `server/mc-server.db` | password hash, devices (token hashes), browser sessions | everyone signs in and pairs again |
| `server/instance.key` | the per-instance secret: session/CSRF keys, the key that encrypts stored passwords | browsers are signed out; saved repeater and MQTT passwords can no longer be read |
| `setup-code.txt` | the one-time setup code, only until a password is set | a new one is printed at the next start |

Backups made from **Settings → Backup** contain the radio database only: no password
hash, no tokens, no `instance.key`; saved repeater and MQTT passwords inside are
encrypted with `instance.key`.

## Behind a reverse proxy

`MC_TRUST_PROXY=true` trusts one proxy hop's `X-Forwarded-For`. Turn it on only when
port 5000 is not reachable directly (bind it to `127.0.0.1` or keep it off the LAN):
otherwise anyone can forge the header, which also defeats the per-address limits.
Without it (or behind a tunnel that does not pass the client address on) all clients
share the proxy's address, and with it the per-address limits: failed logins of a
stranger then delay your own login (open sessions and paired apps are not affected).

On a demo server (`MC_DEMO=true`) "Try the demo" in the app is limited to 30 joins per
client address and 60 in total an hour. Behind a proxy all visitors share one allowance.
`MC_DEMO_PROXIES` (addresses or networks of the proxy, comma separated) and
`MC_DEMO_CLIENT_IP_HEADER` (the header it puts the client address in, e.g.
`CF-Connecting-IP` behind Cloudflare, or `X-Forwarded-For`, whose last entry counts) give
each visitor their own. The header is believed only from those addresses and only for this
limit; logins and connection limits never read it. Whoever reaches the proxy by another way
may still set it, so the total of 60 an hour is what really holds.

The proxy should read the whole request before passing it on (nginx and Nginx Proxy
Manager do), limit connections and the rate of `/login`, `/setup` and
`/api/v1/auth/*` per client, and time out slow clients.

## What the server withstands

Without a login nobody opens a live connection (Socket.IO), and requests without a login
share a small part of the server's threads: slow or unfinished requests, silent
connections and large bodies do not stop it for those who are signed in, and `/health`
keeps answering. What it cannot withstand, with or without a proxy that does not filter:

- a flood of complete requests or connections: CPU, network and the log are finite;
- while somebody keeps all places for requests without a login busy (24; one address
  gets at most 18), pages and files that need no login are answered 503; logging in and
  pairing have 8 places of their own that a slow client cannot hold, but a flood of login
  attempts can. Who is signed in is not affected;
- repeated wrong passwords from an address make that address wait, also with the right
  password. On a shared address a stranger can so delay **new** devices for as long as they
  go on; a browser that has logged in before is not affected (it has a counter of its own,
  by the cookie `mc_known_<id>`, kept for a year after the last login and ended by a new
  password). Rate-limit per client in the proxy and let it pass the client address on
  (`MC_TRUST_PROXY`);
- in demo mode a visitor is a viewer: visitors can use up the visitors' live
  connections (the owner's are kept free) and send messages;
- with `MC_AUTH=off` everybody is the owner, and none of the above applies.

Back up `instance.key` separately if you want saved
repeater and MQTT passwords to survive a restore onto a new machine.
