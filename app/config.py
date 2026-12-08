"""
Configuration module - loads settings from environment variables
"""

import os
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


def _float(value, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 0 else default


class Config:
    """Application configuration from environment variables.

    The environment is read when the object is built, not when the module is
    imported, so a test can build its own Config from a dict. The app still
    builds exactly one, `config` below, at import.
    """

    def __init__(self, environ=None):
        env = os.environ if environ is None else environ

        # MeshCore device configuration
        self.MC_SERIAL_PORT = env.get('MC_SERIAL_PORT', '/dev/ttyUSB0')
        self.MC_DEVICE_NAME = env.get('MC_DEVICE_NAME', 'MeshCore')
        self.MC_CONFIG_DIR = env.get('MC_CONFIG_DIR', '/root/.config/meshcore')

        # MC_BRIDGE_URL removed in v2 (direct device communication)

        # v2: Database
        self.MC_DB_PATH = env.get('MC_DB_PATH', '')  # empty = auto: {MC_CONFIG_DIR}/mc_{pubkey_prefix}.db
        # Server-level database (R5): empty = {MC_CONFIG_DIR}/server/mc-server.db
        self.MC_SERVER_DB_PATH = env.get('MC_SERVER_DB_PATH', '')

        # v2: TCP connection (alternative to serial, e.g. meshcore-proxy)
        self.MC_TCP_HOST = env.get('MC_TCP_HOST', '')  # empty = use serial
        self.MC_TCP_PORT = int(env.get('MC_TCP_PORT', '5555'))

        # v2: BLE connection (alternative to serial/TCP, for BLE companion devices)
        # Device must be paired and trusted on host before starting (see docs/meshcore_bluetooth_pairing.md)
        self.MC_BLE_ADDRESS = env.get('MC_BLE_ADDRESS', '')  # BLE MAC address or device name filter

        # Off = no cleanup, retention or backup schedules (the archive job it
        # was named after is gone; see archiver.manager.start_scheduler)
        self.MC_ARCHIVE_ENABLED = env.get('MC_ARCHIVE_ENABLED', 'true').lower() == 'true'

        # v2: Backup
        self.MC_BACKUP_ENABLED = env.get('MC_BACKUP_ENABLED', 'true').lower() == 'true'
        self.MC_BACKUP_HOUR = int(env.get('MC_BACKUP_HOUR', '2'))
        self.MC_BACKUP_RETENTION_DAYS = int(env.get('MC_BACKUP_RETENTION_DAYS', '7'))

        # v2: Connection
        self.MC_AUTO_RECONNECT = env.get('MC_AUTO_RECONNECT', 'true').lower() == 'true'
        self.MC_LOG_LEVEL = env.get('MC_LOG_LEVEL', 'INFO')

        # Reverse proxy: trust X-Forwarded-* headers (see docs/https-setup.md).
        # Only enable when mc-webui is reachable exclusively through a proxy — a client
        # talking to the port directly can forge those headers.
        self.MC_TRUST_PROXY = env.get('MC_TRUST_PROXY', 'false').lower() == 'true'

        # Demo mode: the instance is shared with people who should be able to look
        # around and chat, but not reconfigure the radio, wipe data or reach the
        # console. Since 3.0 (R13) anonymous visitors get the viewer role (and may
        # send messages); the owner signs in with the password. Off by default.
        # Any truthy spelling: MC_DEMO=1 on a public box must not mean "off".
        self.MC_DEMO = env.get('MC_DEMO', 'false').strip().lower() in ('true', '1', 'yes', 'on')

        # Demo joins (POST /api/v1/auth/demo-device) are limited per client address.
        # Behind a proxy every visitor has the proxy's address. When the request
        # comes from one of MC_DEMO_PROXIES (addresses or networks, comma separated),
        # the address in header MC_DEMO_CLIENT_IP_HEADER (e.g. CF-Connecting-IP, or
        # X-Forwarded-For: its last entry) counts instead. Used for that limit only:
        # never for logins or any trust decision, since whoever reaches the proxy by
        # another way may set the header (the global join limit still holds).
        self.MC_DEMO_PROXIES = env.get('MC_DEMO_PROXIES', '')
        self.MC_DEMO_CLIENT_IP_HEADER = env.get('MC_DEMO_CLIENT_IP_HEADER', '').strip()

        # Retired in 3.0 (R13): read only to warn that they are ignored.
        self.MC_DEMO_TRUSTED_NETS = env.get('MC_DEMO_TRUSTED_NETS', '')
        self.MC_DEMO_UNLOCK_CODE = env.get('MC_DEMO_UNLOCK_CODE', '')

        # Built-in authentication (v3, ADR-003): owner password, device tokens,
        # owner/viewer roles. 'off' keeps the 2.x behaviour (everyone is owner)
        # for installs protected by their own proxy, with a warning. Any value
        # other than 'off' means on.
        raw_auth = env.get('MC_AUTH', 'on').strip().lower()
        self.MC_AUTH = 'off' if raw_auth in ('off', 'false', '0', 'no') else 'on'
        self.MC_AUTH_RAW = raw_auth
        # Headless installs: sets (and at every start re-applies) the owner
        # password. Never printed by __repr__ or the logs.
        self.MC_OWNER_PASSWORD = env.get('MC_OWNER_PASSWORD', '')
        # Public base URL put in the pairing QR (e.g. https://mc.example.org).
        # Empty = the scheme and host the owner's browser used.
        self.MC_PUBLIC_URL = env.get('MC_PUBLIC_URL', '').rstrip('/')
        # SHA-256 fingerprint of a self-signed TLS certificate in front of the
        # server, put in the pairing QR so the app can pin it. Optional.
        self.MC_TLS_FINGERPRINT = env.get('MC_TLS_FINGERPRINT', '')
        # Extra hosts a diagnostics capture may be uploaded to, as exact
        # "host" or "host:port" entries, comma-separated (R14). The built-in
        # share.marwoj.net is always allowed.
        self.MC_DIAG_UPLOAD_HOSTS = env.get('MC_DIAG_UPLOAD_HOSTS', '')

        # Room servers (R18): log in again to rooms with auto-login on and a
        # saved password every this many hours (they also are after every
        # radio connect). 0 = only after a connect. A bad value = the default.
        self.MC_ROOM_RELOGIN_HOURS = _float(env.get('MC_ROOM_RELOGIN_HOURS', '3'), 3.0)

        # Flask server configuration
        self.FLASK_HOST = env.get('FLASK_HOST', '0.0.0.0')
        self.FLASK_PORT = int(env.get('FLASK_PORT', '5000'))
        self.FLASK_DEBUG = env.get('FLASK_DEBUG', 'false').lower() == 'true'

    # Derived paths
    @property
    def db_path(self) -> Path:
        """Get SQLite database path"""
        if self.MC_DB_PATH:
            return Path(self.MC_DB_PATH)
        return Path(self.MC_CONFIG_DIR) / 'mc-webui.db'

    @property
    def server_db_path(self) -> Path:
        """The server-level database; never in the radio database directory."""
        if self.MC_SERVER_DB_PATH:
            return Path(self.MC_SERVER_DB_PATH)
        return Path(self.MC_CONFIG_DIR) / 'server' / 'mc-server.db'

    @property
    def use_ble(self) -> bool:
        """True if BLE transport should be used (highest priority)"""
        return bool(self.MC_BLE_ADDRESS)

    @property
    def use_tcp(self) -> bool:
        """True if TCP transport should be used instead of serial"""
        return bool(self.MC_TCP_HOST)

    @property
    def transport_type(self) -> str:
        """Return active transport type: 'ble', 'tcp', or 'serial'"""
        if self.use_ble:
            return 'ble'
        if self.use_tcp:
            return 'tcp'
        return 'serial'

    def __repr__(self):
        if self.use_ble:
            transport = f"ble={self.MC_BLE_ADDRESS}"
        elif self.use_tcp:
            transport = f"tcp={self.MC_TCP_HOST}:{self.MC_TCP_PORT}"
        else:
            transport = f"serial={self.MC_SERIAL_PORT}"
        return (
            f"Config(device={self.MC_DEVICE_NAME}, "
            f"{transport}, "
            f"config_dir={self.MC_CONFIG_DIR})"
        )


# Global config instance
config = Config()


class RuntimeConfig:
    """
    Runtime configuration that can be updated after startup.

    Used for values that are detected/fetched at runtime, like
    device name from bridge auto-detection.
    """
    _device_name: Optional[str] = None
    _device_name_source: str = "config"

    @classmethod
    def set_device_name(cls, name: str, source: str = "detected"):
        """Set the runtime device name"""
        cls._device_name = name
        cls._device_name_source = source
        logger.info(f"Runtime device name set: {name} (source: {source})")

    @classmethod
    def get_device_name(cls) -> str:
        """Get device name - prefers runtime value, falls back to config"""
        return cls._device_name or config.MC_DEVICE_NAME

    @classmethod
    def get_device_name_source(cls) -> str:
        """Get the source of the device name (detected/config/fallback)"""
        return cls._device_name_source


# Global runtime config instance
runtime_config = RuntimeConfig()
