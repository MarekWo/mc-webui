#!/usr/bin/env python3
"""
mc-webui Container Watchdog

Monitors Docker containers and automatically restarts unhealthy ones.
Designed to run as a systemd service on the host.

Features:
- Monitors container health status
- Automatically starts stopped containers (configurable)
- Captures logs before restart for diagnostics
- Logs all events to file
- HTTP endpoint for status check

Configuration via environment variables:
- MCWEBUI_DIR: Path to mc-webui directory (default: ~/mc-webui)
- CHECK_INTERVAL: Seconds between checks (default: 30)
- LOG_FILE: Path to log file (default: /var/log/mc-webui-watchdog.log)
- HTTP_PORT: Port for status endpoint (default: 5051, 0 to disable)
- AUTO_START: Start stopped containers (default: true, set to 'false' to disable)
- BACKOFF_FREE_RESTARTS: Restarts for an unresponsive TCP/BLE device before
  the backoff starts (default: 3)
- BACKOFF_BASE: First backoff delay in seconds, doubled after each further
  restart that did not help (default: 120)
- BACKOFF_MAX: Longest backoff delay in seconds (default: 900)
"""

import os
import sys
import json
import subprocess
import threading
import time
import fcntl
from datetime import datetime
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path

# Configuration
MCWEBUI_DIR = os.environ.get('MCWEBUI_DIR', os.path.expanduser('~/mc-webui'))
CHECK_INTERVAL = int(os.environ.get('CHECK_INTERVAL', '30'))
LOG_FILE = os.environ.get('LOG_FILE', '/var/log/mc-webui-watchdog.log')
HTTP_PORT = int(os.environ.get('HTTP_PORT', '5051'))
AUTO_START = os.environ.get('AUTO_START', 'true').lower() != 'false'
BACKOFF_FREE_RESTARTS = int(os.environ.get('BACKOFF_FREE_RESTARTS', '3'))
BACKOFF_BASE = int(os.environ.get('BACKOFF_BASE', '120'))
BACKOFF_MAX = int(os.environ.get('BACKOFF_MAX', '900'))

# Containers to monitor (v2: single container, no meshcore-bridge)
CONTAINERS = ['mc-webui']

# Global state
last_check_time = None
last_check_results = {}
restart_history = []


def log(message: str, level: str = 'INFO'):
    """Log message to file and stdout."""
    timestamp = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    line = f"[{timestamp}] [{level}] {message}"
    print(line)

    try:
        with open(LOG_FILE, 'a') as f:
            f.write(line + '\n')
    except Exception as e:
        print(f"[{timestamp}] [ERROR] Failed to write to log file: {e}")


# USB Device Reset Constant
USBDEVFS_RESET = 21780 # 0x5514

def auto_detect_serial_port() -> str:
    """Detect the serial port (e.g., /dev/ttyACM0) from environment or by-id."""
    env_file = os.path.join(MCWEBUI_DIR, '.env')
    serial_port = 'auto'
    
    if os.path.exists(env_file):
        try:
            with open(env_file, 'r') as f:
                for line in f:
                    if line.startswith('MC_SERIAL_PORT='):
                        serial_port = line.split('=', 1)[1].strip().strip('"\'')
                        break
        except Exception as e:
            log(f"Failed to read .env file for serial port: {e}", "WARN")

    if serial_port.lower() == 'auto':
        by_id_path = Path('/dev/serial/by-id')
        if by_id_path.exists():
            devices = list(by_id_path.iterdir())
            if len(devices) == 1:
                serial_port = str(devices[0])
            elif len(devices) > 1:
                log("Multiple serial devices found, cannot auto-detect single port", "WARN")
                return None
            else:
                log("No serial devices found in /dev/serial/by-id", "WARN")
                return None
        else:
            log("/dev/serial/by-id does not exist", "WARN")
            return None

    if not serial_port or not os.path.exists(serial_port):
        log(f"Serial port {serial_port} not found", "WARN")
        return None
        
    try:
        real_tty = os.path.realpath(serial_port)
        return real_tty
    except Exception as e:
        log(f"Error resolving serial port {serial_port}: {e}", "ERROR")
        return None

