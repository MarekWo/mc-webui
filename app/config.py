"""
Configuration module - loads settings from environment variables
"""

import os
import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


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

        # Archive configuration (v1 — archives move to SQLite in v2)
        self.MC_ARCHIVE_DIR = env.get('MC_ARCHIVE_DIR', '/root/.archive/meshcore')
        self.MC_ARCHIVE_ENABLED = env.get('MC_ARCHIVE_ENABLED', 'true').lower() == 'true'
        self.MC_ARCHIVE_RETENTION_DAYS = int(env.get('MC_ARCHIVE_RETENTION_DAYS', '7'))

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
        # console. Everything that writes is refused unless the caller is unlocked
        # (see app/demo_guard.py). Off by default — a private install is unaffected.
        self.MC_DEMO = env.get('MC_DEMO', 'false').lower() == 'true'

        # Networks that get full access without typing anything, as comma-separated
        # CIDRs (e.g. "192.168.0.0/16,10.0.0.0/8"). Empty by default, and DELIBERATELY
        # so: when the app is published through a tunnel or a proxy, every visitor
        # arrives from that one address, and a network listed here would unlock the
        # instance for all of them. demo_guard refuses to match on address alone when
        # a forwarded header is present and MC_TRUST_PROXY is off, but the safe setup
        # is still to leave this empty unless the port is reached directly.
        self.MC_DEMO_TRUSTED_NETS = env.get('MC_DEMO_TRUSTED_NETS', '')

        # Shared secret that unlocks the UI from anywhere — typed once in Settings,
        # remembered in a signed cookie. Empty = no unlock code, only the networks
        # above (or nothing at all) can write.
        self.MC_DEMO_UNLOCK_CODE = env.get('MC_DEMO_UNLOCK_CODE', '')

        # Flask server configuration
        self.FLASK_HOST = env.get('FLASK_HOST', '0.0.0.0')
        self.FLASK_PORT = int(env.get('FLASK_PORT', '5000'))
        self.FLASK_DEBUG = env.get('FLASK_DEBUG', 'false').lower() == 'true'

    # Derived paths
    @property
    def msgs_file_path(self) -> Path:
        """Get the full path to the .msgs file"""
        return Path(self.MC_CONFIG_DIR) / f"{self.MC_DEVICE_NAME}.msgs"

    @property
    def archive_dir_path(self) -> Path:
        """Get the full path to archive directory"""
        return Path(self.MC_ARCHIVE_DIR)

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

    @classmethod
    def get_msgs_file_path(cls) -> Path:
        """Get the full path to the .msgs file using runtime device name"""
        return Path(config.MC_CONFIG_DIR) / f"{cls.get_device_name()}.msgs"


# Global runtime config instance
runtime_config = RuntimeConfig()
