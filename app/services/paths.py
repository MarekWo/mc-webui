"""Per-contact routing paths and contact lookups/sharing over the mesh (stage 3, R9).

Moved verbatim from app/device_manager.py; 2.x result dicts. Path rotation
during DM retries stays with the DM retry engine (R11)."""
import logging
import time
from typing import Dict, List, Optional

from app.domain.contacts import (
    CONTACT_FLAG_REMOTE_CLI, _device_contact_record, fields_to_flags, flags_to_fields,
    parse_meshcore_uri,
)
from app.radio import mesh
from app.radio.commands import RadioRejected, _event_error_text, _event_failed, check
from app.services.base import RadioService

logger = logging.getLogger(__name__)

ERR_CODE_NOT_FOUND = 2


class NoAdvertPath(LookupError):
    """The companion heard no advert from that node since it started (R15)."""


class PathsService(RadioService):
    """Paths, contact info, share/export/import. ``radio`` is the facade."""

    def __init__(self, radio, db, slot=None):
        super().__init__(radio, logger)
        self._db = db   # callable -> Database
        # The companion's single pending-request slot (shared with repeater
        # requests and telemetry): path discovery holds it while it waits.
        self._slot = slot

    def _contact(self, name_or_key: str):
        self._require_connected()
        contact, error = self._radio.find_contact(name_or_key)
        if error:
            raise LookupError(error)
        return contact

    def discover(self, name_or_key: str, op=None, slot_wait: float = 180.0) -> Dict:
        """Path discovery (R15): the PATH_RESPONSE from that contact. An
        ERROR reply to the send is a RadioRejected; holds the request slot."""
        contact = self._contact(name_or_key)
        if self._slot is not None:
            self._slot.acquire(slot_wait, op, 'mesh request')
        try:
            timeout = max(30, contact.get('timeout', 0) or 30)
            return self._call('Path discovery', lambda: mesh.discover_path(self.mc, contact, timeout),
                              timeout=timeout + 15, op=op)
        finally:
            if self._slot is not None:
                self._slot.release()

    def advert(self, name_or_key: str) -> Dict:
        """The path the last advert from that contact took (R15): raises
        NoAdvertPath when the companion heard none since it started."""
        contact = self._contact(name_or_key)
        try:
            event = check(self._run('get_advert_path',
                                    lambda: self.mc.commands.get_advert_path(contact), 10))
        except RadioRejected as e:
            if e.code == ERR_CODE_NOT_FOUND:
                name = contact.get('adv_name') or name_or_key
                raise NoAdvertPath(f'No advert path to {name}: no advert from it '
                                   f'heard since the radio started') from None
            raise
        return dict(getattr(event, 'payload', None) or {})

    def store_device_path(self, public_key: str, out_path: str, out_path_len) -> None:
        """The one place the stored contact follows its path on the radio (J5):
        hops -1 = flood, 0 = direct. Best effort; off the radio loop."""
        store = getattr(self._db(), 'set_contact_out_path', None)
        if store is None or out_path_len is None:
            return
        hops = int(out_path_len)
        try:
            store(public_key, (out_path or '').lower() if hops > 0 else '', hops)
        except Exception as e:
            logger.warning(f"Device path of {public_key[:12]} not stored: {e}")

    def contact_info(self, name_or_key: str) -> Dict:
        """Get full info for a contact."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self._radio.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        return {'success': True, 'data': dict(contact)}

    def contact_path(self, name_or_key: str) -> Dict:
        """Get path info for a contact."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self._radio.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        return {'success': True, 'data': {
            'out_path': contact.get('out_path', ''),
            'out_path_len': contact.get('out_path_len', -1),
            'out_path_hash_mode': contact.get('out_path_hash_mode', 0),
        }}

    def discover_path(self, name_or_key: str, op=None) -> Dict:
        """Discover a new path to a contact (2.x dict over discover())."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        try:
            return {'success': True, 'data': self.discover(name_or_key, op)}
        except Exception as e:
            logger.error(f"discover_path failed: {e}")
            return {'success': False, 'error': str(e)}

    def change_path(self, name_or_key: str, path: str, hash_size: int = 1) -> Dict:
        """Change the path to a contact. hash_size: 1/2/3 bytes per hop."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self._radio.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            self._radio.execute(self._radio._change_path_async(contact, path, hash_size=hash_size), timeout=10)
            return {'success': True, 'message': f'Path changed for {contact.get("adv_name", name_or_key)}'}
        except Exception as e:
            logger.error(f"change_path failed: {e}")
            return {'success': False, 'error': str(e)}

    def advert_path(self, name_or_key: str) -> Dict:
        """Get advertisement path for a contact (2.x dict over advert())."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        try:
            return {'success': True, 'data': self.advert(name_or_key)}
        except NoAdvertPath as e:
            return {'success': False, 'error': str(e), 'error_kind': 'not_found'}
        except Exception as e:
            logger.error(f"advert_path failed: {e}")
            return {'success': False, 'error': str(e)}

    def share_contact(self, name_or_key: str) -> Dict:
        """Share a contact with others on the mesh."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self._radio.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            self._radio.execute(self.mc.commands.share_contact(contact), timeout=10)
            return {'success': True, 'message': f'Contact shared: {contact.get("adv_name", name_or_key)}'}
        except Exception as e:
            logger.error(f"share_contact failed: {e}")
            return {'success': False, 'error': str(e)}

    def export_contact(self, name_or_key: str) -> Dict:
        """Export a contact as URI."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        contact, error = self._radio.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        try:
            event = self._radio.execute(self.mc.commands.export_contact(contact), timeout=10)
            if event and hasattr(event, 'payload'):
                uri = event.payload.get('uri', '')
                if isinstance(uri, bytes):
                    uri = 'meshcore://' + uri.hex()
                return {'success': True, 'data': {'uri': uri}}
            return {'success': False, 'error': 'No export response'}
        except Exception as e:
            logger.error(f"export_contact failed: {e}")
            return {'success': False, 'error': str(e)}

    def import_contact_uri(self, uri: str) -> Dict:
        """Import a contact from meshcore:// URI.

        Supports two formats:
        - Mobile app URI: meshcore://contact/add?name=...&public_key=...&type=...
        - Hex blob URI:   meshcore://<hex_data> (signed advert blob)
        """
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        # Try mobile app URI format first
        parsed = parse_meshcore_uri(uri)
        if parsed:
            return self._radio.add_contact_manual(parsed['name'], parsed['public_key'], parsed['type'])

        # Fallback: hex blob (signed advert) format
        try:
            if uri.startswith('meshcore://'):
                hex_data = uri[11:]
            else:
                hex_data = uri
            contact_bytes = bytes.fromhex(hex_data)
            self._radio.execute(self.mc.commands.import_contact(contact_bytes), timeout=10)
            # Refresh contacts
            self._radio.execute(self.mc.commands.get_contacts(), timeout=10)
            return {'success': True, 'message': 'Contact imported'}
        except ValueError:
            return {'success': False, 'error': 'Invalid URI format (expected mobile app URI or hex data)'}
        except Exception as e:
            logger.error(f"import_contact failed: {e}")
            return {'success': False, 'error': str(e)}

    def change_contact_flags(self, name_or_key: str, flags: int) -> Dict:
        """Replace a contact's whole flags byte (bits: CONTACT_FLAG_BITS)."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}
        if not 0 <= flags <= 0xFF:
            return {'success': False, 'error': 'Flags must be 0-255'}
        contact, error = self._radio.find_contact(name_or_key)
        if error:
            return {'success': False, 'error': error}
        name = contact.get('adv_name', name_or_key)
        old_flags = int(contact.get('flags') or 0)
        try:
            event = self._radio.execute(self.mc.commands.change_contact_flags(contact, flags), timeout=10)
            if _event_failed(event):
                # the library writes the new value into the record before sending
                contact['flags'] = old_flags
                return {'success': False, 'error': _event_error_text(event)}
        except Exception as e:
            contact['flags'] = old_flags
            logger.error(f"change_flags failed: {e}")
            return {'success': False, 'error': str(e)}

        if flags & CONTACT_FLAG_REMOTE_CLI and not old_flags & CONTACT_FLAG_REMOTE_CLI:
            logger.warning(f"Remote CLI permission GRANTED to {name} "
                           f"({contact.get('public_key', '')[:12]}...)")
        elif old_flags & CONTACT_FLAG_REMOTE_CLI and not flags & CONTACT_FLAG_REMOTE_CLI:
            logger.info(f"Remote CLI permission revoked from {name}")
        # R15: the stored row follows, so the sync feed reports the change.
        db = self._db()
        if db is not None and contact.get('public_key'):
            try:
                db.set_contact_flags(contact['public_key'], flags)
            except Exception as e:
                logger.warning(f"Could not store the new flags of {name}: {e}")
        self._radio._publish('contacts.changed')
        return {'success': True, 'message': f'Flags changed for {name}',
                'old_flags': old_flags, 'flags': flags}

    def set_flags(self, name_or_key: str, **fields) -> Dict:
        """Change named flags (favourite, telemetry_base, telemetry_location,
        telemetry_environment, remote_cli); the others stay (R15). Typed:
        raises LookupError / ValueError / RadioError."""
        contact = self._contact(name_or_key)
        old = int(contact.get('flags') or 0)
        new = fields_to_flags(old, **fields)
        result = self.change_contact_flags(contact.get('public_key') or name_or_key, new)
        if not result.get('success'):
            from app.radio.commands import RadioRejected
            raise RadioRejected(result.get('error') or 'flags not changed')
        return {'flags': new, 'old_flags': old, 'fields': flags_to_fields(new)}

    # ── Device Management ────────────────────────────────────────