def auto_detect_usb_device() -> str:
    """Attempt to auto-detect the physical USB device path (e.g., /dev/bus/usb/001/002) for LoRa."""
    real_tty = auto_detect_serial_port()
    if not real_tty:
        return None

    try:
        tty_name = os.path.basename(real_tty)
        # Find USB bus and dev number via sysfs
        sysfs_path = f"/sys/class/tty/{tty_name}/device"
        if not os.path.exists(sysfs_path):
            log(f"Sysfs path {sysfs_path} not found", "WARN")
            return None

        usb_dev_dir = os.path.dirname(os.path.realpath(sysfs_path))
        busnum_file = os.path.join(usb_dev_dir, "busnum")
        devnum_file = os.path.join(usb_dev_dir, "devnum")

        if os.path.exists(busnum_file) and os.path.exists(devnum_file):
            with open(busnum_file) as f:
                busnum = int(f.read().strip())
            with open(devnum_file) as f:
                devnum = int(f.read().strip())
            return f"/dev/bus/usb/{busnum:03d}/{devnum:03d}"
            
        log("Could not find busnum/devnum files in sysfs", "WARN")
        return None
    except Exception as e:
        log(f"Error during USB device auto-detection: {e}", "ERROR")
        return None

def _read_env_value(key: str) -> str:
    """Read a value from the .env file. Returns empty string if not found."""
    env_file = os.path.join(MCWEBUI_DIR, '.env')
    if os.path.exists(env_file):
        try:
            with open(env_file, 'r') as f:
                for line in f:
                    if line.startswith(f'{key}='):
                        return line.split('=', 1)[1].strip().strip('"\'')
        except Exception as e:
            log(f"Failed to read .env file for {key}: {e}", "WARN")
    return ''

def is_tcp_connection() -> bool:
    """Check if the application is configured to use a TCP connection instead of a serial port."""
    return bool(_read_env_value('MC_TCP_HOST'))

def is_ble_connection() -> bool:
    """Check if the application is configured to use a BLE connection."""
    return bool(_read_env_value('MC_BLE_ADDRESS'))

