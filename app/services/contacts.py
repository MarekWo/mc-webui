"""Contacts on the device and in the cache: list, add, approve, move, delete, flags (stage 3, R9).

Moved verbatim from app/device_manager.py; the methods keep the 2.x result
dicts (typed results come with /api/v1, R16). The receive handlers that
upsert contacts (adverts, NEW_CONTACT, the connect sync) stay on the facade
until the event translation is split (R12)."""
import logging
import time
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Dict, List, Optional

from app.domain.contacts import (
    CONTACT_FLAG_REMOTE_CLI, _device_contact_record, parse_meshcore_uri,
)
from app.radio.commands import (NotConnected, RadioRejected, RadioTimeout, _event_error_text,
                                _event_failed, check)
from app.radio.raw import wait_for
from app.services.base import RadioService
from app.services.device import ContactsOnTheirWay

logger = logging.getLogger(__name__)

MAX_PENDING_EVENTS = 200

MANUAL_ADD = 'manual_add_contacts'
# Set while nobody knows whether the radio took the last change of it
MANUAL_ADD_UNKNOWN = 'manual_add_unknown'


class ContactsService(RadioService):
    """Contact management. ``radio`` is the DeviceManager facade."""

    def __init__(self, radio, db):
        super().__init__(radio, logger)
        self._db = db   # callable -> Database
        self._announced = None      # pending keys in the sync feed; None: never connected
        self.listed = False         # a client was told of pending contacts since the connect

    # -- pending contacts in the sync feed (J9) -------------------------------

    def became_pending(self, pubkey: str) -> bool:
        """True once per contact that is newly pending and not on the radio."""
        mc = self.mc
        if mc is None or pubkey not in (mc.pending_contacts or {}) \
                or pubkey in (mc.contacts or {}):
            return False
        if self._announced is None:
            self._announced = set()
        if pubkey in self._announced:
            return False
        self._announced.add(pubkey)
        return True

    def pending_changed(self, keys) -> None:
        """Log that these became pending or are not any more; never fails what
        changed them. Off the radio loop."""
        record = getattr(self._db(), 'record_pending_changed', None)
        if record is None or not keys:
            return
        try:
            record(keys)
        except Exception as e:
            logger.warning(f"Pending contacts not logged: {e}")

    def no_longer_pending(self, keys) -> None:
        for key in keys:
            (self._announced or set()).discard(key)
        self.pending_changed(keys if len(keys) <= MAX_PENDING_EVENTS else ['*'])

    def pending_reset(self) -> None:
        """At connect: the library starts with an empty list."""
        # Announced or not: one heard while ignored becomes pending when the
        # owner lifts that, which is no event of its own
        if self._announced is None or self._announced or self.listed:
            self.pending_changed(['*'])
        self._announced, self.listed = set(), False

    def get_contacts_from_device(self) -> List[Dict]:
        """Refresh contacts from device and return the list."""
        if not self._radio.is_connected:
            return []

        try:
            self._radio.execute(self.mc.ensure_contacts(follow=True))
            self._radio._sync_contacts_to_db()
            return self._db().get_contacts()
        except Exception as e:
            logger.error(f"Failed to get contacts: {e}")
            return self._db().get_contacts()  # return cached

    def delete_contact(self, pubkey: str) -> Dict:
        """Delete a contact from device and soft-delete in database."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            self._radio.execute(self.mc.commands.remove_contact(pubkey))
            self._db().delete_contact(pubkey)  # soft-delete: sets source='advert'
            # Also remove from in-memory contacts cache
            if self.mc.contacts and pubkey in self.mc.contacts:
                del self.mc.contacts[pubkey]
            return {'success': True, 'message': 'Contact deleted'}
        except Exception as e:
            logger.error(f"Failed to delete contact: {e}")
            return {'success': False, 'error': str(e)}

    def delete_cached_contact(self, pubkey: str) -> Dict:
        """Hard-delete a cache-only contact from the database."""
        try:
            # Don't delete if contact is on device
            if self.mc and self.mc.contacts and pubkey in self.mc.contacts:
                return {'success': False, 'error': 'Contact is on device, use delete_contact instead'}
            deleted = self._db().hard_delete_contact(pubkey)
            if deleted:
                return {'success': True, 'message': 'Cache contact deleted'}
            return {'success': False, 'error': 'Contact not found in cache'}
        except Exception as e:
            logger.error(f"Failed to delete cached contact: {e}")
            return {'success': False, 'error': str(e)}

    def push_to_device(self, pubkey: str) -> Dict:
        """Push a cache-only contact to the device."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        # Already on device?
        if self.mc.contacts and pubkey in self.mc.contacts:
            return {'success': False, 'error': 'Contact is already on device'}

        db_contact = self._db().get_contact(pubkey)
        if not db_contact:
            return {'success': False, 'error': 'Contact not found in cache'}

        name = db_contact.get('name', '')
        contact_type = db_contact.get('type', 1)
        if contact_type == 0:
            contact_type = 1  # NONE → COM

        return self.add_contact_manual(
            name=name,
            public_key=pubkey,
            contact_type=contact_type,
        )

    def move_to_cache(self, pubkey: str) -> Dict:
        """Move a device contact to cache (remove from device, keep in DB)."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        if not self.mc.contacts or pubkey not in self.mc.contacts:
            return {'success': False, 'error': 'Contact not on device'}

        contact = self.mc.contacts[pubkey]
        name = contact.get('adv_name', contact.get('name', ''))

        try:
            self._radio.execute(self.mc.commands.remove_contact(pubkey))
            self._db().delete_contact(pubkey)  # soft-delete: sets source='advert'
            if self.mc.contacts and pubkey in self.mc.contacts:
                del self.mc.contacts[pubkey]
            logger.info(f"Moved to cache: {name} ({pubkey[:12]}...)")
            return {'success': True, 'message': f'{name} moved to cache'}
        except Exception as e:
            logger.error(f"Failed to move contact to cache: {e}")
            return {'success': False, 'error': str(e)}

    def reset_path(self, pubkey: str) -> Dict:
        """Reset path to a contact."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            logger.info(f"Executing reset_path for {pubkey[:12]}...")
            result = self._radio.execute(self.mc.commands.reset_path(pubkey))
            logger.info(f"reset_path result: {result}")
            if not _event_failed(result):
                self._radio.paths.store_device_path(pubkey, '', -1)
            return {'success': True, 'message': 'Path reset'}
        except Exception as e:
            logger.error(f"Failed to reset path: {e}")
            return {'success': False, 'error': str(e)}

    def send_advert(self, flood: bool = False) -> Dict:
        """Send advertisement."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            self._radio.execute(self.mc.commands.send_advert(flood=flood))
            return {'success': True, 'message': 'Advert sent'}
        except Exception as e:
            logger.error(f"Failed to send advert: {e}")
            return {'success': False, 'error': str(e)}

    def set_manual_add_contacts(self, enabled: bool) -> Dict:
        """Enable/disable manual contact approval mode."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected',
                    'error_kind': 'not_connected'}

        def library():
            return self.mc.commands.set_manual_add_contacts(enabled)
        try:
            device = getattr(self._radio, 'device', None)
            if device is not None:
                device.set_params({MANUAL_ADD: enabled}, library)
                device.refresh(wait=False)
            else:
                check(self._radio.execute(library()))
            return {'success': True, 'message': f'Manual add contacts: {enabled}'}
        except KeyError as e:
            # Firmware may not support all fields needed by meshcore lib
            logger.warning(f"set_manual_add_contacts unsupported by firmware: {e}")
            return {'success': False, 'error': f'Firmware does not support this setting: {e}',
                    'error_kind': 'device'}
        except Exception as e:
            logger.error(f"Failed to set manual_add_contacts: {e}")
            kind = ('not_sent' if isinstance(e, ContactsOnTheirWay) else
                    'timeout' if isinstance(e, (RadioTimeout, FuturesTimeoutError)) else
                    'not_connected' if isinstance(e, NotConnected) else
                    'device' if isinstance(e, RadioRejected) else 'failed')
            return {'success': False, 'error': str(e) or 'no answer from the radio',
                    'error_kind': kind}

    def get_pending_contacts(self) -> List[Dict]:
        """Get contacts pending manual approval."""
        if not self._radio.is_connected:
            return []

        try:
            pending = self.mc.pending_contacts or {}
            return [
                {
                    'public_key': pk,
                    'name': c.get('adv_name', c.get('name', '')),
                    'type': c.get('type', c.get('adv_type', 0)),
                    'adv_lat': c.get('adv_lat'),
                    'adv_lon': c.get('adv_lon'),
                    'last_advert': c.get('last_advert'),
                }
                for pk, c in pending.items()
            ]
        except Exception as e:
            logger.error(f"Failed to get pending contacts: {e}")
            return []

    def approve_contact(self, pubkey: str) -> Dict:
        """Approve a pending contact."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            contact = (self.mc.pending_contacts or {}).get(pubkey)
            # Also check DB cache for contacts not in meshcore's pending list
            if not contact:
                db_contact = self._db().get_contact(pubkey)
                if db_contact and db_contact.get('source') == 'advert':
                    contact = {
                        'public_key': pubkey,
                        'name': db_contact.get('name', ''),
                        'adv_name': db_contact.get('name', ''),
                        'type': db_contact.get('type', 0),
                        'adv_lat': db_contact.get('adv_lat'),
                        'adv_lon': db_contact.get('adv_lon'),
                        'last_advert': db_contact.get('last_advert'),
                    }
            if not contact:
                return {'success': False, 'error': 'Contact not in pending list'}

            # Only a NEW_CONTACT event yields a complete record; the advert
            # and DB shapes above lack the keys add_contact() requires.
            contact = _device_contact_record(contact)
            event = self._radio.execute(self.mc.commands.add_contact(contact))
            if _event_failed(event):
                return {'success': False,
                        'error': f'Device refused the contact: {_event_error_text(event)}'}

            # Refresh mc.contacts so send_dm can find the new contact
            self._radio.execute(self.mc.ensure_contacts(follow=True))

            # Fallback: if ensure_contacts didn't pick up the new contact,
            # add it manually to mc.contacts (firmware may need time)
            if pubkey not in (self.mc.contacts or {}):
                if self.mc.contacts is None:
                    self.mc.contacts = {}
                self.mc.contacts[pubkey] = contact
                logger.info(f"Manually added {pubkey[:12]}... to mc.contacts")

            last_adv = contact.get('last_advert')
            last_advert_val = (
                str(int(last_adv))
                if last_adv and isinstance(last_adv, (int, float)) and last_adv > 0
                else str(int(time.time()))
            )
            self._db().upsert_contact(
                public_key=pubkey,
                name=contact.get('adv_name', contact.get('name', '')),
                type=contact.get('type', contact.get('adv_type', 0)),
                adv_lat=contact.get('adv_lat'),
                adv_lon=contact.get('adv_lon'),
                last_advert=last_advert_val,
                out_path=contact['out_path'],
                out_path_len=contact['out_path_len'],
                source='device',
                heard=False,  # added by hand, not heard (T1)
            )
            # Re-link orphaned DMs (from previous ON DELETE SET NULL)
            contact_name = contact.get('adv_name', contact.get('name', ''))
            self._db().relink_orphaned_dms(pubkey, name=contact_name)

            # Remove from pending list after successful approval
            self.mc.pending_contacts.pop(pubkey, None)
            self.no_longer_pending([pubkey])
            return {'success': True, 'message': 'Contact approved'}
        except Exception as e:
            logger.error(f"Failed to approve contact: {e}")
            return {'success': False, 'error': str(e)}

    def add_contact_manual(self, name: str, public_key: str, contact_type: int = 1) -> Dict:
        """Add a contact manually from name, public_key and type.

        This bypasses the pending/advert mechanism entirely — uses CMD_ADD_UPDATE_CONTACT
        (same as the MeshCore mobile app's QR code / URI sharing).
        """
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        # Validate inputs
        public_key = public_key.strip().lower()
        name = name.strip()
        if not name:
            return {'success': False, 'error': 'Name is required'}
        if len(public_key) != 64:
            return {'success': False, 'error': 'Public key must be 64 hex characters'}
        try:
            bytes.fromhex(public_key)
        except ValueError:
            return {'success': False, 'error': 'Public key must be valid hex'}
        if contact_type not in (1, 2, 3, 4):
            return {'success': False, 'error': 'Type must be 1 (COM), 2 (REP), 3 (ROOM), or 4 (SENS)'}

        try:
            # Re-adding a key the device already holds is a rename. The
            # firmware overwrites the whole stored contact, so start from the
            # device's own record: a rebuilt one would silently drop its flags
            # (favourite, telemetry and remote-CLI permissions) and its path.
            existing = (self.mc.contacts or {}).get(public_key)
            contact = _device_contact_record({
                **(existing or {'public_key': public_key}),
                'adv_name': name,
                'type': contact_type,
            })

            event = self._radio.execute(self.mc.commands.add_contact(contact))
            if _event_failed(event):
                return {'success': False,
                        'error': f'Device refused the contact: {_event_error_text(event)}'}

            # Refresh mc.contacts from device
            self._radio.execute(self.mc.ensure_contacts(follow=True))

            # Fallback: add to in-memory contacts if firmware needs time
            if public_key not in (self.mc.contacts or {}):
                if self.mc.contacts is None:
                    self.mc.contacts = {}
                self.mc.contacts[public_key] = contact
                logger.info(f"Manually added {public_key[:12]}... to mc.contacts")
            else:
                # ensure_contacts() only refetches after an advert, so the
                # in-memory record would keep the old name until then
                self.mc.contacts[public_key].update(contact)

            self._db().upsert_contact(
                public_key=public_key,
                name=name,
                type=contact_type,
                flags=contact['flags'],
                adv_lat=contact['adv_lat'],
                adv_lon=contact['adv_lon'],
                last_advert=str(contact['last_advert'] or int(time.time())),
                out_path=contact['out_path'],
                out_path_len=contact['out_path_len'],
                source='device',
                heard=False,  # added by hand, not heard (T1)
            )
            # Re-link orphaned DMs
            self._db().relink_orphaned_dms(public_key, name=name)

            logger.info(f"Manual add contact: {name} ({public_key[:12]}...) type={contact_type}")
            return {'success': True, 'message': f'Contact {name} added to device'}
        except Exception as e:
            logger.error(f"Failed to add contact manually: {e}")
            return {'success': False, 'error': str(e)}

    def reject_contact(self, pubkey: str) -> Dict:
        """Reject a pending contact (remove from pending list without adding)."""
        if not self._radio.is_connected:
            return {'success': False, 'error': 'Device not connected'}

        try:
            removed = self.mc.pending_contacts.pop(pubkey, None)
            if removed:
                self.no_longer_pending([pubkey])
                return {'success': True, 'message': 'Contact rejected'}
            # Also check DB cache - remove cache-only contacts on reject
            db_contact = self._db().get_contact(pubkey)
            if db_contact and db_contact.get('source') == 'advert':
                self._db().hard_delete_contact(pubkey)
                return {'success': True, 'message': 'Contact rejected'}
            return {'success': False, 'error': 'Contact not in pending list'}
        except Exception as e:
            logger.error(f"Failed to reject contact: {e}")
            return {'success': False, 'error': str(e)}

    def clear_pending_contacts(self) -> Dict:
        """Clear all pending contacts."""
        try:
            count = len(self.mc.pending_contacts) if self.mc and self.mc.pending_contacts else 0
            if self.mc and self.mc.pending_contacts is not None:
                keys = list(self.mc.pending_contacts)
                self.mc.pending_contacts.clear()
                self.no_longer_pending(keys)
            return {'success': True, 'message': f'Cleared {count} pending contacts'}
        except Exception as e:
            logger.error(f"Failed to clear pending contacts: {e}")
            return {'success': False, 'error': str(e)}

    # -- moved from app/meshcore/cli.py (R9) --------------------------------

    def device_contacts(self) -> Dict[str, Dict]:
        """Contacts actually on the device firmware (mc.contacts), keyed by key.

        Refreshes from the device first when the library marked the list
        dirty (adverts may carry new names or paths).
        """
        mc = self.mc
        if not mc:
            return {}
        if mc.contacts_dirty:
            self._radio.execute(mc.ensure_contacts(follow=True))
            self._radio._sync_contacts_to_db()
        if not mc.contacts:
            return {}
        contacts = {}
        for pk, contact in mc.contacts.items():
            last_adv = contact.get('last_advert')
            contacts[pk] = {
                'public_key': pk,
                'type': contact.get('type', 1),
                'flags': contact.get('flags', 0),
                'out_path_len': contact.get('out_path_len', -1),
                'out_path': contact.get('out_path', ''),
                'out_path_hash_mode': contact.get('out_path_hash_mode', 0),
                'adv_name': contact.get('adv_name', contact.get('name', '')),
                'last_advert': int(last_adv) if last_adv and isinstance(last_adv, (int, float)) and last_adv > 0 else 0,
                'adv_lat': contact.get('adv_lat', 0.0),
                'adv_lon': contact.get('adv_lon', 0.0),
                'lastmod': '',
            }
        return contacts

    def delete_by_selector(self, selector: str) -> Dict:
        """Delete a device contact by public key, name or key prefix."""
        if not selector or not selector.strip():
            return {'success': False, 'error': 'Contact selector is required'}
        selector = selector.strip()
        db = self._db()
        if db.get_contact(selector):
            return self._radio.delete_contact(selector)
        for c in db.get_contacts():
            if c.get('name', '').strip() == selector or c.get('public_key', '').startswith(selector):
                return self._radio.delete_contact(c['public_key'])
        return {'success': False, 'error': f"Contact not found: {selector}"}

    def auto_add_policy(self) -> dict:
        """Manual approval plus the firmware auto-add config (R15).
        ``supported`` is False on firmware without CMD_GET_AUTOADD_CONFIG."""
        from app.domain.contacts import autoadd_from_config
        self._require_connected()
        ours = getattr(getattr(self._radio, 'device', None), 'self_info', None) or {}
        info = getattr(self.mc, 'self_info', None) or {}
        manual = ours.get(MANUAL_ADD, info.get(MANUAL_ADD))
        manual = self.manual_add_setting() if manual is None else bool(manual)
        try:
            event = check(self._run('get_autoadd_config',
                                    lambda: self.mc.commands.get_autoadd_config(), 5))
        except RadioRejected:
            return {'manual': manual, 'supported': False}
        payload = getattr(event, 'payload', None) or {}
        return {'manual': manual, 'supported': True,
                **autoadd_from_config(payload.get('config', 0), payload.get('max_hops'))}

    def set_auto_add_policy(self, manual=None, types=None, overwrite_oldest=None,
                            hop_limit='unchanged', read_back: bool = True) -> dict:
        """Change any of manual approval, the auto-added types, overwrite of
        the oldest contact when full, the hop limit (None = no limit).
        ``read_back`` False: the caller reads the policy itself (None)."""
        from app.domain.contacts import autoadd_to_config
        from app.radio.raw import send_expect_ok
        if manual is not None and not isinstance(manual, bool):
            raise ValueError('manual must be true or false')
        self._require_connected()
        if types is not None or overwrite_oldest is not None or hop_limit != 'unchanged':
            event = check(self._run('get_autoadd_config',
                                    lambda: self.mc.commands.get_autoadd_config(), 5))
            payload = getattr(event, 'payload', None) or {}
            config, max_hops = autoadd_to_config(
                payload.get('config', 0), payload.get('max_hops'), types=types,
                overwrite_oldest=overwrite_oldest, hop_limit=hop_limit)
            frame = bytes([0x3A, config, max_hops])
            check(self._run('set_autoadd_config', lambda: send_expect_ok(self.mc, frame), 5))
        if manual is not None:
            result = self.set_manual_add(manual)
            if not result.get('success'):
                text = result.get('error') or 'manual approval not changed'
                kind = result.get('error_kind')
                raise {'timeout': RadioTimeout, 'not_sent': RadioTimeout, 'not_connected': NotConnected}.get(
                    kind, RadioRejected)(text)
        return self.auto_add_policy() if read_back else None

    def manual_add_setting(self) -> bool:
        """The stored manual-approval setting (also in self_info since
        firmware 1.x; auto_add_policy() reads that first)."""
        db = self._db()
        return db.get_setting_json('manual_add_contacts', False) if db else False

    def set_manual_add(self, enabled: bool) -> Dict:
        """Set manual approval on the device and persist it on success."""
        result = self._radio.set_manual_add_contacts(enabled)
        db = self._db()
        if result['success']:
            if db:
                db.set_setting_json(MANUAL_ADD, enabled)
                self._manual_add_known(db)
        elif result.get('error_kind') == 'timeout':
            self.manual_add_unknown(getattr(self._radio, 'radio_key', ''))
        return result

    # -- a change nobody knows the outcome of ----------------------------------

    @staticmethod
    def _of_radio(db, radio, job) -> None:
        """Run ``job()`` as a writer job when the database is that radio's;
        never raises (the radio has changed already, or not)."""
        def run():
            row = db.get_device_info() or {}
            if radio and (row.get('public_key') or '').lower() == radio:
                job()
        try:
            submit = getattr(db, 'submit', None)
            run() if submit is None else submit(run).result()
        except Exception as e:
            logger.warning(f"Manual approval setting not updated: {e}")

    @staticmethod
    def _manual_add_known(db) -> None:
        if db.get_setting_json(MANUAL_ADD_UNKNOWN, False):
            db.set_setting_json(MANUAL_ADD_UNKNOWN, False)

    def manual_add_unknown(self, radio: str) -> None:
        """A change of manual approval that the radio may have taken or not:
        the stored setting stays, and follows the next SELF_INFO."""
        db = self._db()
        self._of_radio(db, radio, lambda: db.set_setting_json(MANUAL_ADD_UNKNOWN, True))

    def settle_manual_add(self, radio: str, info: Dict) -> None:
        """The radio said SELF_INFO: after a change of unknown outcome the
        stored setting is what it has."""
        value = info.get(MANUAL_ADD)
        db = self._db()
        if value is None or not hasattr(db, 'change_settings'):
            return

        def job():
            if not db.get_setting_json(MANUAL_ADD_UNKNOWN, False):
                return
            values = {MANUAL_ADD_UNKNOWN: False}
            if bool(db.get_setting_json(MANUAL_ADD, False)) != bool(value):
                values[MANUAL_ADD] = bool(value)
            db.change_settings(values)
        self._of_radio(db, radio, job)

    def resolve_recipient(self, recipient: str) -> str:
        """Public key (or prefix) for a DM recipient given as name, key or prefix."""
        contact = self.mc.get_contact_by_name(recipient) if self.mc else None
        if contact:
            return contact.get('public_key', recipient)
        if len(recipient) >= 12 and all(c in '0123456789abcdef' for c in recipient.lower()):
            return recipient
        db_contact = self._db().get_contact_by_name(recipient)
        return db_contact['public_key'] if db_contact else recipient
