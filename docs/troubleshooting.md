# Troubleshooting Guide

Common issues and solutions for mc-webui.

## Table of Contents

- [Common Issues](#common-issues)
- [Device Not Responding](#device-not-responding)
- [Recording a Diagnostic Capture](#recording-a-diagnostic-capture)
- [Docker Commands](#docker-commands)
- [Backup and Restore](#backup-and-restore)
- [Next Steps](#next-steps)
- [Getting Help](#getting-help)

---

## Common Issues

### Container won't start

**Check logs:**
```bash
docker compose logs -f mc-webui
```

**Common causes:**
- Serial port not found → Verify `MC_SERIAL_PORT` in `.env`
- Permission denied → Add user to dialout group
- Port 5000 already in use → [change the web port](#changing-the-web-port)

---

### Cannot access web interface

**Check if port is open:**
```bash
sudo netstat -tulpn | grep 5000
```

**Check firewall:**
```bash
# Allow port 5000 (if using UFW)
sudo ufw allow 5000/tcp
```

---

### Changing the web port

Set the port in `.env` in the mc-webui folder:

```bash
FLASK_PORT=8080
```

and recreate the container:

```bash
docker compose up -d
```

- **Change it in `.env`, not in `docker-compose.yml`.** The `5000` there is only a default: a `FLASK_PORT` line in `.env` wins over it, so editing the compose file changes nothing (and gets in the way of updates).
- **Some ports are blocked by browsers.** 6000 is one of them: Chrome shows `ERR_UNSAFE_PORT` although the server works. Pick another one, such as 5001 or 8080.
- **Other places that name the port:** the firewall rule, the address saved in the Android app, and *Forward Port* in Nginx Proxy Manager if you use [HTTPS](https-setup.md).
- **The container is `unhealthy` after the change:** older versions always checked port 5000, so the [watchdog](watchdog.md) kept restarting a container that worked. Update mc-webui. A `docker-compose.override.yml` with your own health check may stay, but it has to name the right port.

**Check container is running:**
```bash
docker compose ps
```

---

### No messages appearing

**Check device connection:**
```bash
# Check container logs for device communication
docker compose logs -f mc-webui
```

**Check database:**
```bash
# Verify the database file exists
ls -la data/meshcore/*.db
```

**Check System Log in the web UI** (Menu → System Log) for real-time device event information.

---

### Device not found

```bash
# Check if device is connected
ls -l /dev/serial/by-id/

# Verify device permissions
sudo chmod 666 /dev/serial/by-id/usb-Espressif*
```

---

### USB device errors

**Check device connection:**
```bash
ls -l /dev/serial/by-id/
```

**Restart container:**
```bash
docker compose restart mc-webui
```

**Check device permissions:**
```bash
ls -l /dev/serial/by-id/usb-Espressif*
```

Should show `crw-rw----` with group `dialout`.

---

### Device not responding

**Symptoms:**
- Container logs show repeated `no_event_received` errors and restarts:
  ```
  ERROR:meshcore:Error while querying device: Event(type=<EventType.ERROR: 'command_error'>, payload={'reason': 'no_event_received'})
  ```
- Device name not detected (auto-detection fails)
- All commands timeout in the Console

**What this means:**

The serial connection to the USB adapter (e.g. CP2102) is working, but the MeshCore device firmware is not responding to protocol commands. The device boots (serial port connects), but the application code is not running properly.

**What does NOT help:**
- Restarting Docker containers
- Restarting the host machine
- USB reset or USB power cycle (only resets the USB-to-UART adapter, not the MeshCore radio module)

**Fix: Re-flash the firmware**

The MeshCore device firmware is likely corrupted. Re-flash the latest firmware using the MeshCore Flasher:
1. Download the latest firmware from [MeshCore releases](https://github.com/ripplebiz/MeshCore/releases)
2. Flash using [MeshCore Flasher](https://flasher.meshcore.co) or esptool
3. Restart mc-webui: `docker compose up -d`

This can happen after a power failure during OTA update, flash memory corruption, or other hardware anomalies.

---

### BLE Connection Issues

If using Bluetooth Low Energy (BLE) transport, see the dedicated [Bluetooth Pairing Guide](meshcore_bluetooth_pairing.md) for setup and troubleshooting, including:
- Host preparation (BlueZ configuration, `ControllerMode = le`)
- Pairing with fixed PIN
- Trusting the device for automatic reconnection
- Diagnosing connection loops and stale BlueZ connections

---

### Map is empty, or a route is drawn across the whole world

If the contacts map comes up blank once **Cache** is switched on, while the same map with **Cache** off looks fine — or if the Path Analyzer draws a route as one long line stretching across the globe — the cause is a contact whose advert was corrupted in flight and now claims an impossible position, such as a latitude of 1642 degrees.

The map fits itself around everything it is given, so a single such entry zooms it out until that point is on screen and pushes every real contact outside the window. Nothing is wrong with the contacts you cannot see.

Fixed in 2.13.0: impossible positions are discarded on the way into the cache and again on the way out to the browser, so **updating is enough** — the cache heals itself and nothing needs to be deleted. The affected contacts stay in your contact list; they simply no longer appear on any map.

If you want to find them anyway, the System Log (Menu → System Log) records each one as it arrives:

```
Dropping out-of-range advert coordinates for <name> (<pubkey>...): lat=... lon=...
Corrupted advert type for <name> (<pubkey>...): type=...
```

They can be removed under **Contacts → Manage** like any other cached contact, but there is no need to.

---

### Map shows "403 Access blocked" instead of the map

If every map in the app is covered with tiles reading **Access blocked — App is not following the tile usage policy of OpenStreetMap's volunteer-run servers**, the markers are still drawn but the background is not: OpenStreetMap is refusing the map images.

Your browser downloads those images straight from OpenStreetMap, and OpenStreetMap refuses requests that do not say which site they come from (the `Referer` header). Something between the page and OpenStreetMap is removing it. It usually affects one browser or one way of reaching the app, while the same installation works elsewhere — a phone, for example.

The usual causes, most likely first:

- **A reverse proxy in front of mc-webui** (Traefik, Nginx, Cloudflare, …) that adds a `Referrer-Policy: no-referrer` header, often as part of a "security headers" preset. From 2.18.3 the app asks for the referrer on map images explicitly, which overrides that header, so **updating is usually enough**. Otherwise change the policy in the proxy to `strict-origin-when-cross-origin`.
- **A privacy extension or browser setting** that strips the referrer (uBlock Origin in advanced mode, Referer Control, Brave shields, Firefox's `network.http.sendRefererHeader`), or antivirus software that filters HTTPS. The app cannot override these. Try a private window with extensions disabled; if the map appears, allow the referrer for `tile.openstreetmap.org`.

To see which it is, open the browser's developer tools (F12) → **Network**, reload, and click a request to `tile.openstreetmap.org`: a working one has a `Referer` line under **Request Headers**.

---

### Radio clock is ahead

The log says `Device clock is ...s AHEAD of the host`, or the console `clock` shows a time in the future.

mc-webui sets a slow radio clock right by itself, but the firmware refuses to move a clock backwards. **Restarting the radio usually does not help**: when it starts, it takes the newest change time among the contacts stored on it, and every contact heard while the clock was ahead carries the wrong, future time.

- **A few seconds or minutes ahead:** leave it. The clock is right again when real time catches up.
- **Far ahead:** the way back is to remove from the radio every contact it has heard since the clock went wrong (*To cache* in Contact Management keeps them in mc-webui), and then restart the radio at once, before it hears new ones. Keep at least one contact it has *not* heard since then: with no contacts at all, some boards keep the wrong time over a restart. After the restart mc-webui sets the clock forward to the right time, and you can put the contacts back on the radio. If even one contact with a future time stays, the clock is ahead again.
- **A radio with GPS** (switched on, with a fix) normally takes the time from the satellites, also backwards.

**A repeater that is ahead** has no such contact list. Send `clkreboot` in its remote command line (admin login): it resets the clock to May 2024 and restarts the repeater. Then log in again and press **Sync clock**.

This describes MeshCore firmware 1.19, read from its source code.

---

### Contact Management Issues

**Check logs:**
```bash
# mc-webui container logs
docker compose logs -f mc-webui
```

You can also check the System Log in the web UI (Menu → System Log) for real-time information about contact events and settings changes.

---

### Update asks for a GitHub username

`mcupdate` (or a plain `git pull`) stops and waits at:

```
Username for 'https://github.com':
```

even though mc-webui is a public repository that needs no credentials.

This is not an authentication problem, and nothing is wrong with your install.
GitHub's HTTP/2 front end rejects the anonymous `git-upload-pack` request sent
by older git builds — notably the `git 2.39` / `libcurl 7.88` combination that
ships with Debian 12 — and git reports that `401` as a credential prompt.
Press Ctrl+C; typing a username or a token will not help.

**Fix** — tell git to speak HTTP/1.1 to GitHub:

```bash
git config --global http.version HTTP/1.1
```

If it still asks for a username after that, you are updating with `sudo`.
`--global` writes to the config of the user who runs it, and root has its own —
so set it for root as well:

```bash
sudo git config --global http.version HTTP/1.1
```

Setting it on the repository itself works too, and does not care who runs the
update: `cd ~/mc-webui && git config http.version HTTP/1.1`.

Then run `mcupdate` again. From 2.14.0 on, `update.sh` sets this for its own
pull, so the manual command is only needed to update *to* that version — or for
`git pull` commands you run yourself.

### Update fails with "insufficient permission"

`mcupdate` stops at "Git pull failed", just after:

```
error: insufficient permission for adding an object to repository database .git/objects
fatal: failed to write object
```

The Update button in the web UI was used earlier. It runs the update through a
root service, and before 2.21.0 its `git pull` left files in `.git` that only
root can write. Your own `git pull` cannot add to them.

**Fix** — give the folder back to yourself, once:

```bash
sudo chown -R $USER: ~/mc-webui/.git
```

Then run `mcupdate` again. From 2.21.0 on, the update pulls as the user who owns
the checkout and repairs this by itself: with passwordless `sudo` even from
`mcupdate`, and always from the Update button.

---

## Recording a Diagnostic Capture

Some problems cannot be diagnosed from a screenshot or a log excerpt — most often
"my message got no repeater badge". A capture records what the app actually
received from the radio, so whoever is helping you can tell the difference
between *nobody repeated it* and *the repeat never reached the app*.

### Recording one

1. Open **Settings → Diagnostics**.
2. Pick how long to record (5–60 minutes) and optionally add a note describing
   what you are trying to catch.
3. Press **Start recording**. A red **Recording** marker appears in the status
   bar under the chat.
4. **Reproduce the problem** — if it is about a message that gets no badge, send
   that message now and wait a minute or two for repeats to come back.
5. Press **Stop and save**. The capture appears in the list below.

Recording stops on its own after the chosen time, or once the file reaches
25 MB. At most 10 captures are kept; the oldest is dropped when a new one is
saved.

### What is in it, and who should get it

A capture contains **the text of every message received while it was running**,
plus contact names and public keys. It does *not* contain channel encryption
keys or any password you have stored. Treat it as you would a chat export:
only send it to someone you trust.

Each saved capture can be:

- **Downloaded** — send it on however you like.
- **Sent directly** — only if the maintainer gave you an upload token. Paste it
  under **Sending**, then use the upload button on the capture; you get back a
  link to pass on. With no token nothing is ever sent anywhere.

### Reading one (for maintainers)

```bash
python scripts/diag_report.py mc-webui-diag-20260808T124505Z.zip
```

The report opens with the measurement that matters: the device's own
`packets.recv` counter delta over the capture window against the number of
RX-log frames the app actually logged in that same window.

- **Numbers close together** — the companion link is fine. A missing badge means
  nothing in earshot repeated that packet, or the repeat collided with another
  transmission.
- **Device counted far more** — frames are being dropped between the device and
  the app. The firmware buffers four frames and discards the rest silently. This
  is most likely on BLE (one frame per 60 ms), possible on WiFi/TCP under load,
  and effectively absent on USB. Suggest a different transport before looking
  for an app-side cause.

The rest of the report covers frame arrival gaps (bursts are what overrun that
buffer), a per-sent-message verdict, and any warnings from the log. Add
`--frames` for a full frame listing, `--verbose` for payload details.

---

## Docker Commands

### View logs

```bash
docker compose logs -f mc-webui
```

### Restart

```bash
docker compose restart mc-webui
```

### Start / Stop

```bash
# Start the application
docker compose up -d

# Stop the application
docker compose down

# Rebuild after code changes
docker compose up -d --build
```

### Check status

```bash
docker compose ps
```

### Access container shell

```bash
docker compose exec mc-webui sh
```

---

## Backup and Restore

**All important data is in the data directory** (`MC_CONFIG_DIR` in `.env`, `./data` when
unset). This prints it:

```bash
docker inspect mc-webui --format '{{range .Mounts}}{{if eq .Destination "/data"}}{{.Source}}{{end}}{{end}}'
```

### UI Backup (recommended)

You can create and download database backups directly from the web UI:
1. Click the menu icon (☰) → "Backup"
2. Click "Create Backup" to create a timestamped backup
3. Click "Download" to save a backup to your local machine

### Manual backup (CLI)

`sudo` is needed: `server/instance.key` (without it saved passwords cannot be read) belongs to
root, and an archive made without `sudo` lacks it. Stop the container, so the copy is consistent,
and first the watchdog if you installed it: it starts a stopped container again.

```bash
cd ~/mc-webui
sudo systemctl stop mc-webui-watchdog    # only if installed; start it again afterwards
docker compose stop
sudo tar -czf ../mc-webui-backup-$(date +%Y%m%d).tar.gz -C <data directory> .
docker compose start

# Verify backup
sudo tar -tzf ../mc-webui-backup-YYYYMMDD.tar.gz | grep -E "instance.key|mc_.*db$"
```

### Recommended backup schedule

- Weekly backups of the data directory
- Before major updates
- After significant configuration changes

### Restore from backup

```bash
# Stop application (and the watchdog, if installed; start it again afterwards)
sudo systemctl stop mc-webui-watchdog
cd ~/mc-webui
docker compose down

# Move the current data aside, never unpack over it: a leftover .db-wal file
# makes the restored database unreadable ("database disk image is malformed")
sudo mv <data directory> <data directory>-old
sudo mkdir -p <data directory>
sudo tar -xzf ../mc-webui-backup-YYYYMMDD.tar.gz -C <data directory>

# Restart
docker compose up -d
```

---

## Next Steps

After successful installation:

1. **Join channels** - Create or join encrypted channels with other users
2. **Configure contacts** - Enable manual approval if desired
3. **Test Direct Messages** - Send DM to other COM contacts
4. **Set up backups** - Schedule regular backups of `data/` directory
5. **Read full documentation** - See [User Guide](user-guide.md) for all features

---

## Getting Help

**Documentation:**
- [User Guide](user-guide.md) - How to use all features
- [Architecture](architecture.md) - Technical documentation
- [README](../README.md) - Installation guide
- MeshCore docs: https://meshcore.org

**Issues:**
- GitHub Issues: https://github.com/MarekWo/mc-webui/issues
- Check existing issues before creating new ones
- Include logs when reporting problems (use Menu → System Log for easy access)