def reset_esp32_device():
    """Perform a hardware reset on ESP32/LoRa device using DTR/RTS lines via ioctl."""
    serial_port = auto_detect_serial_port()
    if not serial_port:
        log("Cannot perform ESP32 reset: serial port could not be determined", "WARN")
        return False
        
    log(f"Performing ESP32 hard reset via DTR/RTS on {serial_port}", "WARN")
    try:
        import struct
        import termios
        
        fd = os.open(serial_port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        
        TIOCM_DTR = 0x002
        TIOCM_RTS = 0x004
        TIOCMBIS = getattr(termios, 'TIOCMBIS', 0x5416)
        TIOCMBIC = getattr(termios, 'TIOCMBIC', 0x5417)
        
        # Reset sequence used by esptool
        # DTR=False (Clear), RTS=True (Set) -> EN=Low
        fcntl.ioctl(fd, TIOCMBIC, struct.pack('i', TIOCM_DTR))
        fcntl.ioctl(fd, TIOCMBIS, struct.pack('i', TIOCM_RTS))
        time.sleep(0.1)
        
        # DTR=False (Clear), RTS=False (Clear) -> EN=High
        fcntl.ioctl(fd, TIOCMBIC, struct.pack('i', TIOCM_DTR | TIOCM_RTS))
        time.sleep(0.05)
        
        os.close(fd)
        log("ESP32 DTR/RTS reset sent successfully", "INFO")
        return True
    except Exception as e:
        log(f"ESP32 DTR/RTS reset failed: {e}", "ERROR")
        return False

def reset_usb_device():
    """Perform a hardware USB bus reset on the LoRa device."""
    # First get the sysfs path if possible
    real_tty = auto_detect_serial_port()
    usb_sysfs_dir = None
    usb_device_id = None
    if real_tty:
        try:
            tty_name = os.path.basename(real_tty)
            sysfs_path = f"/sys/class/tty/{tty_name}/device"
            if os.path.exists(sysfs_path):
                usb_intf_dir = os.path.realpath(sysfs_path)
                usb_sysfs_dir = os.path.dirname(usb_intf_dir)
                usb_device_id = os.path.basename(usb_sysfs_dir)
        except Exception as e:
            log(f"Error finding sysfs path: {e}", "WARN")

    if usb_sysfs_dir:
        # 1. Try toggling authorized flag
        authorized_path = os.path.join(usb_sysfs_dir, "authorized")
        if os.path.exists(authorized_path):
            log(f"Toggling USB authorized flag on {usb_sysfs_dir}", "WARN")
            try:
                with open(authorized_path, 'w') as f:
                    f.write("0")
                time.sleep(2)
                with open(authorized_path, 'w') as f:
                    f.write("1")
                log("USB authorized toggle successful", "INFO")
                time.sleep(2)
            except Exception as e:
                log(f"USB authorized toggle failed: {e}", "ERROR")

        # 2. Try unbind/bind from usb driver
        unbind_path = "/sys/bus/usb/drivers/usb/unbind"
        bind_path = "/sys/bus/usb/drivers/usb/bind"
        if os.path.exists(unbind_path) and usb_device_id:
            log(f"Unbinding USB device {usb_device_id} from usb driver", "WARN")
            try:
                with open(unbind_path, 'w') as f:
                    f.write(usb_device_id)
                time.sleep(2)
                with open(bind_path, 'w') as f:
                    f.write(usb_device_id)
                log("USB unbind/bind successful", "INFO")
                time.sleep(2)
            except Exception as e:
                log(f"USB unbind/bind failed: {e}", "ERROR")

    # 3. Fallback to ioctl USBDEVFS_RESET
    device_path = os.environ.get('USB_DEVICE_PATH')
    if not device_path:
        device_path = auto_detect_usb_device()

    if not device_path:
        log("Cannot perform USB ioctl reset: device path could not be determined", "WARN")
        return False

    log(f"Performing hardware USB bus reset via ioctl on {device_path}", "WARN")
    try:
        with open(device_path, 'w') as fd:
            fcntl.ioctl(fd, USBDEVFS_RESET, 0)
        log("USB ioctl bus reset successful", "INFO")
        return True
    except Exception as e:
        log(f"USB ioctl reset failed: {e}", "ERROR")
        return False

def count_recent_restarts(container_name: str, minutes: int = 8) -> int:
    """Count how many times a container was restarted in the last N minutes due to unhealthiness."""
    cutoff_time = time.time() - (minutes * 60)
    count = 0
    for entry in restart_history:
        if entry.get('container') == container_name and 'restart_success' in entry:
            try:
                dt = datetime.fromisoformat(entry['timestamp'])
                if dt.timestamp() >= cutoff_time:
                    count += 1
            except ValueError:
                pass
    return count


def run_docker_command(args: list, timeout: int = 30) -> tuple:
    """Run docker command and return (success, stdout, stderr)."""
    try:
        result = subprocess.run(
            ['docker'] + args,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=MCWEBUI_DIR
        )
        return result.returncode == 0, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, '', 'Command timed out'
    except Exception as e:
        return False, '', str(e)


def run_compose_command(args: list, timeout: int = 60) -> tuple:
    """Run docker compose command and return (success, stdout, stderr)."""
    try:
        result = subprocess.run(
            ['docker', 'compose'] + args,
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=MCWEBUI_DIR
        )
        return result.returncode == 0, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return False, '', 'Command timed out'
    except Exception as e:
        return False, '', str(e)


def get_container_status(container_name: str) -> dict:
    """Get container status including health."""
    # Get container info
    success, stdout, stderr = run_docker_command([
        'inspect',
        '--format', '{{.State.Status}}|{{.State.Health.Status}}|{{.State.StartedAt}}',
        container_name
    ])

    if not success:
        return {
            'name': container_name,
            'exists': False,
            'status': 'not_found',
            'health': 'unknown',
            'error': stderr
        }

    parts = stdout.split('|')
    status = parts[0] if len(parts) > 0 else 'unknown'
    health = parts[1] if len(parts) > 1 else 'none'
    started_at = parts[2] if len(parts) > 2 else ''

    # Handle empty health (no healthcheck defined)
    if health == '' or health == '<no value>':
        health = 'none'

    return {
        'name': container_name,
        'exists': True,
        'status': status,
        'health': health,
        'started_at': started_at
    }


def get_container_logs(container_name: str, lines: int = 100) -> str:
    """Get recent container logs."""
    success, stdout, stderr = run_compose_command([
        'logs', '--tail', str(lines), container_name
    ])
    return stdout if success else f"Failed to get logs: {stderr}"


def restart_container(container_name: str) -> bool:
    """Restart a container using docker compose."""
    log(f"Restarting container: {container_name}", 'WARN')

    success, stdout, stderr = run_compose_command([
        'restart', container_name
    ], timeout=120)

    if success:
        log(f"Container {container_name} restarted successfully")
        return True
    else:
        log(f"Failed to restart {container_name}: {stderr}", 'ERROR')
        return False


def start_container(container_name: str) -> bool:
    """Start a stopped container using docker compose."""
    log(f"Starting container: {container_name}", 'WARN')

    success, stdout, stderr = run_compose_command([
        'start', container_name
    ], timeout=120)

    if success:
        log(f"Container {container_name} started successfully")
        return True
    else:
        log(f"Failed to start {container_name}: {stderr}", 'ERROR')
        return False


def handle_stopped_container(container_name: str, status: dict):
    """Handle a stopped container - log and start it."""
    global restart_history

    log(f"Container {container_name} is stopped! Status: {status['status']}", 'WARN')

    # Start the container
    start_success = start_container(container_name)

    # Record in history
    restart_history.append({
        'timestamp': datetime.now().isoformat(),
        'container': container_name,
        'action': 'start',
        'status_before': status,
        'success': start_success
    })

    # Keep only last 50 entries
    if len(restart_history) > 50:
        restart_history = restart_history[-50:]


def handle_unhealthy_container(container_name: str, status: dict):
    """Handle an unhealthy container - log details and restart."""
    global restart_history

    log(f"Container {container_name} is unhealthy! Status: {status}", 'WARN')

    # Capture logs before restart
    log(f"Capturing logs from {container_name} before restart...")
    logs = get_container_logs(container_name, lines=200)

    # Save detailed diagnostic info
    diag_file = f"/tmp/mc-webui-watchdog-{container_name}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
    try:
        with open(diag_file, 'w') as f:
            f.write(f"=== Container Diagnostic Report ===\n")
            f.write(f"Timestamp: {datetime.now().isoformat()}\n")
            f.write(f"Container: {container_name}\n")
            f.write(f"Status: {json.dumps(status, indent=2)}\n")
            f.write(f"\n=== Recent Logs ===\n")
            f.write(logs)
        log(f"Diagnostic info saved to: {diag_file}")
    except Exception as e:
        log(f"Failed to save diagnostic info: {e}", 'ERROR')

    # v2: mc-webui owns the device connection directly — USB reset if repeated failures
    restart_success = False
    if container_name == 'mc-webui':
        recent_restarts = count_recent_restarts(container_name, minutes=8)
        uses_serial = not is_tcp_connection() and not is_ble_connection()
        if recent_restarts >= 3 and uses_serial:
            log(f"{container_name} has been restarted {recent_restarts} times in the last 8 minutes. Attempting hardware USB reset.", "WARN")
            # Stop the container first so it releases the serial port
            run_compose_command(['stop', container_name])
            reset_esp32_device()
            if reset_usb_device():
                time.sleep(5)  # Give OS time to re-enumerate the device
            restart_success = start_container(container_name)
        else:
            if recent_restarts >= 3 and not uses_serial:
                log(f"{container_name} has been restarted {recent_restarts} times in the last 8 minutes. Non-serial connection, skipping hardware USB reset.", "WARN")
            restart_success = restart_container(container_name)
    else:
        # Restart the container
        restart_success = restart_container(container_name)

    # Record in history
    restart_history.append({
        'timestamp': datetime.now().isoformat(),
        'container': container_name,
        'status_before': status,
        'restart_success': restart_success,
        'diagnostic_file': diag_file
    })

    # Keep only last 50 entries
    if len(restart_history) > 50:
        restart_history = restart_history[-50:]


HARD_PATTERNS = [
    "No response from meshcore node, disconnecting",
    "Device connected but self_info is empty",
    "Failed to connect after 10 attempts",
]

SOFT_PATTERNS = [
    "get_stats_core failed:",
    "get_stats_radio failed:",
    "get_stats_packets failed:",
    "Failed to get battery:",
    "Failed to get channel",
]
SOFT_THRESHOLD = 5

# Logged by the app once the radio answered and the connection is up
CONNECTED_PATTERN = "Connected to device:"


def logs_show_unresponsive(logs: str) -> bool:
    """Decide from a slice of container logs whether the device is unresponsive.

    Two classes of patterns:
      - HARD: any single occurrence triggers a restart. These are the
        long-standing "device clearly dead" messages.
      - SOFT: any of these failing >=5 times in the window triggers
        a restart. Catches the "sluggish but not dead" mode (firmware
        stalls on get_stats / get_bat commands while still answering
        passive RX events).
    """
    for pattern in HARD_PATTERNS:
        if pattern in logs:
            return True

    for pattern in SOFT_PATTERNS:
        if logs.count(pattern) >= SOFT_THRESHOLD:
            log(f"Soft-failure threshold tripped: '{pattern}' x{logs.count(pattern)} in the log window", "WARN")
            return True

    return False


def logs_show_connected(logs: str) -> bool:
    """True when the app logged a successful connection to the device."""
    return CONNECTED_PATTERN in logs


def get_recent_logs(container_name: str, since: str = '2m'):
    """Container logs since `since` (docker duration), or None when unreadable."""
    success, stdout, stderr = run_compose_command([
        'logs', '--since', since, container_name
    ])
    return stdout if success else None


def check_device_unresponsive(container_name: str) -> bool:
    """Check if the last 2 minutes of container logs show an unresponsive device."""
    logs = get_recent_logs(container_name)
    if logs is None:
        return False
    return logs_show_unresponsive(logs)


class RestartBackoff:
    """Spaces out restarts for an unresponsive device that restarts do not fix.

    Over TCP or BLE the radio sits on the far side of a network link. When it
    stops answering, restarting the container cannot bring it back, and every
    restart throws away in-memory state (repeater logins, DMs being retried).
    So the first `free_restarts` restarts happen as before, and each later one
    waits twice as long as the previous wait, from `base` up to `maximum`.

    The streak ends only on positive evidence: the app logged a connection to
    the device and then ran `recovery` seconds without a failure. A clean log
    window alone is not enough, because the app goes quiet once it gives up
    on its connection attempts while the radio is still gone. For the same
    reason, `quiet_down` seconds after a restart without any connection count
    as "still down" even when the window shows no failure.

    Every method takes `now`, so the policy is testable without a clock.
    """

    def __init__(self, free_restarts: int = 3, base: float = 120, maximum: float = 900,
                 recovery: float = 300, quiet_down: float = 300):
        self.free_restarts = free_restarts
        self.base = base
        self.maximum = maximum
        self.recovery = recovery
        self.quiet_down = quiet_down
        self.reset()

    def reset(self):
        self.streak = 0              # restarts since the device was last seen healthy
        self.last_restart_at = None  # unix time of the latest restart
        self.next_allowed_at = None  # unix time before which no restart happens
        self.connected_at = None     # first connection seen after the latest failure

    def delay_after(self, streak: int) -> float:
        """Wait before the restart that follows restart number `streak`."""
        if streak < self.free_restarts:
            return 0
        return min(self.base * (2 ** (streak - self.free_restarts)), self.maximum)

    def log_window(self, now: float, window: int = 120) -> str:
        """Docker `--since` value: the last `window` seconds, but never from
        before the latest restart (`compose restart` keeps the old logs, and
        their errors would count against the new process)."""
        if self.last_restart_at is None:
            return f"{window}s"
        seconds = int(now - self.last_restart_at) + 1
        return f"{max(1, min(window, seconds))}s"

    def observe(self, now: float, unresponsive: bool, connected: bool) -> str:
        """Feed one check. Returns 'restart', 'skip', 'recovered' or 'ok'."""
        if unresponsive:
            self.connected_at = None
        elif connected and self.streak and self.connected_at is None:
            self.connected_at = now

        if self.streak == 0:
            return 'restart' if unresponsive else 'ok'

        if self.connected_at is not None:
            if now - self.connected_at >= self.recovery:
                self.reset()
                return 'recovered'
            return 'ok'

        still_down = unresponsive or now - self.last_restart_at >= self.quiet_down
        if not still_down:
            return 'ok'
        if now >= self.next_allowed_at:
            return 'restart'
        return 'skip'

    def record_restart(self, now: float):
        self.streak += 1
        self.last_restart_at = now
        self.next_allowed_at = now + self.delay_after(self.streak)
        self.connected_at = None

    def snapshot(self) -> dict:
        def iso(ts):
            return datetime.fromtimestamp(ts).isoformat() if ts else None
        return {
            'streak': self.streak,
            'last_restart_at': iso(self.last_restart_at),
            'next_allowed_at': iso(self.next_allowed_at),
            'connected_at': iso(self.connected_at),
        }


device_backoff = RestartBackoff(BACKOFF_FREE_RESTARTS, BACKOFF_BASE, BACKOFF_MAX)


def uses_serial_connection() -> bool:
    return not is_tcp_connection() and not is_ble_connection()


def check_network_device(container_name: str, status: dict, backoff: RestartBackoff = None,
                         now: float = None):
    """Unresponsive-device check for TCP/BLE radios, with restart backoff."""
    backoff = backoff or device_backoff
    now = time.time() if now is None else now

    logs = get_recent_logs(container_name, backoff.log_window(now))
    if logs is None:
        return
    connected = logs_show_connected(logs)
    if connected and backoff.streak:
        # Failed attempts before the connection are history; only what came
        # after it says whether the device is down again.
        logs = logs[logs.rindex(CONNECTED_PATTERN):]
    unresponsive = logs_show_unresponsive(logs)
    action = backoff.observe(now, unresponsive, connected)

    if action == 'recovered':
        log(f"{container_name} device has been healthy for {int(backoff.recovery)}s; restart backoff reset")
    elif action == 'skip':
        what = "is unresponsive" if unresponsive else "has not connected since the last restart"
        next_at = datetime.fromtimestamp(backoff.next_allowed_at).strftime('%Y-%m-%d %H:%M:%S')
        log(f"{container_name} device {what}; {backoff.streak} restart(s) have not helped, "
            f"skipping restart (backoff), next attempt at {next_at}", 'WARN')
    elif action == 'restart':
        if not unresponsive:
            log(f"{container_name} device has not connected in the "
                f"{int(now - backoff.last_restart_at)}s since the last restart", 'WARN')
        handle_unresponsive_device(container_name, status, backoff=backoff)


def handle_unresponsive_device(container_name: str, status: dict, backoff: RestartBackoff = None):
    """Handle an unresponsive device - log details, possibly reset USB, and restart container.

    `backoff` is given for TCP/BLE radios: the restart is recorded there and
    the time of the earliest next one is logged.
    """
    global restart_history

    log(f"Container {container_name} device is unresponsive! Status: {status}", 'WARN')

    # Capture logs before restart
    log(f"Capturing logs from {container_name} before restart...")
    logs = get_container_logs(container_name, lines=200)

    # Save detailed diagnostic info
    diag_file = f"/tmp/mc-webui-watchdog-{container_name}-unresponsive-{datetime.now().strftime('%Y%m%d-%H%M%S')}.log"
    try:
        with open(diag_file, 'w') as f:
            f.write(f"=== Container Diagnostic Report (Unresponsive Device) ===\n")
            f.write(f"Timestamp: {datetime.now().isoformat()}\n")
            f.write(f"Container: {container_name}\n")
            f.write(f"Status: {json.dumps(status, indent=2)}\n")
            f.write(f"\n=== Recent Logs ===\n")
            f.write(logs)
        log(f"Diagnostic info saved to: {diag_file}")
    except Exception as e:
        log(f"Failed to save diagnostic info: {e}", 'ERROR')

    # v2: mc-webui owns the device connection directly — USB reset if repeated failures
    restart_success = False
    if container_name == 'mc-webui':
        recent_restarts = count_recent_restarts(container_name, minutes=8)
        uses_serial = not is_tcp_connection() and not is_ble_connection()
        if recent_restarts >= 3 and uses_serial:
            log(f"{container_name} has been restarted {recent_restarts} times in the last 8 minutes. Attempting hardware USB reset.", "WARN")
            # Stop the container first so it releases the serial port
            run_compose_command(['stop', container_name])
            reset_esp32_device()
            if reset_usb_device():
                time.sleep(5)  # Give OS time to re-enumerate the device
            restart_success = start_container(container_name)
        else:
            if recent_restarts >= 3 and not uses_serial:
                log(f"{container_name} has been restarted {recent_restarts} times in the last 8 minutes. Non-serial connection, skipping hardware USB reset.", "WARN")
            restart_success = restart_container(container_name)
    else:
        # Restart the container
        restart_success = restart_container(container_name)

    if backoff is not None:
        backoff.record_restart(time.time())
        delay = backoff.next_allowed_at - backoff.last_restart_at
        if delay > 0:
            next_at = datetime.fromtimestamp(backoff.next_allowed_at).strftime('%Y-%m-%d %H:%M:%S')
            log(f"{container_name}: {backoff.streak} restarts in a row without recovery; "
                f"the next one no sooner than {next_at} ({int(delay)}s)", 'WARN')

    # Record in history
    restart_history.append({
        'timestamp': datetime.now().isoformat(),
        'container': container_name,
        'reason': 'unresponsive_device',
        'status_before': status,
        'restart_success': restart_success,
        'diagnostic_file': diag_file
    })

    # Keep only last 50 entries
    if len(restart_history) > 50:
        restart_history = restart_history[-50:]

def check_containers():
    """Check all monitored containers."""
    global last_check_time, last_check_results

    last_check_time = datetime.now().isoformat()
    results = {}

    for container_name in CONTAINERS:
        status = get_container_status(container_name)
        results[container_name] = status

        # Check if container needs attention
        if not status['exists']:
            log(f"Container {container_name} not found", 'WARN')
        elif status['status'] != 'running':
            if AUTO_START:
                handle_stopped_container(container_name, status)
            else:
                log(f"Container {container_name} is not running (status: {status['status']}), AUTO_START disabled", 'WARN')
        elif status['health'] == 'unhealthy':
            handle_unhealthy_container(container_name, status)
        elif container_name == 'mc-webui':
            if not uses_serial_connection():
                # TCP/BLE: restarts that do not bring the radio back are backed off
                check_network_device(container_name, status)
            elif check_device_unresponsive(container_name):
                # Serial: unchanged, the USB reset relies on quick successive restarts
                handle_unresponsive_device(container_name, status)

    last_check_results = results
    return results


class WatchdogHandler(BaseHTTPRequestHandler):
    """HTTP request handler for watchdog status."""

    def log_message(self, format, *args):
        """Suppress default logging."""
        pass

    def send_json(self, data, status=200):
        """Send JSON response."""
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(json.dumps(data, indent=2).encode())

    def do_GET(self):
        """Handle GET requests."""
        if self.path == '/health':
            self.send_json({
                'status': 'ok',
                'service': 'mc-webui-watchdog',
                'check_interval': CHECK_INTERVAL,
                'last_check': last_check_time
            })
        elif self.path == '/status':
            self.send_json({
                'last_check_time': last_check_time,
                'containers': last_check_results,
                'restart_history_count': len(restart_history),
                'restart_backoff': device_backoff.snapshot(),
                'recent_restarts': restart_history[-10:] if restart_history else []
            })
        elif self.path == '/history':
            self.send_json({
                'restart_history': restart_history
            })
        else:
            self.send_json({'error': 'Not found'}, 404)


def run_http_server():
    """Run HTTP status server."""
    if HTTP_PORT <= 0:
        return

    try:
        server = HTTPServer(('0.0.0.0', HTTP_PORT), WatchdogHandler)
        log(f"HTTP status server started on port {HTTP_PORT}")
        server.serve_forever()
    except Exception as e:
        log(f"HTTP server error: {e}", 'ERROR')


def main():
    """Main entry point."""
    log("=" * 60)
    log("mc-webui Container Watchdog starting")
    log(f"  mc-webui directory: {MCWEBUI_DIR}")
    log(f"  Check interval: {CHECK_INTERVAL}s")
    log(f"  Log file: {LOG_FILE}")
    log(f"  HTTP port: {HTTP_PORT if HTTP_PORT > 0 else 'disabled'}")
    log(f"  Auto-start stopped containers: {AUTO_START}")
    log(f"  Restart backoff (TCP/BLE): {BACKOFF_FREE_RESTARTS} free, then {BACKOFF_BASE}s doubling up to {BACKOFF_MAX}s")
    log(f"  Monitoring containers: {', '.join(CONTAINERS)}")
    log("=" * 60)

    # Verify mc-webui directory exists
    if not os.path.exists(MCWEBUI_DIR):
        log(f"WARNING: mc-webui directory not found: {MCWEBUI_DIR}", 'WARN')

    # Verify docker is available
    success, stdout, stderr = run_docker_command(['--version'])
    if not success:
        log(f"ERROR: Docker not available: {stderr}", 'ERROR')
        sys.exit(1)
    log(f"Docker version: {stdout}")

    # Start HTTP server in background thread
    if HTTP_PORT > 0:
        http_thread = threading.Thread(target=run_http_server, daemon=True)
        http_thread.start()

    # Main monitoring loop
    log("Starting monitoring loop...")
    try:
        while True:
            try:
                check_containers()
            except Exception as e:
                log(f"Error during container check: {e}", 'ERROR')

            time.sleep(CHECK_INTERVAL)
    except KeyboardInterrupt:
        log("Shutting down...")


if __name__ == '__main__':
    main()
