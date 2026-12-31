"""
SQLite database for mc-webui v2.

Synchronous wrapper with WAL mode. Thread-safe via connection-per-call pattern.
"""

import logging
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

from app.storage import progress
from app.storage.connection import ConnectionProvider
from app.storage.writer import DatabaseWriter
from app.storage.radio_db.maintenance import MaintenanceRepository
from app.storage.radio_db.echoes import EchoRepository
from app.storage.radio_db.direct_messages import DirectMessageRepository
from app.storage.radio_db.dm_retries import DmRetryRepository
from app.storage.radio_db.event_map import EVENTS
from app.storage.radio_db.events import EventLog
from app.storage.radio_db.channel_messages import ChannelMessageRepository
from app.storage.radio_db.contact_paths import ContactPathRepository
from app.storage.radio_db.contacts import ContactRepository
from app.storage.radio_db.read_model import ReadModelRepository
from app.storage.radio_db.read_status import ReadStatusRepository
from app.storage.radio_db.repeaters import RepeaterRepository
from app.storage.radio_db.notify_profiles import NotifyProfileRepository
from app.storage.radio_db.search import SearchRepository
from app.storage.radio_db.rooms import RoomRepository
from app.storage.secretbox import LABEL_UPLOAD_TOKEN, SecretCodec
from app.storage.radio_db.observer_brokers import ObserverBrokerRepository
from app.storage.radio_db.analyzers import AnalyzerRepository
from app.storage.radio_db.regions import RegionRepository
from app.storage.radio_db.channels import ChannelRepository
from app.storage.radio_db.send_requests import SendRequestRepository
from app.storage.radio_db.settings import SettingsRepository
from app.storage.radio_db.device import DeviceRepository
from app.storage.migrations.runner import discover, migrate

logger = logging.getLogger(__name__)

SCHEMA_FILE = Path(__file__).parent / 'storage' / 'migrations' / 'radio' / '0001_baseline.sql'
RADIO_MIGRATIONS = discover('app.storage.migrations.radio')


def _url_host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or '').rstrip('.')
    except ValueError:
        return ''


