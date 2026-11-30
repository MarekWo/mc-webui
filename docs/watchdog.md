# Container Watchdog

The Container Watchdog is a systemd service that monitors the `mc-webui` Docker container and automatically restarts it if it becomes unhealthy or if the LoRa device becomes unresponsive. This is useful for ensuring reliability, especially on resource-constrained systems or when the LoRa hardware hangs.

## Features

- **Health monitoring** - Checks container status every 30 seconds
- **Log monitoring** - Two pattern classes (see [Failure detection](#failure-detection))
- **Automatic restart** - Restarts the container when issues are detected, with a backoff for TCP/BLE radios that restarts do not bring back (see [Restart policy](#restart-policy))
- **Auto-start stopped container** - Starts the container if it has stopped (configurable)
- **Hardware USB reset** - Performs a low-level USB bus reset (unbind/bind or DTR/RTS) if the LoRa device freezes. *Note: USB reset is automatically skipped if a TCP connection is used.*
- **Diagnostic logging** - Captures container logs before restart for troubleshooting
- **HTTP status endpoint** - Query watchdog status via HTTP API
- **Restart history** - Tracks all automatic restarts with timestamps

## Failure detection

`check_device_unresponsive()` scans the last 2 minutes of container logs against two pattern classes:

- **Hard patterns** — any single occurrence triggers a restart. These are the long-standing "device clearly dead" messages: `No response from meshcore node, disconnecting`, `Device connected but self_info is empty`, `Failed to connect after 10 attempts`.
- **Soft patterns** — any of these failing **5 or more times in the last 2 minutes** triggers a restart. Catches the "sluggish but not dead" mode where the firmware briefly stalls on `get_stats_*` / `get_battery` commands (empty-string `concurrent.futures.TimeoutError`) while passive RX still works: `get_stats_core failed:`, `get_stats_radio failed:`, `get_stats_packets failed:`, `Failed to get battery:`, `Failed to get channel`.

## Restart policy

- **USB/serial radios** — every detection restarts the container. After 3 restarts within 8 minutes the watchdog stops the container, resets the device (DTR/RTS, then the USB bus) and starts it again.
- **TCP and BLE radios** — the radio is on the far side of a network link, and a restart cannot bring back a radio that has stopped answering; it only drops in-memory state (repeater logins, DMs being retried). The first 3 restarts in a row happen at once; after that each one waits for a backoff that starts at 2 minutes and doubles up to 15 minutes (`BACKOFF_FREE_RESTARTS`, `BACKOFF_BASE`, `BACKOFF_MAX`). Every skipped restart is logged with the time of the next attempt. While a backoff is running, an app that has not logged `Connected to device:` within 5 minutes of the last restart counts as still down, even if its logs are quiet. During the backoff the app itself keeps trying to connect every 60 s, so a radio that comes back is usually picked up before the next restart is due. The streak ends once the app has connected and then run 5 minutes without a failure; failed attempts logged before that connection no longer count.
- For TCP and BLE the log window never reaches back before the last restart, so errors from the previous run do not trigger the next restart. `/status` shows the current backoff under `restart_backoff`.
- A container that Docker reports as `unhealthy`, or one that has stopped, is restarted or started at once, without a backoff.

In parallel, the app exposes [`/health/strict`](architecture.md#health-endpoints) — a stricter device-health check that the watchdog (or any external monitor) can consume to react before the soft-pattern threshold is reached.

> **Deploy note:** the watchdog runs as a host-level systemd service and is **not** restarted by `mcupdate`. After deploying changes to `scripts/watchdog/`, run:
> ```bash
> sudo systemctl restart mc-webui-watchdog.service
> ```

## Installation

**From Source installation** (a git checkout):

```bash
cd ~/mc-webui
sudo ./scripts/watchdog/install.sh
```

**Docker Hub installation** (no repository) — run this from the folder holding
your `docker-compose.yml`; it downloads what it needs into
`/opt/mc-webui-watchdog`:

```bash
cd ~/mc-webui
curl -fsSL https://raw.githubusercontent.com/MarekWo/mc-webui/main/scripts/watchdog/install.sh | sudo bash
```

Add `MCWEBUI_DIR=/path/to/mc-webui` after `sudo` (`sudo MCWEBUI_DIR=/path/to/mc-webui bash`) if your instance lives
somewhere the installer cannot guess.

Either way the installer will:
- Create a systemd service `mc-webui-watchdog`
- Start monitoring the container immediately
- Enable automatic startup on boot
- Create a log file at `/var/log/mc-webui-watchdog.log`

## Usage

### Check service status

```bash
systemctl status mc-webui-watchdog
```

### View watchdog logs

```bash
# Real-time logs
tail -f /var/log/mc-webui-watchdog.log

# Or via journalctl
journalctl -u mc-webui-watchdog -f
```

### HTTP Status Endpoints

The watchdog provides HTTP endpoints on port 5051:

```bash
# Service health
curl http://localhost:5051/health

# Container status
curl http://localhost:5051/status

# Restart history
curl http://localhost:5051/history
```

### Diagnostic Files

When the container is restarted, diagnostic information is saved to:
```
/tmp/mc-webui-watchdog-mc-webui-{timestamp}.log
```

These files contain:
- Container status at the time of failure
- Recent container logs (last 200 lines)
- Timestamp and restart result

## Configuration (Optional)

**No configuration required** - the installer automatically detects paths and sets sensible defaults.

If you need to customize the behavior, the service supports these environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `MCWEBUI_DIR` | *(auto-detected)* | Path to mc-webui directory |
| `CHECK_INTERVAL` | `30` | Seconds between health checks |
| `LOG_FILE` | `/var/log/mc-webui-watchdog.log` | Path to log file |
| `HTTP_PORT` | `5051` | HTTP status port (0 to disable) |
| `AUTO_START` | `true` | Start stopped container (set to `false` to disable) |
| `USB_DEVICE_PATH` | *(auto-detected)* | Path to the LoRa device for hardware USB bus reset |
| `BACKOFF_FREE_RESTARTS` | `3` | TCP/BLE: restarts in a row before the backoff starts |
| `BACKOFF_BASE` | `120` | TCP/BLE: first backoff delay in seconds, doubled after each further restart |
| `BACKOFF_MAX` | `900` | TCP/BLE: longest backoff delay in seconds |

To modify defaults, create an override file:
```bash
sudo systemctl edit mc-webui-watchdog
```

Then add your overrides, for example:
```ini
[Service]
Environment=CHECK_INTERVAL=60
Environment=AUTO_START=false
```

## Uninstall

```bash
# From Source installation
sudo ~/mc-webui/scripts/watchdog/install.sh --uninstall

# Docker Hub installation
curl -fsSL https://raw.githubusercontent.com/MarekWo/mc-webui/main/scripts/watchdog/install.sh | sudo bash -s -- --uninstall
```

Note: The log file is preserved after uninstall. Remove manually if needed:
```bash
sudo rm /var/log/mc-webui-watchdog.log
```
