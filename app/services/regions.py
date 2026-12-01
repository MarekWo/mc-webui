"""Regions (MeshCore flood scopes): the local registry and the firmware scope (stage 3, R7).

Moved from app/device_manager.py (the scope commands) and app/routes/api.py
(registry changes that also push to the firmware, and their warnings). The
per-channel send scope is applied by the channel send path, which holds the
send lock around scope + send.
"""
import logging
import sqlite3
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Dict, Optional

from app.domain.regions import derive_scope_key_hex, is_valid_region_name
from app.radio.commands import NotConnected, RadioRejected, RadioTimeout, check
from app.radio.raw import send_expect_ok
from app.services.base import RadioService
from app.services.sends import Expected, RadioChanged, db_path, live_radio

logger = logging.getLogger(__name__)

CMD_SET_DEFAULT_FLOOD_SCOPE = 63
DISCONNECTED_WARNING = 'Device disconnected — choice saved locally; firmware default not updated.'


class RegionNotFound(LookupError):
    pass


class RegionExists(ValueError):
    pass


class RegionsService(RadioService):

    def __init__(self, radio, db):
        super().__init__(radio, logger)
        self._db = db   # callable -> Database

    def _connected(self) -> bool:
        return self._radio is not None and self._radio.is_connected

    # -- firmware scope --------------------------------------------------

    def set_flood_scope(self, scope: str) -> None:
        """Console `scope <name>`: the library's name-based scope command."""
        self._require_connected()
        check(self._run('set_flood_scope', lambda: self.mc.commands.set_flood_scope(scope), 5))

    def set_flood_scope_key(self, key_hex: Optional[str]) -> None:
        """Set the volatile per-send flood scope by raw 16-byte key (CMD 54).

        None or empty hex clears it (the firmware falls back to its default).
        Raises RadioTimeout when the reply was lost (the caller may reconnect
        and retry), RadioRejected when the device refused a scope.
        """
        self._require_connected()
        if not key_hex:
            key_bytes = b'\x00' * 16
        else:
            key_bytes = bytes.fromhex(key_hex)
            if len(key_bytes) != 16:
                raise ValueError('Scope key must be 16 bytes (32 hex chars)')
        try:
            event = self._radio.execute(self.mc.commands.set_flood_scope(key_bytes), timeout=5)
        except FuturesTimeoutError:
            logger.error("set_flood_scope_key timed out — device connection likely degraded")
            raise RadioTimeout('Device not responding (timeout)')
        except Exception as e:
            logger.error(f"set_flood_scope_key failed: {e}")
            raise
        try:
            check(event)
        except RadioTimeout:
            # Same condition as the bridge timeout above, reported by
            # meshcore as an event instead of an exception.
            logger.error("set_flood_scope_key got no reply — device connection likely degraded")
            raise RadioTimeout('Device not responding (timeout)')
        except RadioRejected as e:
            if not key_hex:
                # Firmware without scope support refuses the command. There
                # is then no scope to clear, which is all that was asked.
                logger.debug(f"set_flood_scope_key: clear refused ({e.reason}), "
                             "treating as no scope set")
                return
            logger.error(f"set_flood_scope_key refused: {e.reason}")
            raise RadioRejected(f'Device refused the region scope: {e.reason}', e.code)

    def set_default_flood_scope(self, name: str, key_hex: str,
                                expect: Optional[Expected] = None) -> None:
        """Set the firmware's persistent default flood scope (CMD 63).

        Empty name or key clears the firmware default.
        Frame: [0x3F][name: 31 bytes NUL-padded][key: 16 bytes] = 48 bytes,
        hand-rolled because meshcore-py has no wrapper.
        """
        self._require_connected()
        if not name or not key_hex:
            # Send just the opcode — firmware clears both name and key.
            payload = bytes([CMD_SET_DEFAULT_FLOOD_SCOPE])
        else:
            name_bytes = name.encode('utf-8')
            if len(name_bytes) >= 31:
                raise ValueError('Name too long (max 30 bytes)')
            key_bytes = bytes.fromhex(key_hex)
            if len(key_bytes) != 16:
                raise ValueError('Scope key must be 16 bytes (32 hex chars)')
            payload = bytes([CMD_SET_DEFAULT_FLOOD_SCOPE]) + name_bytes.ljust(31, b'\x00') + key_bytes

        mc = self.mc
        refused = expect.refusal(self._radio, mc, self._db()) if expect is not None else None
        if refused is not None:
            if refused['error_kind'] == 'not_connected':
                raise NotConnected('Device not connected.')
            raise RadioChanged('The radio changed meanwhile; its default was not updated.')
        event = self._run('set_default_flood_scope', lambda: send_expect_ok(mc, payload), 5)
        if event is not None and getattr(getattr(event, 'type', None), 'name', None) == 'ERROR':
            reason = (getattr(event, 'payload', {}) or {}).get('reason', '')
            # CMD 63 arrived in firmware v1.15.0. Older firmware replies with a
            # generic ERR frame (no specific reason) or times out.
            if not reason or reason in ('timeout', 'no_event_received'):
                raise RadioRejected("Device did not accept the default scope — "
                                    "this requires firmware v1.15 or newer.")
            raise RadioRejected(f"Device rejected the default scope (reason: {reason}).")

    # NOTE: CMD_GET_DEFAULT_FLOOD_SCOPE (64) / RESP_CODE_DEFAULT_FLOOD_SCOPE (28)
    # is intentionally NOT implemented. meshcore-py's reader has no handler
    # for opcode 28 (it drops unknown opcodes with a debug log), so its reply
    # cannot be awaited. mc-webui treats its own `regions.is_default` row as
    # the source of truth and pushes it one-way to the firmware via CMD 63.

    # -- registry --------------------------------------------------------

    def list(self):
        return self._db().list_regions()

    def _same(self, expect: Optional[Expected]) -> None:
        """RadioChanged when the database (region ids are its own) or the radio
        is another one than the request saw (/api/v1). A missing radio is no
        obstacle: the registry is local."""
        if expect is None:
            return
        live = live_radio(self._radio) if self._connected() else ''
        if db_path(self._db()) != expect.db_path or live and live != expect.radio:
            raise RadioChanged('the radio changed meanwhile: nothing was changed')

    def create(self, name: str, expect: Optional[Expected] = None) -> Dict:
        """Create a region; the key is derived from the name."""
        name = (name or '').strip()
        ok, err = is_valid_region_name(name)
        if not ok:
            raise ValueError(err)
        db = self._db()
        if db.get_region_by_name(name) is not None:
            raise RegionExists(f'Region "{name}" already exists')
        self._same(expect)
        try:
            rid = db.create_region(name, derive_scope_key_hex(name))
        except sqlite3.IntegrityError:
            raise RegionExists(f'Region "{name}" already exists')
        return db.get_region(rid)

    def delete(self, region_id: int, expect: Optional[Expected] = None) -> Optional[str]:
        """Delete a region (channel mappings cascade). Returns a warning or None.

        Deleting the firmware default also clears it on the device, best effort.
        """
        db = self._db()
        region = db.get_region(region_id)
        if region is None:
            raise RegionNotFound('Region not found')
        was_default = bool(region.get('is_default'))
        self._same(expect)
        db.delete_region(region_id)

        if not was_default:
            return None
        if not self._connected():
            return None if expect is None else DISCONNECTED_WARNING
        try:
            self.set_default_flood_scope('', '', expect)
        except Exception as e:
            return f"{e} Firmware default left as-is."
        return None

    def set_default(self, region_id: int, expect: Optional[Expected] = None):
        """Mark a region as default locally and push it to the firmware.

        Returns (region, warning). The local flag is set even when the push
        fails; the warning says so.
        """
        db = self._db()
        region = db.get_region(region_id)
        if region is None:
            raise RegionNotFound('Region not found')
        self._same(expect)
        db.set_default_region(region_id)

        warning = None
        if self._connected():
            try:
                self.set_default_flood_scope(region['name'], region['key_hex'], expect)
            except Exception as e:
                warning = f"{e} Your choice is saved locally."
        else:
            warning = DISCONNECTED_WARNING
        return db.get_region(region_id), warning

    def clear_default(self, expect: Optional[Expected] = None) -> Optional[str]:
        """Clear the default flag locally and on the firmware. Returns a warning or None.

        /api/v1 (``expect``) always tells the radio, also when nothing is the
        default here: it may have kept one after a clear that failed, or after
        its region was deleted. 2.x sends nothing then, as before.
        """
        db = self._db()
        had_default = db.get_default_region() is not None
        self._same(expect)
        db.set_default_region(None)
        if not had_default and expect is None:
            return None
        if not self._connected():
            return DISCONNECTED_WARNING
        try:
            self.set_default_flood_scope('', '', expect)
        except Exception as e:
            return f"{e} Your choice is saved locally."
        return None

    def set_channel_scope(self, index: int, region_id: Optional[int]):
        """Map a channel slot to a region (None removes the mapping)."""
        db = self._db()
        if region_id is not None and db.get_region(region_id) is None:
            raise RegionNotFound('Region not found')
        db.set_channel_scope(index, region_id)
        return db.get_channel_scope(index)