class Database:
    """SQLite database with WAL mode for mc-webui v2."""

    def __init__(self, db_path: Path, backup_dir: Optional[Path] = None):
        self._provider = None
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Where a backup goes before a schema upgrade (create_app passes the
        # same MC_CONFIG_DIR/backups as the nightly backups).
        self.backup_dir = Path(backup_dir) if backup_dir else self.db_path.parent / 'backups'
        # Follows self.db_path, which main.py re-points at device connect.
        self._provider = ConnectionProvider(lambda: self.db_path)
        # Every write runs on this thread, on one connection (R6, ADR-006).
        self._writer = DatabaseWriter('db-writer', self._provider.open)
        self._provider.writer = self._writer
        self.maintenance_repo = MaintenanceRepository(self._provider)
        self.echo_repo = EchoRepository(self._provider)
        self.direct_message_repo = DirectMessageRepository(self._provider)
        self.dm_retry_repo = DmRetryRepository(self._provider)
        self.send_request_repo = SendRequestRepository(self._provider)     # J1
        self.events = EventLog(self._provider)
        self.channel_message_repo = ChannelMessageRepository(self._provider)
        self.contact_path_repo = ContactPathRepository(self._provider)
        self.contact_repo = ContactRepository(self._provider)
        self.read_status_repo = ReadStatusRepository(self._provider)
        self.notify_profile_repo = NotifyProfileRepository(self._provider)     # G7
        self.search_repo = SearchRepository(self._provider)      # G3
        self.read_model = ReadModelRepository(self._provider)    # /api/v1 reads (R16)
        # Stored passwords are sealed once create_app attaches the key (R14).
        self.secrets = SecretCodec()
        self.repeater_repo = RepeaterRepository(self._provider, self.secrets)
        self.room_repo = RoomRepository(self._provider, self.secrets)     # R18
        self.observer_broker_repo = ObserverBrokerRepository(self._provider, self.secrets)
        self.analyzer_repo = AnalyzerRepository(self._provider)
        self.region_repo = RegionRepository(self._provider)
        self.channel_repo = ChannelRepository(self._provider)
        self.settings_repo = SettingsRepository(self._provider)
        self.device_repo = DeviceRepository(self._provider)
        self._init_db()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @db_path.setter
    def db_path(self, value) -> None:
        # Re-pointed at device connect (main._choose_radio_db): the writer's
        # connection to the old file is closed after the jobs queued for it.
        self._db_path = Path(value)
        if self._provider is not None:
            self._provider.reset()

    # -- event log (R12) ------------------------------------------------------

    def _evwrite(self, name, fn, args, kwargs):
        """Run a write and the events EVENTS lists for it in one transaction."""
        import inspect
        specs = EVENTS[name]

        def job():
            bound = inspect.signature(fn).bind(*args, **kwargs)
            bound.apply_defaults()
            a = dict(bound.arguments)
            with self._provider.transaction() as conn:
                before = [s.before(a, conn) if s.before else None for s in specs]
                result = fn(*args, **kwargs)
                for spec, snap in zip(specs, before):
                    entity = spec.entity(a, result, conn, snap)
                    if entity is None:
                        continue
                    self.events.append(
                        conn, spec.type, spec.kind, entity,
                        conversation=spec.conversation(a, result, conn, snap) if spec.conversation else None,
                        data=spec.data(a, result, conn, snap) if spec.data else None,
                        coalesce=spec.coalesce)
                return result
        return self._writer.call(job)

    def attach_event_sink(self, sink) -> None:
        """``sink(event)`` gets every event after its transaction commits."""
        self._provider.event_sink = sink

    def read_events(self, since=None, limit: int = 500):
        """A page of the event log after cursor ``since`` (see EventLog.read)."""
        return self.events.read(since, limit)

    def event_cursor(self) -> str:
        """The cursor of the newest event."""
        return self.events.head()

    def submit(self, fn, *args, **kwargs):
        """Run ``fn`` as a job on the writer thread; returns a Future."""
        return self._writer.submit(fn, *args, **kwargs)

    def close(self, timeout: float = 2.0) -> bool:
        """Finish queued writes and end the writer thread (it restarts on demand)."""
        return self._writer.stop(timeout)

    def _init_db(self):
        """Create or upgrade the schema (app/storage/migrations/radio) and enable WAL."""
        result = migrate(self.db_path, RADIO_MIGRATIONS, backup_dir=self.backup_dir)
        self.schema_version = result.to_version
        logger.info(f"Database initialized: {self.db_path}")
        if getattr(self, 'secrets', None) is not None and self.secrets.box is not None:
            try:
                self.seal_stored_secrets()
            except Exception as e:
                logger.error(f"Encrypting stored passwords failed, carrying on: {e}")

    # -- secrets at rest (R14) -----------------------------------------------

    def attach_secret_box(self, box) -> dict:
        """Seal stored passwords with ``box`` from now on, and seal the
        plaintext ones already in the file."""
        self.secrets.box = box
        return self.seal_stored_secrets()

    def seal_stored_secrets(self) -> dict:
        """One job: seal 2.x plaintext repeater/MQTT passwords (and room passwords
        saved before the key was attached) and the upload
        token. Idempotent; no events (nothing observable changes)."""
        def job():
            with self._provider.transaction() as conn:
                conn.execute('PRAGMA secure_delete = ON')
                s1, u1 = self.repeater_repo.seal_plaintext(conn)
                s2, u2 = self.observer_broker_repo.seal_plaintext(conn)
                s3, u3 = self.settings_repo.seal_json_field(
                    conn, 'diagnostics_upload', 'token', self.secrets, LABEL_UPLOAD_TOKEN)
                s4, u4 = self.room_repo.seal_plaintext(conn)
            sealed, unreadable = s1 + s2 + s3 + s4, u1 + u2 + u3 + u4
            if sealed:
                # Rewrite the file so no freed page or WAL frame still holds a
                # 2.x plaintext (backups copy pages as they are). One-time:
                # later passes seal nothing.
                try:
                    with progress.working('compacting the database'):
                        conn = self._writer.connection()
                        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                        conn.execute('VACUUM')
                        conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
                except Exception as e:
                    logger.warning(f"Could not compact the database after encrypting: {e}")
            return {'sealed': sealed, 'unreadable': unreadable}
        result = self._writer.call(job)
        if result['sealed']:
            logger.info("Encrypted %d stored password(s) at rest", result['sealed'])
        if result['unreadable']:
            logger.warning("%d saved password(s) cannot be read: server/instance.key differs "
                           "from the one that wrote them. Re-enter them.", result['unreadable'])
        return result

    def _connect(self):
        """Yield a connection with auto-commit/rollback (one transaction)."""
        return self._provider.transaction()

    # ================================================================
    # Device
    # ================================================================

    def set_device_info(self, *args, **kwargs):
        return self._evwrite('set_device_info', self.device_repo.set_device_info, args, kwargs)

    def update_device_info(self, *args, **kwargs):
        return self._evwrite('update_device_info', self.device_repo.update_device_info, args, kwargs)

    def get_device_info(self, *args, **kwargs):
        return self.device_repo.get_device_info(*args, **kwargs)

    # ================================================================
    # Contacts
    # ================================================================

    def upsert_contact(self, *args, **kwargs):
        return self._evwrite('upsert_contact', self.contact_repo.upsert_contact, args, kwargs)

    def get_contacts(self, *args, **kwargs):
        return self.contact_repo.get_contacts(*args, **kwargs)

    def get_contacts_changed_since(self, *args, **kwargs):
        return self.contact_repo.get_contacts_changed_since(*args, **kwargs)

    def get_contact(self, *args, **kwargs):
        return self.contact_repo.get_contact(*args, **kwargs)

    def get_contact_by_prefix(self, *args, **kwargs):
        return self.contact_repo.get_contact_by_prefix(*args, **kwargs)

    def get_contact_by_name(self, *args, **kwargs):
        return self.contact_repo.get_contact_by_name(*args, **kwargs)

    def delete_contact(self, *args, **kwargs):
        return self._evwrite('delete_contact', self.contact_repo.delete_contact, args, kwargs)

    def hard_delete_contact(self, *args, **kwargs):
        return self._evwrite('hard_delete_contact', self.contact_repo.hard_delete_contact, args, kwargs)

    def cleanup_facts(self, *args, **kwargs):
        return self.contact_repo.cleanup_facts(*args, **kwargs)

    def forget_contacts(self, keys) -> dict:
        """Forget cached contacts in one transaction, each with the events of
        hard_delete_contact: {key: 'deleted', 'not_found' or why a cleanup
        keeps it back (app/domain/contact_cleanup.py), looked up right here}."""
        from app.domain.contact_cleanup import holds

        def job():
            with self._provider.transaction():
                facts = self.contact_repo.cleanup_facts(keys)
                nodes = {n.public_key: n for n in facts.nodes}
                out = {}
                for key in keys:
                    why = holds(nodes[key], facts) if key in nodes else ['not_found']
                    if not why:
                        self.hard_delete_contact(key)
                    out[key] = why[0] if why else 'deleted'
                return out
        return self._writer.call(job)

    def pre_cleanup_backup(self):
        from app.storage.backup import pre_cleanup_backup
        return pre_cleanup_backup(self.db_path, self.backup_dir)

    def downgrade_stale_device_contacts(self, *args, **kwargs):
        return self._evwrite('downgrade_stale_device_contacts', self.contact_repo.downgrade_stale_device_contacts, args, kwargs)

    def set_contact_flags(self, *args, **kwargs):
        return self._evwrite('set_contact_flags', self.contact_repo.set_contact_flags, args, kwargs)

    def set_contact_out_path(self, *args, **kwargs):
        return self._evwrite('set_contact_out_path', self.contact_repo.set_contact_out_path, args, kwargs)

    def set_contact_state(self, *args, **kwargs):
        return self._evwrite('set_contact_state', self.contact_repo.set_contact_state, args, kwargs)

    def get_blocked_contacts(self, *args, **kwargs):
        return self.contact_repo.get_blocked_contacts(*args, **kwargs)

    def record_pending_changed(self, keys) -> None:
        """Log that contacts became pending or stopped being so ('*': read the
        list again). Pending contacts live in the radio library, not here."""
        def job():
            with self._provider.transaction() as conn:
                for key in keys:
                    self.events.append(conn, 'contact.pending_changed', 'contact', key.lower(),
                                       coalesce=True)
        self._writer.call(job)

    def set_contact_protected(self, *args, **kwargs):
        return self._evwrite('set_contact_protected', self.contact_repo.set_contact_protected, args, kwargs)

    # ================================================================
    # Ignored / Blocked Contacts
    # ================================================================

    def set_contact_ignored(self, *args, **kwargs):
        return self._evwrite('set_contact_ignored', self.contact_repo.set_contact_ignored, args, kwargs)

    def set_contact_blocked(self, *args, **kwargs):
        return self._evwrite('set_contact_blocked', self.contact_repo.set_contact_blocked, args, kwargs)

    def is_contact_ignored(self, *args, **kwargs):
        return self.contact_repo.is_contact_ignored(*args, **kwargs)

    def is_contact_blocked(self, *args, **kwargs):
        return self.contact_repo.is_contact_blocked(*args, **kwargs)

    def get_ignored_keys(self, *args, **kwargs):
        return self.contact_repo.get_ignored_keys(*args, **kwargs)

    def get_blocked_keys(self, *args, **kwargs):
        return self.contact_repo.get_blocked_keys(*args, **kwargs)

    def set_name_blocked(self, *args, **kwargs):
        return self._evwrite('set_name_blocked', self.contact_repo.set_name_blocked, args, kwargs)

    def get_blocked_names_list(self, *args, **kwargs):
        return self.contact_repo.get_blocked_names_list(*args, **kwargs)

    def get_blocked_contact_names(self, *args, **kwargs):
        return self.contact_repo.get_blocked_contact_names(*args, **kwargs)

    # ================================================================
    # Protected Contacts (DB-backed)
    # ================================================================

    def get_protected_keys(self, *args, **kwargs):
        return self.contact_repo.get_protected_keys(*args, **kwargs)

    # ================================================================
    # App Settings (key-value store)
    # ================================================================

    def get_setting(self, *args, **kwargs):
        return self.settings_repo.get_setting(*args, **kwargs)

    def set_setting(self, *args, **kwargs):
        return self._evwrite('set_setting', self.settings_repo.set_setting, args, kwargs)

    def get_setting_json(self, *args, **kwargs):
        return self.settings_repo.get_setting_json(*args, **kwargs)

    def change_settings(self, *args, **kwargs):
        return self._evwrite('change_settings', self.settings_repo.change_settings, args, kwargs)

    def set_setting_json(self, *args, **kwargs):
        return self._evwrite('set_setting_json', self.settings_repo.set_setting_json, args, kwargs)

    # ================================================================
    # Channels
    # ================================================================

    def upsert_channel(self, *args, **kwargs):
        return self._writer.call(self.channel_repo.upsert_channel, *args, **kwargs)

    def get_channels(self, *args, **kwargs):
        return self.channel_repo.get_channels(*args, **kwargs)

    def add_channel(self, *args, **kwargs):
        return self._writer.call(self.channel_repo.add_channel, *args, **kwargs)

    def delete_channel_and_messages(self, *args, **kwargs):
        return self._writer.call(self.channel_repo.delete_channel_and_messages, *args, **kwargs)

    def delete_channel(self, *args, **kwargs):
        return self._writer.call(self.channel_repo.delete_channel, *args, **kwargs)

    # ================================================================
    # Regions (MeshCore flood scopes)
    # ================================================================

    def create_region(self, *args, **kwargs):
        return self._evwrite('create_region', self.region_repo.create_region, args, kwargs)

    def list_regions(self, *args, **kwargs):
        return self.region_repo.list_regions(*args, **kwargs)

    def get_region(self, *args, **kwargs):
        return self.region_repo.get_region(*args, **kwargs)

    def get_region_by_name(self, *args, **kwargs):
        return self.region_repo.get_region_by_name(*args, **kwargs)

    def delete_region(self, *args, **kwargs):
        return self._writer.call(self.region_repo.delete_region, *args, **kwargs)

    def set_channel_region(self, *args, **kwargs):
        return self._writer.call(self.region_repo.set_channel_region, *args, **kwargs)

    def set_default_region(self, *args, **kwargs):
        return self._evwrite('set_default_region', self.region_repo.set_default_region, args, kwargs)

    def get_default_region(self, *args, **kwargs):
        return self.region_repo.get_default_region(*args, **kwargs)

    # ================================================================
    # Analyzers (user-configured MeshCore Analyzer services)
    # ================================================================

    LETSMESH_ANALYZER_URL_TEMPLATE = 'https://analyzer.letsmesh.net/packets?packet_hash={packetHash}'
    LETSMESH_ANALYZER_NAME = 'Letsmesh Analyzer'
    _LETSMESH_SEED_FLAG = 'analyzer_letsmesh_seeded'
    # Added in 3.0 (B21), to existing installations too
    ANALYZER_PRESETS = (
        ('MeshCore Analyzer EU', 'https://meshcore-analyzer.eu/#packets?packet={packetHash}'),
        ('Meshcore-Polska', 'https://analyzer.meshcore-polska.pl/#packets?packet={packetHash}'),
        ('MarWoj Analyzer', 'https://analyzer.marwoj.net/#/packets/{packetHash}'),
    )
    _PRESETS_SEED_FLAG = 'analyzer_presets_seeded'

    def seed_default_analyzers(self) -> None:
        """Add the ready-made analyzers, each group once per database.

        An app_settings flag per group marks it as done, so a row the user
        later renames, disables or deletes is not created again.
        """
        if self.get_setting(self._LETSMESH_SEED_FLAG) is None:
            self._seed_letsmesh_analyzer()
        if self.get_setting(self._PRESETS_SEED_FLAG) is None:
            self._seed_analyzer_presets()

    def _seed_letsmesh_analyzer(self) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO analyzers (name, url_template) VALUES (?, ?)",
                (self.LETSMESH_ANALYZER_NAME, self.LETSMESH_ANALYZER_URL_TEMPLATE)
            )
        self.set_setting(self._LETSMESH_SEED_FLAG, '1')

    def _seed_analyzer_presets(self) -> None:
        """ANALYZER_PRESETS, but for a site (or a name) that is in the list
        already. Through create_analyzer: clients of an existing installation
        hear of the new rows."""
        rows = self.list_analyzers()
        hosts = {_url_host(r['url_template']) for r in rows}
        names = {r['name'] for r in rows}
        for name, url in self.ANALYZER_PRESETS:
            if _url_host(url) not in hosts and name not in names:
                self.create_analyzer(name, url)
        self.set_setting(self._PRESETS_SEED_FLAG, '1')

    def create_analyzer(self, *args, **kwargs):
        return self._evwrite('create_analyzer', self.analyzer_repo.create_analyzer, args, kwargs)

    def list_analyzers(self, *args, **kwargs):
        return self.analyzer_repo.list_analyzers(*args, **kwargs)

    def get_analyzer(self, *args, **kwargs):
        return self.analyzer_repo.get_analyzer(*args, **kwargs)

    def update_analyzer(self, *args, **kwargs):
        return self._evwrite('update_analyzer', self.analyzer_repo.update_analyzer, args, kwargs)

    def delete_analyzer(self, *args, **kwargs):
        return self._evwrite('delete_analyzer', self.analyzer_repo.delete_analyzer, args, kwargs)

    def set_default_analyzer(self, *args, **kwargs):
        return self._evwrite('set_default_analyzer', self.analyzer_repo.set_default_analyzer, args, kwargs)

    # ================================================================
    # Observer brokers (MQTT targets for packet capture publishing)
    # ================================================================

    def create_observer_broker(self, *args, **kwargs):
        return self._evwrite('create_observer_broker', self.observer_broker_repo.create_observer_broker, args, kwargs)

    def list_observer_brokers(self, *args, **kwargs):
        return self.observer_broker_repo.list_observer_brokers(*args, **kwargs)

    def get_observer_broker(self, *args, **kwargs):
        return self.observer_broker_repo.get_observer_broker(*args, **kwargs)

    def update_observer_broker(self, *args, **kwargs):
        return self._evwrite('update_observer_broker', self.observer_broker_repo.update_observer_broker, args, kwargs)

    def delete_observer_broker(self, *args, **kwargs):
        return self._evwrite('delete_observer_broker', self.observer_broker_repo.delete_observer_broker, args, kwargs)

    # ================================================================
    # My Repeaters (saved repeater logins for the admin panel)
    # ================================================================

    def get_repeaters(self, *args, **kwargs):
        return self.repeater_repo.get_repeaters(*args, **kwargs)

    def get_repeater(self, *args, **kwargs):
        return self.repeater_repo.get_repeater(*args, **kwargs)

    def repeater_summaries(self, *args, **kwargs):
        return self.repeater_repo.repeater_summaries(*args, **kwargs)

    def note_repeater_session(self, *args, **kwargs):
        return self._evwrite('note_repeater_session', self.repeater_repo.note_repeater_session,
                             args, kwargs)

    def add_repeater(self, *args, **kwargs):
        return self._evwrite('add_repeater', self.repeater_repo.add_repeater, args, kwargs)

    def set_repeater_password(self, *args, **kwargs):
        return self._evwrite('set_repeater_password', self.repeater_repo.set_repeater_password, args, kwargs)

    def update_repeater_login(self, *args, **kwargs):
        return self._evwrite('update_repeater_login', self.repeater_repo.update_repeater_login, args, kwargs)

    def delete_repeater(self, *args, **kwargs):
        return self._evwrite('delete_repeater', self.repeater_repo.delete_repeater, args, kwargs)

    # ================================================================
    # Room servers (R18): per-room settings; the password stays server-side
    # ================================================================

    def get_rooms(self, *args, **kwargs):
        return self.room_repo.get_rooms(*args, **kwargs)

    def get_room(self, *args, **kwargs):
        return self.room_repo.get_room(*args, **kwargs)

    def get_room_password(self, *args, **kwargs):
        return self.room_repo.get_room_password(*args, **kwargs)

    def save_room_settings(self, *args, **kwargs):
        return self._evwrite('save_room_settings', self.room_repo.save_room_settings, args, kwargs)

    def set_room_password(self, *args, **kwargs):
        return self._evwrite('set_room_password', self.room_repo.set_room_password, args, kwargs)

    def update_room_login(self, *args, **kwargs):
        return self._evwrite('update_room_login', self.room_repo.update_room_login, args, kwargs)

    def set_channel_scope(self, *args, **kwargs):
        return self._evwrite('set_channel_scope', self.region_repo.set_channel_scope, args, kwargs)

    def get_channel_scope(self, *args, **kwargs):
        return self.region_repo.get_channel_scope(*args, **kwargs)

    def get_all_channel_scopes(self, *args, **kwargs):
        return self.region_repo.get_all_channel_scopes(*args, **kwargs)

    # ================================================================
    # Channel Messages
    # ================================================================

    def insert_channel_message(self, *args, **kwargs):
        return self._writer.call(self.channel_message_repo.insert_channel_message, *args, **kwargs)

    def get_channel_message_by_id(self, *args, **kwargs):
        return self.channel_message_repo.get_channel_message_by_id(*args, **kwargs)

    def get_channel_messages_by_ids(self, *args, **kwargs):
        return self.channel_message_repo.get_channel_messages_by_ids(*args, **kwargs)

    def get_channel_messages(self, *args, **kwargs):
        return self.channel_message_repo.get_channel_messages(*args, **kwargs)

    def get_message_dates(self, *args, **kwargs):
        return self.channel_message_repo.get_message_dates(*args, **kwargs)

    def get_channel_messages_by_date(self, *args, **kwargs):
        return self.channel_message_repo.get_channel_messages_by_date(*args, **kwargs)

    def delete_channel_messages(self, *args, **kwargs):
        return self._evwrite('delete_channel_messages', self.channel_message_repo.delete_channel_messages, args, kwargs)

    # ================================================================
    # Direct Messages
    # ================================================================

    def insert_direct_message(self, *args, **kwargs):
        return self._evwrite('insert_direct_message', self.direct_message_repo.insert_direct_message, args, kwargs)

    # -- DM retry state (R11): writes on the writer, reads on short connections

    def record_operation_finished(self, op: dict) -> None:
        """Log that a submitted operation ended (R15, sync feed): kind, state,
        error type and target only, never its result or error text."""
        data = {k: op.get(k) for k in ('kind', 'state', 'error_type', 'target')}

        def job():
            with self._provider.transaction() as conn:
                self.events.append(conn, 'operation.finished', 'operation', op['id'], data=data)
        self._writer.call(job)

    def insert_dm_with_retry(self, dm: dict, retry: dict) -> int:
        """Insert an outgoing DM and open its retry, in one writer job."""
        from app.domain.ids import conversation_for_dm

        def job():
            with self._provider.transaction() as conn:
                dm_id = self.direct_message_repo.insert_direct_message(**dm)
                self.dm_retry_repo.start(dm_id, **retry)
                self.events.append(conn, 'message.added', 'direct_message', dm_id,
                                   conversation=conversation_for_dm(dm.get('contact_pubkey')))
            return dm_id
        return self._writer.call(job)

    def begin_send(self, *args, **kwargs):
        return self._writer.call(self.send_request_repo.begin, *args, **kwargs)

    def get_send(self, *args, **kwargs):
        return self.send_request_repo.get(*args, **kwargs)

    def finish_send(self, *args, **kwargs):
        return self._writer.call(self.send_request_repo.finish, *args, **kwargs)

    def dm_retry_set_attempt(self, *args, **kwargs):
        return self._evwrite('dm_retry_set_attempt', self.dm_retry_repo.set_attempt, args, kwargs)

    def dm_retry_add_code(self, *args, **kwargs):
        return self._writer.call(self.dm_retry_repo.add_code, *args, **kwargs)

    def dm_retry_set_path_rotated(self, *args, **kwargs):
        return self._writer.call(self.dm_retry_repo.set_path_rotated, *args, **kwargs)

    def dm_retry_finish(self, *args, **kwargs):
        return self._evwrite('dm_retry_finish', self.dm_retry_repo.finish, args, kwargs)

    def dm_retry_confirm(self, *args, **kwargs):
        return self._evwrite('dm_retry_confirm', self.dm_retry_repo.confirm, args, kwargs)

    def get_dm_retry(self, *args, **kwargs):
        return self.dm_retry_repo.get(*args, **kwargs)

    def dm_retry_lookup_code(self, *args, **kwargs):
        return self.dm_retry_repo.lookup_code(*args, **kwargs)

    def dm_retry_oldest_open_for_contact(self, *args, **kwargs):
        return self.dm_retry_repo.oldest_open_for_contact(*args, **kwargs)

    def dm_retry_left_over(self, *args, **kwargs):
        return self.dm_retry_repo.left_over(*args, **kwargs)

    def dm_retry_open_codes(self, *args, **kwargs):
        return self.dm_retry_repo.open_codes(*args, **kwargs)

    def get_dm_messages(self, *args, **kwargs):
        return self.direct_message_repo.get_dm_messages(*args, **kwargs)

    def get_dm_conversations(self, *args, **kwargs):
        return self.direct_message_repo.get_dm_conversations(*args, **kwargs)

    # ================================================================
    # ACKs
    # ================================================================

    def insert_ack(self, *args, **kwargs):
        return self._evwrite('insert_ack', self.echo_repo.insert_ack, args, kwargs)

    def claim_ack(self, *args, **kwargs):
        return self._evwrite('claim_ack', self.echo_repo.claim_ack, args, kwargs)

    def get_ack_for_dm(self, *args, **kwargs):
        return self.echo_repo.get_ack_for_dm(*args, **kwargs)

    def get_dm_by_id(self, *args, **kwargs):
        return self.direct_message_repo.get_dm_by_id(*args, **kwargs)

    def update_dm_delivery_info(self, *args, **kwargs):
        return self._evwrite('update_dm_delivery_info', self.direct_message_repo.update_dm_delivery_info, args, kwargs)

    def update_dm_delivery_status(self, *args, **kwargs):
        return self._evwrite('update_dm_delivery_status', self.direct_message_repo.update_dm_delivery_status, args, kwargs)

    def get_recent_delivered_dm_with_empty_path(self, *args, **kwargs):
        return self.direct_message_repo.get_recent_delivered_dm_with_empty_path(*args, **kwargs)

    def relink_orphaned_dms(self, *args, **kwargs):
        return self._evwrite('relink_orphaned_dms', self.direct_message_repo.relink_orphaned_dms, args, kwargs)

    def find_dm_duplicate(self, *args, **kwargs):
        return self.direct_message_repo.find_dm_duplicate(*args, **kwargs)

    def relink_orphaned_incoming_dms(self, *args, **kwargs):
        return self._evwrite('relink_orphaned_incoming_dms', self.direct_message_repo.relink_orphaned_incoming_dms, args, kwargs)

    # ================================================================
    # Echoes
    # ================================================================

    def insert_echo(self, *args, **kwargs):
        return self._writer.call(self.echo_repo.insert_echo, *args, **kwargs)

    def get_echoes_for_message(self, *args, **kwargs):
        return self.echo_repo.get_echoes_for_message(*args, **kwargs)

    def get_echoes_for_dm(self, *args, **kwargs):
        return self.echo_repo.get_echoes_for_dm(*args, **kwargs)

    def dm_echo_summaries(self, *args, **kwargs):
        return self.echo_repo.dm_echo_summaries(*args, **kwargs)

    def set_dm_pkt_payload(self, *args, **kwargs):
        return self._evwrite('set_dm_pkt_payload', self.direct_message_repo.set_dm_pkt_payload, args, kwargs)

    def echo_summaries(self, *args, **kwargs):
        return self.echo_repo.echo_summaries(*args, **kwargs)

    def get_echoes_for_payloads(self, *args, **kwargs):
        return self.echo_repo.get_echoes_for_payloads(*args, **kwargs)

    def update_message_pkt_payload(self, *args, **kwargs):
        return self._evwrite('update_message_pkt_payload', self.channel_message_repo.update_message_pkt_payload, args, kwargs)

    def update_message_raw_packet(self, *args, **kwargs):
        return self._evwrite('update_message_raw_packet', self.channel_message_repo.update_message_raw_packet, args, kwargs)

    def set_echo_state(self, *args, **kwargs):
        return self._evwrite('set_echo_state', self.channel_message_repo.set_echo_state, args, kwargs)

    def fail_stale_echo_states(self, *args, **kwargs):
        return self._writer.call(self.channel_message_repo.fail_stale_echo_states, *args, **kwargs)

    def echo_state_of(self, *args, **kwargs):
        return self.channel_message_repo.echo_state_of(*args, **kwargs)

    def has_own_channel_message_with_pkt_payload(self, *args, **kwargs):
        return self.channel_message_repo.has_own_channel_message_with_pkt_payload(*args, **kwargs)

    # ================================================================
    # Paths
    # ================================================================

    def insert_path(self, *args, **kwargs):
        return self._writer.call(self.echo_repo.insert_path, *args, **kwargs)

    # ================================================================
    # Contact Paths (user-configured paths for DM routing)
    # ================================================================

    def get_contact_paths(self, *args, **kwargs):
        return self.contact_path_repo.get_contact_paths(*args, **kwargs)

    def find_contact_path(self, *args, **kwargs):
        return self.contact_path_repo.find_contact_path(*args, **kwargs)

    def add_contact_path(self, *args, **kwargs):
        return self._evwrite('add_contact_path', self.contact_path_repo.add_contact_path, args, kwargs)

    def update_contact_path(self, *args, **kwargs):
        return self._evwrite('update_contact_path', self.contact_path_repo.update_contact_path, args, kwargs)

    def delete_contact_path(self, *args, **kwargs):
        return self._evwrite('delete_contact_path', self.contact_path_repo.delete_contact_path, args, kwargs)

    def delete_all_contact_paths(self, *args, **kwargs):
        return self._evwrite('delete_all_contact_paths', self.contact_path_repo.delete_all_contact_paths, args, kwargs)

    def reorder_contact_paths(self, *args, **kwargs):
        return self._evwrite('reorder_contact_paths', self.contact_path_repo.reorder_contact_paths, args, kwargs)

    def get_primary_contact_path(self, *args, **kwargs):
        return self.contact_path_repo.get_primary_contact_path(*args, **kwargs)

    def set_contact_no_auto_flood(self, *args, **kwargs):
        return self._evwrite('set_contact_no_auto_flood', self.contact_repo.set_contact_no_auto_flood, args, kwargs)

    def get_contact_no_auto_flood(self, *args, **kwargs):
        return self.contact_repo.get_contact_no_auto_flood(*args, **kwargs)

    def get_repeater_contacts(self, *args, **kwargs):
        return self.contact_repo.get_repeater_contacts(*args, **kwargs)

    # ================================================================
    # Advertisements
    # ================================================================

    def insert_advertisement(self, *args, **kwargs):
        return self._writer.call(self.contact_repo.insert_advertisement, *args, **kwargs)

    def get_advertisements(self, *args, **kwargs):
        return self.contact_repo.get_advertisements(*args, **kwargs)

    # ================================================================
    # Read Status
    # ================================================================

    def mark_read(self, *args, **kwargs):
        return self._evwrite('mark_read', self.read_status_repo.mark_read, args, kwargs)

    def get_read_status(self, *args, **kwargs):
        return self.read_status_repo.get_read_status(*args, **kwargs)

    def set_channel_notify(self, *args, **kwargs):
        return self._evwrite('set_channel_notify', self.read_status_repo.set_channel_notify, args, kwargs)

    def set_channel_muted(self, *args, **kwargs):
        return self._evwrite('set_channel_muted', self.read_status_repo.set_channel_muted, args, kwargs)

    def get_muted_channels(self, *args, **kwargs):
        return self.read_status_repo.get_muted_channels(*args, **kwargs)

    def get_channel_notify_profiles(self, *args, **kwargs):
        return self.read_status_repo.get_channel_notify_profiles(*args, **kwargs)

    def clear_channel_notify_profile(self, *args, **kwargs):
        return self._writer.call(self.notify_profile_repo.clear_channels, *args, **kwargs)

    def get_notification_profiles(self, *args, **kwargs):
        return self.notify_profile_repo.load(*args, **kwargs)

    def edit_notification_profiles(self, *args, **kwargs):
        return self._writer.call(self.notify_profile_repo.edit, *args, **kwargs)

    def set_channel_favorite(self, *args, **kwargs):
        return self._evwrite('set_channel_favorite', self.read_status_repo.set_channel_favorite, args, kwargs)

    def get_favorite_channels(self, *args, **kwargs):
        return self.read_status_repo.get_favorite_channels(*args, **kwargs)

    # ================================================================
    # /api/v1 read model (R16): named columns only, blocked senders filtered
    # ================================================================

    def channel_summaries(self, *args, **kwargs):
        return self.read_model.channel_summaries(*args, **kwargs)

    def unread_channel_texts(self, *args, **kwargs):
        return self.read_model.unread_channel_texts(*args, **kwargs)

    def dm_summaries(self, *args, **kwargs):
        return self.read_model.dm_summaries(*args, **kwargs)

    def dm_prefix_summaries(self, *args, **kwargs):
        return self.read_model.dm_prefix_summaries(*args, **kwargs)

    def dm_peers(self, *args, **kwargs):
        return self.read_model.dm_peers(*args, **kwargs)

    def contacts_by_prefixes(self, *args, **kwargs):
        return self.read_model.contacts_by_prefixes(*args, **kwargs)

    def room_summaries(self, *args, **kwargs):
        return self.read_model.room_summaries(*args, **kwargs)

    def channel_page(self, *args, **kwargs):
        return self.read_model.channel_page(*args, **kwargs)

    def dm_page(self, *args, **kwargs):
        return self.read_model.dm_page(*args, **kwargs)

    def channel_messages_by_ids(self, *args, **kwargs):
        return self.read_model.channel_messages_by_ids(*args, **kwargs)

    def direct_messages_by_ids(self, *args, **kwargs):
        return self.read_model.direct_messages_by_ids(*args, **kwargs)

    def newest_message_ts(self, *args, **kwargs):
        return self.read_model.newest_message_ts(*args, **kwargs)

    def slot_of_channel(self, *args, **kwargs):
        return self.read_model.slot_of_channel(*args, **kwargs)

    # ================================================================
    # Full-Text Search
    # ================================================================

    def search_page(self, *args, **kwargs):
        return self.search_repo.search_page(*args, **kwargs)

    def search_messages(self, *args, **kwargs):
        return self.maintenance_repo.search_messages(*args, **kwargs)

    # ================================================================
    # Maintenance
    # ================================================================

    def get_status_summary(self, *args, **kwargs):
        return self.maintenance_repo.get_status_summary(*args, **kwargs)

    def get_stats(self, *args, **kwargs):
        return self.maintenance_repo.get_stats(*args, **kwargs)

    def cleanup_old_messages(self, *args, **kwargs):
        return self._writer.call(self.maintenance_repo.cleanup_old_messages, *args, **kwargs)

    def vacuum(self, *args, **kwargs):
        return self.maintenance_repo.vacuum(*args, **kwargs)

    # ================================================================
    # Backup
    # ================================================================

    def create_backup(self, *args, **kwargs):
        return self.maintenance_repo.create_backup(*args, **kwargs)

    def list_backups(self, *args, **kwargs):
        return self.maintenance_repo.list_backups(*args, **kwargs)

    def cleanup_old_backups(self, *args, **kwargs):
        return self.maintenance_repo.cleanup_old_backups(*args, **kwargs)
