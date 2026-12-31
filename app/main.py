"""
mc-webui v2 — Flask application entry point

Direct device communication via meshcore library (no bridge).
"""

import json
import logging
import re
import shlex
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional
from flask import Flask, request as flask_request
from flask_socketio import SocketIO, emit, join_room
from werkzeug.middleware.proxy_fix import ProxyFix
from app import i18n
from app.config import config, runtime_config
from app.redact import redact_command, install_library_log_filter
from app.database import Database
from app.storage.server_db import ServerDatabase
from app.device_manager import (
    CONTACT_FLAG_BITS, CONTACT_FLAG_REMOTE_CLI, DeviceManager, describe_contact_flags,
    parse_meshcore_uri,
)
from app.diagnostics import DiagnosticsManager
from app.events.bus import EventBus
from app.log_handler import MemoryLogHandler
from app.observer import ObserverManager
from app.routes.views import views_bp
from app.routes.api import api_bp
from app.routes.i18n import i18n_bp
from app.routes.auth_pages import auth_pages_bp
from app.api.v1 import api_v1_bp
from app.api.v1.errors import install_app as install_v1_errors
from app.auth.guard import AuthGuard, current_principal
from app.auth.instance import InstanceKeys, load_or_create as load_instance_secret
from app.auth.service import AuthService
from app.web.gate import Gate
from app.web.socket_manager import AdmittedOnlyManager, SOCKETIO_OPTIONS
from app.web.sockets import bound_engineio
from app.web.wiring import wire_event_subscribers
from app import version as app_version  # resolved on first use, not at import

logger = logging.getLogger(__name__)


# Filter to suppress known werkzeug WebSocket errors
class WerkzeugWebSocketFilter(logging.Filter):
    def filter(self, record):
        if record.levelno == logging.ERROR:
            if 'write() before start_response' in str(record.msg):
                return False
            if record.exc_info and record.exc_info[1]:
                if 'write() before start_response' in str(record.exc_info[1]):
                    return False
        return True


class SigninCodeFilter(logging.Filter):
    """Keeps the one-time app sign-on code (/auth/app-signin?code=...) out of
    the werkzeug request line, and so out of /logs and diagnostics."""
    _RE = re.compile(r'(app-signin\?[^\s"]*?\bcode=)[^&\s"]+')

    def filter(self, record):
        try:
            text = record.getMessage()
        except Exception:
            return True
        if 'app-signin' in text and 'code=' in text:
            record.msg = self._RE.sub(r'\1***', text)
            record.args = None
        return True


def configure_logging():
    """Process-wide logging setup. Called by create_app(), not at import."""
    logging.basicConfig(
        level=getattr(logging, config.MC_LOG_LEVEL, logging.INFO),
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )
    # The meshcore library logs PINs and remote commands in clear at DEBUG
    install_library_log_filter()
    logging.getLogger('werkzeug').addFilter(WerkzeugWebSocketFilter())
    logging.getLogger('werkzeug').addFilter(SigninCodeFilter())
    # device_manager's DEBUG records reach the console, the log viewer and
    # diagnostics even though the root level is INFO.
    logging.getLogger('app.device_manager').setLevel(logging.DEBUG)
    logging.getLogger('app.radio').setLevel(logging.DEBUG)
    logging.getLogger('app.services').setLevel(logging.DEBUG)

# Largest request body Flask accepts (see create_app)
MAX_BODY = 1024 * 1024

# Initialize SocketIO globally
socketio = SocketIO()

# Global references (set in create_app)
db = None
device_manager = None
server_db = None      # app.storage.server_db.ServerDatabase (R5)
auth_guard = None     # app.auth.guard.AuthGuard of the last app built (R13)
ws_hub = None         # app.web.ws_hub.WsHub of the last app built (R16)


def _pubkey_db_name(public_key: str) -> str:
    """Return stable DB filename based on device public key prefix."""
    return f"mc_{public_key[:8].lower()}.db"


def _long_pubkey_db_name(public_key: str) -> str:
    """The name used when the 8-hex name is taken by another radio's file."""
    return f"mc_{public_key[:16].lower()}.db"


def _belongs_to_other_radio(path: Path, public_key: str) -> Optional[str]:
    """The full key stored in ``path`` when it is not ``public_key``, else None."""
    stored = _read_pubkey_from_db(path) if path.exists() else None
    if stored and stored.lower() != public_key.lower():
        return stored.lower()
    return None


def _read_pubkey_from_db(db_path: Path) -> Optional[str]:
    """Probe an existing DB file for the device public key.

    Uses a raw sqlite3 connection (not Database class) to avoid
    WAL creation side effects on a file that may be about to be renamed.
    """
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT public_key FROM device WHERE id = 1").fetchone()
            if row and row[0]:
                return row[0]
        finally:
            conn.close()
    except Exception:
        pass
    return None


def _rename_db_files(src: Path, dst: Path) -> bool:
    """Rename DB + WAL + SHM files. Returns True on success."""
    for suffix in ['', '-wal', '-shm']:
        s = Path(str(src) + suffix)
        d = Path(str(dst) + suffix)
        if s.exists():
            try:
                s.rename(d)
            except OSError as e:
                logger.error(f"Failed to rename {s.name} -> {d.name}: {e}")
                return False
    return True


def _resolve_db_path() -> Path:
    """Resolve database path using public-key-based naming.

    Priority:
    1. Explicit MC_DB_PATH (not mc-webui.db) -> use as-is
    2. Existing mc_*.db file (new pubkey-based format) -> use most recent
    3. Existing *.db (old device-name format) -> probe for pubkey, rename if possible
    4. Existing mc-webui.db (legacy default) -> probe for pubkey, rename if possible
    5. New install -> create mc-webui.db (will be renamed on first device connect)
    """
    if config.MC_DB_PATH:
        p = Path(config.MC_DB_PATH)
        if p.name != 'mc-webui.db':
            return p
        db_dir = p.parent
    else:
        db_dir = Path(config.MC_CONFIG_DIR)

    # 1. Scan for new-format DBs (mc_????????.db)
    try:
        new_format = sorted(
            [f for f in list(db_dir.glob('mc_????????.db'))
             + list(db_dir.glob('mc_????????????????.db')) if f.is_file()],
            key=lambda f: f.stat().st_mtime,
            reverse=True
        )
        if new_format:
            logger.info(f"Found database: {new_format[0].name}")
            return new_format[0]
    except OSError:
        pass

    # 2. Scan for old device-named DBs (anything except mc-webui.db and mc_*.db)
    try:
        old_format = sorted(
            [f for f in db_dir.glob('*.db')
             if f.name != 'mc-webui.db'
             and not re.match(r'^mc_[0-9a-f]{8}(?:[0-9a-f]{8})?\.db$', f.name)
             and f.is_file()],
            key=lambda f: f.stat().st_mtime,
            reverse=True
        )
        if old_format:
            db_file = old_format[0]
            pubkey = _read_pubkey_from_db(db_file)
            if pubkey:
                target = db_dir / _pubkey_db_name(pubkey)
                if not target.exists() and _rename_db_files(db_file, target):
                    logger.info(f"Migrated database: {db_file.name} -> {target.name}")
                    return target
                elif target.exists():
                    logger.info(f"Found database: {target.name}")
                    return target
            # No pubkey in device table yet — use as-is, rename deferred
            logger.info(f"Found legacy database: {db_file.name} (rename deferred)")
            return db_file
    except OSError:
        pass

    # 3. Check for mc-webui.db (legacy default)
    legacy = db_dir / 'mc-webui.db'
    if legacy.exists():
        pubkey = _read_pubkey_from_db(legacy)
        if pubkey:
            target = db_dir / _pubkey_db_name(pubkey)
            if not target.exists() and _rename_db_files(legacy, target):
                logger.info(f"Migrated database: {legacy.name} -> {target.name}")
                return target
        return legacy

    # 4. New install — will be renamed on first device connect
    return legacy


def _migrate_db_to_pubkey(db, public_key: str, registry=None):
    """Pick the connected radio's own database file, then record it (R5).

    Called after device connects and provides its public key. ``registry``
    (the server database's radio registry) remembers which file each radio
    uses and makes a radio change visible in the log; without it the file
    choice alone runs, as before R5.

    True when the registry had this radio before, or cannot say.
    """
    known = False
    if registry is not None:
        try:
            known = registry.get(public_key) is not None
        except Exception as e:
            known = True
            logger.error(f"Radio registry lookup failed: {e}")
    writer = getattr(db, '_writer', None)
    if writer is not None:
        # One job on the database's writer thread (R6): writes queued before
        # it land in the old file, and none can reopen it mid-rename.
        writer.call(_choose_radio_db, db, public_key)
    else:
        _choose_radio_db(db, public_key)
    if registry is not None:
        try:
            _record_radio(registry, public_key, db.db_path.name)
        except Exception as e:
            logger.error(f"Radio registry update failed: {e}")
    return known


def _record_radio(registry, public_key: str, db_file: str):
    last = registry.current()
    if last and last['public_key'] != public_key.lower():
        logger.warning(
            f"Radio changed: last connected was {last['public_key'][:8]}... "
            f"({last['name'] or 'unnamed'}, {last['db_file']}), now {public_key[:8].lower()}... "
            f"using {db_file}")
    registry.record_connected(public_key, db_file)


def _backfill_radio_registry(registry, db_dir: Path):
    """First start with a server database: register the radio files on disk."""
    if registry.list():
        return
    for f in sorted(Path(db_dir).glob('mc_*.db')):
        key = _read_pubkey_from_db(f)
        if key and len(key) == 64:
            try:
                registry.register_seen(key, f.name, seen_at=int(f.stat().st_mtime))
            except Exception as e:
                logger.warning(f"Could not register {f.name}: {e}")


def _choose_radio_db(db, public_key: str):
    """Rename DB file to public-key-based name if needed (the pre-R5 logic)."""
    target_name = _pubkey_db_name(public_key)
    current = db.db_path
    target = current.parent / target_name

    # The 8-hex name may hold another radio's history (a prefix collision or
    # a copied file): never adopt it, use the 16-hex name instead (R5).
    other = _belongs_to_other_radio(target, public_key)
    if other:
        longer = current.parent / _long_pubkey_db_name(public_key)
        logger.error(
            f"Database {target.name} belongs to radio {other[:16]}..., not to the "
            f"connected {public_key[:16].lower()}...; using {longer.name} instead")
        target = longer

    if current.resolve() == target.resolve():
        return

    if target.exists():
        # Target DB already exists — switch to it
        db.db_path = target
        db._init_db()
        db.seed_default_analyzers()     # it may be older than a seed
        logger.info(f"Switched to existing database: {target.name}")
        return

    # The file opened at startup is the newest one on disk. If it already
    # belongs to a different radio, renaming it would hand that radio's whole
    # history to this one. Leave it where it is and start a new file.
    stored_key = _read_pubkey_from_db(current)
    if stored_key and stored_key.lower() != public_key.lower():
        logger.warning(
            f"Database {current.name} belongs to another radio "
            f"({stored_key[:8].lower()}...); the connected radio is "
            f"{public_key[:8].lower()}.... Leaving {current.name} untouched and "
            f"starting a new database: {target.name}"
        )
        db.db_path = target
        db._init_db()
        db.seed_default_analyzers()
        return

    # Checkpoint WAL to merge pending writes before rename
    try:
        with db._connect() as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except Exception as e:
        logger.warning(f"WAL checkpoint before rename: {e}")

    if hasattr(db, '_provider'):
        db._provider.reset()          # close the writer's connection to the old name
    if _rename_db_files(current, target):
        db.db_path = target
        logger.info(f"Database renamed: {current.name} -> {target.name}")


def _refuse_legacy_data_dir():
    """Log and raise LegacyDataDirError on a pre-3.0 data directory (R19).

    Like SchemaTooNewError the exception leaves create_app(), so the process
    does not start: gunicorn halts on a worker that fails to boot, and
    `python -m app.main` exits with the traceback after the log line.
    """
    from app.storage.legacy_data import LegacyDataDirError, check_data_dir
    extra = [config.MC_DB_PATH] if config.MC_DB_PATH else []
    try:
        check_data_dir(Path(config.MC_CONFIG_DIR), extra)
    except LegacyDataDirError as e:
        logger.error(str(e))
        raise


def create_app(testing=False, database=None, manager=None, server_database=None, auth=None,
               check_legacy_data=None):
    """Create and configure Flask application.

    testing=True builds the same app (blueprints, Socket.IO handlers, context
    processor, observer and diagnostics objects) without touching the process
    or the data directory: no logging setup, no root log handler, no legacy
    data directory check, no device thread, no advert scheduler, no wait-for-device
    thread, no background scheduler. `database` (a Database) and `manager`
    (a DeviceManager or a stand-in) are injected; without `manager` a real,
    never-started DeviceManager is built, i.e. "device not connected".
    `server_database` (a ServerDatabase) is injected too; in test mode without
    it, one is built next to the injected database, never in the data dir.
    The production path (testing=False, nothing injected) is unchanged.
    `auth` ('on' | 'off') overrides MC_AUTH; test mode defaults to 'off', so
    the 2.x route tests run as the owner, and auth tests opt in.
    `check_legacy_data` (default: not testing) refuses a data directory that
    still holds v1/v2.0 files only 2.x can import (app/storage/legacy_data.py).
    """
    global db, device_manager, server_db, auth_guard, ws_hub

    if testing and database is None:
        raise ValueError("create_app(testing=True) needs an injected database")

    if not testing:
        configure_logging()

    # R19: 3.0 no longer imports v1 .msgs or the v2.0 JSON files. Checked
    # before anything in the data directory is created, renamed or migrated.
    if check_legacy_data is None:
        check_legacy_data = not testing
    if check_legacy_data:
        _refuse_legacy_data_dir()

    app = Flask(__name__)

    # Load configuration
    app.config['DEBUG'] = config.FLASK_DEBUG
    app.config['TESTING'] = testing

    # No route takes an upload: the largest legitimate body is a settings
    # document of a few KB. Public routes get less (app/auth/guard.py).
    app.config['MAX_CONTENT_LENGTH'] = MAX_BODY

    _log_retired_settings()

    # Inject version, branch, transport type, and UI language into all templates.
    # This is the single injection point for i18n — it covers every render_template()
    # in the app, including the six standalone pages loaded as fullscreen iframes.
    @app.context_processor
    def inject_globals():
        lang = i18n.resolve_lang()
        return {
            'release': app_version.RELEASE_VERSION,
            'version': app_version.VERSION_STRING,
            'git_branch': app_version.GIT_BRANCH,
            'transport_type': config.transport_type,
            # Demo mode reaches the templates here rather than through MC_CONFIG,
            # because the fullscreen iframe pages (console, repeaters, contacts,
            # dm, path-analyzer) never define MC_CONFIG and never load app.js —
            # and the console is precisely one of the things being locked.
            'demo_mode': bool(config.MC_DEMO),
            'demo_unlocked': _template_is_owner(),
            **_auth_template_vars(app),
            **_embed_template_vars(),
            'lang': lang,
            'i18n_catalog_url': i18n.catalog_url(lang),
            'available_languages': i18n.available_languages(),
            **i18n.make_helpers(lang),
        }

    # Register blueprints
    app.register_blueprint(views_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(i18n_bp)
    app.register_blueprint(auth_pages_bp)
    app.register_blueprint(api_v1_bp)
    install_v1_errors(app)

    # Initialize SocketIO
    # A manager of its own per app: emits reach admitted clients only.
    socketio.init_app(app, cors_allowed_origins="*", async_mode='threading',
                      client_manager=AdmittedOnlyManager(), **SOCKETIO_OPTIONS)
    bound_engineio(socketio.server.eio)

    # One bus per app: create_app() runs many times in tests, while `socketio`
    # is module-global, so a shared bus would collect duplicate subscribers.
    events = EventBus()
    # R17: one notification decision per message, on the server. Built
    # before the database and the radio exist, so both are looked up late.
    from app.services.notifications import NotificationDispatcher
    from app.services.sends import live_radio
    notifications = NotificationDispatcher(
        get_db=lambda: getattr(app, 'db', None), own_name=runtime_config.get_device_name,
        radio=lambda: live_radio(getattr(app, 'device_manager', None)))
    app.notifications = notifications
    wire_event_subscribers(events, socketio, notifications)
    app.events = events

    # Initialize in-memory log handler (ring buffer + WebSocket broadcast)
    log_handler = MemoryLogHandler(capacity=2000, events=events)
    log_handler.setLevel(logging.DEBUG)
    log_handler.setFormatter(logging.Formatter('%(message)s'))
    if not testing:
        logging.getLogger().addHandler(log_handler)
    app.log_handler = log_handler

    # v2: Initialize database (auto-detect device-named DB or use default)
    if database is not None:
        db = database
    else:
        db_path = _resolve_db_path()
        db = Database(db_path, backup_dir=Path(config.MC_CONFIG_DIR) / 'backups')
    app.db = db
    # R12: every committed event-log row is also published live (topic
    # 'sync.event', not routed to browsers; /api/v1/ws in R16). Delivered on
    # the writer thread: a subscriber must not wait on the database or the radio.
    if hasattr(db, 'attach_event_sink'):
        db.attach_event_sink(lambda event: events.publish('sync.event', event))

    # Server-level state that outlives a radio swap (R5). Never re-pointed.
    if server_database is not None:
        server_db = server_database
    elif testing:
        server_db = ServerDatabase(Path(db.db_path).parent / 'server' / 'mc-server.db')
    else:
        server_db = ServerDatabase(config.server_db_path)
        _backfill_radio_registry(server_db.radios, Path(db.db_path).parent)
    app.server_db = server_db

    # R13: the per-instance secret (next to the server DB, never inside a
    # backup) gives SECRET_KEY, the CSRF key and, from R14, the at-rest key.
    keys = InstanceKeys(load_instance_secret(Path(server_db.path).parent / 'instance.key'))
    app.config['SECRET_KEY'] = keys.flask_secret_key
    app.instance_keys = keys
    # R14: stored repeater/MQTT passwords and the upload token are sealed with
    # the instance key; plaintext rows from 2.x are sealed here.
    if hasattr(db, 'attach_secret_box'):
        from app.storage.secretbox import SecretBox
        try:
            db.attach_secret_box(SecretBox(keys.at_rest_key))
        except Exception as e:
            logger.error(f"Encrypting stored passwords failed, carrying on: {e}")
    setup_code_path = (Path(server_db.path).parent if testing
                       else Path(config.MC_CONFIG_DIR)) / 'setup-code.txt'
    auth_service = AuthService(server_db.auth, keys, setup_code_path,
                               env_password='' if testing else config.MC_OWNER_PASSWORD,
                               demo=config.MC_DEMO)
    mode = auth or ('off' if testing else config.MC_AUTH)
    auth_guard = AuthGuard(auth_service, mode=mode, demo=config.MC_DEMO)
    # Before the guard: a page it redirects to /login keeps the app's look.
    from app.web import embed as embed_mode
    embed_mode.install(app)
    from app.web import compress
    compress.install(app)
    auth_guard.install(app, socketio)
    # In front of Socket.IO and Flask: who may hold a thread, and how long.
    gate = Gate(app.wsgi_app, auth_guard, socketio.server)
    auth_guard.sweep_hooks.append(gate.drop_revoked)
    if config.MC_DEMO:
        auth_guard.sweep_hooks.append(auth_service.purge_demo_devices_now_and_then)
    # Expired browser sessions (app sign-on makes them often, revision 8)
    auth_guard.sweep_hooks.append(auth_service.purge_expired_now_and_then)
    auth_service.add_revoke_listener(lambda kind, ident: gate.drop_revoked())
    app.gate = app.wsgi_app = gate
    # Behind a reverse proxy (Nginx Proxy Manager, see docs/https-setup.md) every
    # request arrives from the proxy over plain HTTP, so without this the app sees
    # the proxy's address as the client and thinks the scheme is http. One hop only:
    # the proxy is the single trusted intermediary. Outermost: the gate, Socket.IO
    # and Flask all see the client's address and host.
    if config.MC_TRUST_PROXY:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=0)
        logger.warning("Trusting X-Forwarded-* headers from one proxy hop (MC_TRUST_PROXY=true): "
                       "whoever reaches this port without the proxy can forge them")
    if config.MC_DEMO and config.MC_DEMO_CLIENT_IP_HEADER and not config.MC_TRUST_PROXY:
        from app.auth.guard import parse_proxies
        try:
            nets = parse_proxies(config.MC_DEMO_PROXIES)
        except ValueError as e:
            nets = []
            logger.warning("%s", e)
        if nets:
            logger.info("Demo joins are counted per %s from %s", config.MC_DEMO_CLIENT_IP_HEADER,
                        ', '.join(str(n) for n in nets))
        else:
            logger.warning("MC_DEMO_CLIENT_IP_HEADER is ignored without MC_DEMO_PROXIES")
    app.auth = auth_service
    app.auth_guard = auth_guard
    if auth_guard.enabled:
        auth_service.bootstrap()
    elif not testing:
        logger.warning("MC_AUTH=off: authentication is disabled, anyone who reaches "
                       "this port controls the radio. Use it only behind your own proxy.")

    # One-time seeds: ready-made analyzers, rows like any other entry.
    db.seed_default_analyzers()

    # Observer: MQTT packet capture (starts once the device connects)
    observer_manager = ObserverManager(db, events)
    app.observer_manager = observer_manager

    # Diagnostics: on-demand support capture (idle unless the user starts one)
    diagnostics = DiagnosticsManager(config, db)
    app.diagnostics = diagnostics

    # v2: Initialize and start device manager
    if manager is not None:
        device_manager = manager
    else:
        device_manager = DeviceManager(config, db, events, observer=observer_manager,
                                       diagnostics=diagnostics)
    app.device_manager = device_manager
    observer_manager.device_manager = device_manager
    diagnostics.device_manager = device_manager

    # R16: /api/v1/ws fan-out. The event log reaches app.events; operations
    # and device status the manager's bus (another one in tests).
    from app.services import sync as sync_feed
    from app.web.ws_hub import WsHub
    def _device_notify_prefs(client):
        p = client.principal
        if getattr(p, 'kind', None) != 'token' or app.auth_guard.service is None:
            return None
        return app.auth_guard.service.device_notify(p.device_id)

    ws_hub = WsHub(render=sync_feed.render, visible_to=sync_feed.visible_to,
                   operations=getattr(device_manager, 'operations', None),
                   notify_prefs=_device_notify_prefs)
    ws_hub.attach(events, getattr(device_manager, 'events', None))
    # After the bridge (wired above) and the hub: delivery is in subscription
    # order, so the Socket.IO new_message goes out before its notify frame.
    notifications.attach(events, getattr(device_manager, 'events', None))
    # R6: loaded here, off the radio loop, before any message can need it
    notifications.prime()
    app.ws_hub = ws_hub
    from app.api.v1.ws import SERVER_OPTIONS
    app.config['SOCK_SERVER_OPTIONS'] = dict(SERVER_OPTIONS)

    if testing:
        return app

    observer_manager.start_advert_scheduler()
    auth_guard.start_sweeper()

    # Pick the database file that belongs to the connected radio before the
    # connect sequence writes anything (device row, channels) into it.
    def _on_device_identity(public_key):
        try:
            return _migrate_db_to_pubkey(db, public_key, registry=server_db.radios)
        finally:
            # The file may have changed, also when the switch failed after
            # re-pointing it: reload off the loop
            notifications.invalidate()
    device_manager.on_device_identity = _on_device_identity

    # Start device connection in background (non-blocking)
    device_manager.start()
    # Room servers (R18): periodic re-login of auto-login rooms
    rooms = getattr(device_manager, 'rooms', None)
    if rooms is not None:
        rooms.start_periodic(config.MC_ROOM_RELOGIN_HOURS)

    _start_device_name_watch(notifications)

    # Start background scheduler (contact cleanup, message retention, backup).
    # init_*_schedule and the jobs themselves call api.get_*_settings(), which
    # touches current_app.db — so the scheduler module needs an app reference
    # to push app_context, and the init paths must run inside a context too.
    from app.archiver.manager import (
        start_scheduler,
        init_retention_schedule,
        set_flask_app as _archiver_set_app,
    )
    _archiver_set_app(app)
    with app.app_context():
        start_scheduler()
        init_retention_schedule(db=db)

    logger.info(f"mc-webui v2 started — transport: {config.transport_type}")
    logger.info(f"Database: {db.db_path}")

    return app


def _embed_template_vars() -> dict:
    from app.web import embed as embed_mode
    return embed_mode.template_vars()


def _template_is_owner() -> bool:
    p = current_principal()
    return p is None or p.is_owner


def _auth_template_vars(app) -> dict:
    guard = app.extensions.get('mc_auth')
    if guard is None:
        return {'auth_mode': 'off', 'auth_role': 'owner', 'csrf_token': '',
                'viewer_can_send': True}
    p = current_principal()
    return {
        'auth_mode': guard.mode,
        'auth_role': p.role if p else 'none',
        'csrf_token': guard.csrf_for_request(),
        'viewer_can_send': guard.viewer_can_send() if guard.enabled else True,
    }


def _log_retired_settings():
    if config.MC_DEMO:
        logger.info("Demo mode ON: anonymous visitors are viewers (read, and send "
                    "messages); the owner signs in with the password")
    for name in ('MC_DEMO_UNLOCK_CODE', 'MC_DEMO_TRUSTED_NETS'):
        if getattr(config, name, ''):
            logger.warning("%s is retired in 3.0 and ignored: the owner signs in with the "
                           "password instead (docs/demo-mode.md)", name)


def _start_device_name_watch(notifications):
    """Once the device connects: runtime name, DB rename, device row."""
    # Update runtime config when the device connects
    def _wait_for_device_name():
        """Wait for device manager to connect and update runtime config."""
        for _ in range(60):  # wait up to 60 seconds
            time.sleep(1)
            if device_manager.is_connected:
                dev_name = device_manager.device_name
                runtime_config.set_device_name(dev_name, "device")
                logger.info(f"Device name resolved: {dev_name}")

                pubkey = ''
                if device_manager.self_info:
                    pubkey = device_manager.self_info.get('public_key', '')

                # Rename DB to pubkey-based name (e.g. mc-webui.db -> mc_9cebbd27.db).
                # DeviceManager already did this at connect; repeated here in case
                # that attempt failed. It must come before the device row is
                # written: the check for a swapped radio reads that row.
                if pubkey:
                    _migrate_db_to_pubkey(db, pubkey, registry=server_db.radios)
                    notifications.invalidate()   # reload off the loop

                # Ensure device info is stored in current DB
                if device_manager.self_info:
                    db.set_device_info(
                        public_key=pubkey,
                        name=dev_name,
                        self_info=json.dumps(device_manager.self_info, default=str)
                    )

                return
        logger.warning("Timeout waiting for device connection")

    threading.Thread(target=_wait_for_device_name, daemon=True).start()


# ============================================================
# WebSocket handlers for Chat (real-time message push)
# ============================================================

def _socket_auth(namespace: str, auth) -> None:
    """R13: every namespace authenticates at connect (Socket.IO requests never
    reach Flask's before_request). Raises to refuse with a reason the client
    sees in its connect_error handler."""
    from flask import current_app
    from socketio.exceptions import ConnectionRefusedError
    guard = current_app.extensions.get('mc_auth')
    if guard is None:
        return
    # How many connections may be open is counted where they take a thread
    # (app/web/gate.py), not per namespace.
    ok, reason = guard.socket_connect(namespace, auth, flask_request.sid)
    if not ok:
        if reason == 'bad_origin':
            logger.warning("Refused %s socket connection from Origin %s (Host %s): set "
                           "MC_PUBLIC_URL to the address browsers use if this is your own page",
                           namespace, (flask_request.headers.get('Origin') or '')[:100],
                           flask_request.host)
        else:
            logger.info("Refused %s socket connection: %s", namespace, reason)
        raise ConnectionRefusedError(reason)


def _socket_gone() -> None:
    from flask import current_app
    guard = current_app.extensions.get('mc_auth')
    if guard is not None:
        guard.socket_disconnect(flask_request.sid)


def _socket_is_owner() -> bool:
    from flask import current_app
    guard = current_app.extensions.get('mc_auth')
    if guard is None:
        return True
    p = guard.socket_principal(flask_request.sid)
    return p is not None and p.is_owner


@socketio.on('connect', namespace='/chat')
def handle_chat_connect(auth=None):
    """Handle chat WebSocket connection — required for /chat namespace to accept clients."""
    _socket_auth('/chat', auth)
    logger.info("Chat WebSocket client connected")
    # DMs from non-chat contacts are pushed to this room only, so a viewer's
    # (demo visitor's) socket never receives a repeater's CLI reply. Decided at
    # the handshake; logging in reloads the page, which reconnects.
    from flask import current_app
    from app.web.socketio_bridge import OWNER_ROOM
    guard = current_app.extensions.get('mc_auth')
    principal = guard.socket_principal(flask_request.sid) if guard is not None else None
    if guard is None or (principal is not None and principal.is_owner):
        join_room(OWNER_ROOM)


@socketio.on('disconnect', namespace='/chat')
def handle_chat_disconnect():
    _socket_gone()
    logger.debug("Chat WebSocket client disconnected")


# ============================================================
# WebSocket handlers for Console
# ============================================================

@socketio.on('connect', namespace='/console')
def handle_console_connect(auth=None):
    """Handle console WebSocket connection (owner only)"""
    _socket_auth('/console', auth)
    logger.info("Console WebSocket client connected")


@socketio.on('disconnect', namespace='/console')
def handle_console_disconnect():
    """Handle console WebSocket disconnection"""
    _socket_gone()
    logger.info("Console WebSocket client disconnected")


@socketio.on('send_command', namespace='/console')
def handle_send_command(data):
    """Handle command from console client — route through DeviceManager."""
    command = data.get('command', '').strip()
    sid = flask_request.sid

    if not command:
        emit('command_response', {'success': False, 'error': 'Empty command'})
        return

    # Owner only (R13): the console reaches `set`, `reboot`, `cli` and every
    # other thing a viewer must not do; the connect check already refused
    # viewers, this re-checks per command (the role may change meanwhile).
    if not _socket_is_owner():
        emit('command_response', {'success': False, 'command': command, 'error': 'forbidden'})
        return

    # Redacted: `login <name> <password>` and friends would otherwise put the
    # password in the log ring, the /logs stream and any diagnostics capture.
    logger.info(f"Console command received: {redact_command(command)}")

    def execute_and_respond():
        try:
            try:
                args = shlex.split(command)
            except ValueError:
                args = command.split()

            if not args:
                socketio.emit('command_response', {
                    'success': False, 'command': command, 'error': 'Empty command'
                }, room=sid, namespace='/console')
                return

            output = _execute_console_command(args)

            socketio.emit('command_response', {
                'success': True,
                'command': command,
                'output': output or '(no output)'
            }, room=sid, namespace='/console')

        except Exception as e:
            logger.error(f"Console command error: {e}")
            socketio.emit('command_response', {
                'success': False,
                'command': command,
                'error': str(e)
            }, room=sid, namespace='/console')

    socketio.start_background_task(execute_and_respond)


# ============================================================
# WebSocket handlers for System Log viewer
# ============================================================

@socketio.on('connect', namespace='/logs')
def handle_logs_connect(auth=None):
    """Handle log viewer WebSocket connection (owner only)."""
    # The server log carries device internals, addresses and message text:
    # owners only, checked at the handshake (the HTTP guard never sees it).
    _socket_auth('/logs', auth)
    logger.debug("Log viewer WebSocket client connected")


@socketio.on('disconnect', namespace='/logs')
def handle_logs_disconnect():
    _socket_gone()
    logger.debug("Log viewer WebSocket client disconnected")


def _parse_time_arg(value: str) -> int:
    """Parse time argument with optional suffix: s (seconds), m (minutes, default), h (hours)."""
    value = value.strip().lower()
    if value.endswith('s'):
        return int(value[:-1])
    elif value.endswith('h'):
        return int(value[:-1]) * 3600
    elif value.endswith('m'):
        return int(value[:-1]) * 60
    else:
        return int(value) * 60  # default: minutes


def _fmt_epoch(timestamp: int) -> str:
    """Render a unix timestamp in both host-local and UTC form.

    Clocks here get read in three places and each used to print a bare wall
    time with no zone: the browser rendered the browser's zone, this console
    rendered the container's, and the repeater firmware prints UTC. Same
    instant, three different numbers, nothing on screen to tell them apart.
    Spell out both so a console reading can be compared against a repeater's
    own `clock` reply without doing arithmetic first.
    """
    import datetime as _dt
    utc = _dt.datetime.fromtimestamp(timestamp, _dt.timezone.utc)
    local = utc.astimezone()
    # %Z is an abbreviation ('CEST') under glibc but a localised long name
    # ('Srodkowoeuropejski czas letni') on Windows, and the UI is English
    # only — fall back to the numeric offset whenever it isn't a short
    # ASCII abbreviation.
    zone = local.strftime('%Z')
    if not (zone.isascii() and zone.isalpha() and len(zone) <= 5):
        off = local.strftime('%z')
        zone = f'UTC{off[:3]}:{off[3:]}' if off else 'UTC'
    return (f"{local.strftime('%Y-%m-%d %H:%M:%S')} {zone} / "
            f"{utc.strftime('%H:%M:%S')} UTC")


def _execute_console_command(args: list) -> str:
    """
    Execute a console command via DeviceManager.
    Maps meshcli-style text commands to DeviceManager methods.
    Simplified router — full ConsoleRouter planned for Phase 2.
    """
    cmd = args[0].lower()

    if not device_manager or not device_manager.is_connected:
        return "Error: Device not connected"

    if cmd == 'infos':
        info = device_manager.get_device_info()
        if info:
            lines = [f"  {k}: {v}" for k, v in info.items()]
            return "Device Info:\n" + "\n".join(lines)
        return "No device info available"

    elif cmd == 'contacts':
        # Show device-only contacts with path info (like meshcore-cli)
        type_names = {0: 'NONE', 1: 'COM', 2: 'REP', 3: 'ROOM', 4: 'SENS'}
        if not device_manager.mc or not device_manager.mc.contacts:
            return "No contacts on device"
        try:
            device_manager.execute(device_manager.mc.ensure_contacts(follow=True))
        except Exception:
            pass  # use whatever is in memory
        lines = []
        for pk, c in device_manager.mc.contacts.items():
            name = c.get('adv_name', c.get('name', '?'))
            typ = type_names.get(c.get('type', 1), '?')
            pk_short = pk[:12]
            opl = c.get('out_path_len', -1)
            if opl > 0:
                # meshcore lib 2.x: out_path_len holds hop count; mode is in out_path_hash_mode
                hop_count = opl
                hash_mode = c.get('out_path_hash_mode', 0)
                hash_size = max(1, hash_mode + 1) if hash_mode >= 0 else 1
                chunk = hash_size * 2
                raw = c.get('out_path', '')
                meaningful = raw[:hop_count * chunk]
                hops = [meaningful[i:i+chunk].upper() for i in range(0, len(meaningful), chunk)]
                path_str = ','.join(hops) if hops else f'len:{opl}'
            elif opl == 0:
                path_str = 'Direct'
            else:
                path_str = 'Flood'
            lines.append(f"  {name:30} {typ:4}  {pk_short}  {path_str}")
        return f"Contacts ({len(lines)}) on device:\n" + "\n".join(lines)

    elif cmd == 'contacts_all':
        # Show all known contacts (device + cached from DB)
        contacts = device_manager.get_contacts_from_device()
        if not contacts:
            return "No contacts"
        lines = []
        for c in contacts:
            name = c.get('name', '?')
            pk = c.get('public_key', '')[:12]
            source = c.get('source', '')
            lines.append(f"  {name} ({pk}...) [{source}]")
        return f"All contacts ({len(contacts)}):\n" + "\n".join(lines)

    elif cmd == 'bat':
        bat = device_manager.get_battery()
        if bat:
            return f"Battery: {bat}"
        return "Battery info unavailable"

    elif cmd in ('advert', 'floodadv'):
        result = device_manager.send_advert(flood=(cmd == 'floodadv'))
        return result.get('message', result.get('error', 'Unknown'))

    elif cmd == 'chan' and len(args) >= 3:
        try:
            ch_idx = int(args[1])
            text = ' '.join(args[2:])
            result = device_manager.send_channel_message(ch_idx, text)
            return result.get('message', result.get('error', 'Unknown'))
        except (ValueError, IndexError):
            return "Usage: chan <channel_idx> <message>"

    elif cmd == 'msg' and len(args) >= 3:
        recipient = args[1]
        text = ' '.join(args[2:])
        contact = device_manager.mc.get_contact_by_name(recipient)
        if contact:
            pubkey = contact.get('public_key', recipient)
        else:
            pubkey = recipient
        result = device_manager.send_dm(pubkey, text)
        return result.get('message', result.get('error', 'Unknown'))

    elif cmd == 'status':
        connected = device_manager.is_connected
        info = device_manager.get_device_info()
        name = info.get('name', info.get('adv_name', 'Unknown')) if info else 'Unknown'
        bat = device_manager.get_battery()
        # get_bat reports the battery as 'level' in millivolts
        level = bat.get('level') if isinstance(bat, dict) else None
        bat_str = f"{level / 1000:.2f}V" if isinstance(level, (int, float)) else 'N/A'
        contacts_count = len(device_manager.db.get_contacts()) if device_manager.db else 0
        return (
            f"Device Status:\n"
            f"  Connected: {connected}\n"
            f"  Name: {name}\n"
            f"  Battery: {bat_str}\n"
            f"  Contacts: {contacts_count}"
        )

    elif cmd == 'channels':
        lines = []
        for i in range(device_manager._max_channels):
            ch = device_manager.get_channel_info(i)
            if ch and ch.get('name'):
                lines.append(f"  [{i}] {ch['name']}")
        if not lines:
            return "No channels configured"
        return f"Channels ({len(lines)}):\n" + "\n".join(lines)

    elif cmd == 'stats':
        stats = device_manager.get_device_stats()
        if not stats:
            return "No statistics available"
        lines = ["Device Statistics:"]
        if 'core' in stats:
            core = stats['core']
            uptime_s = core.get('uptime_secs', 0)
            days, rem = divmod(uptime_s, 86400)
            hours, rem = divmod(rem, 3600)
            mins = rem // 60
            lines.append(f"  Uptime: {int(days)}d {int(hours)}h {int(mins)}m")
            lines.append(f"  Battery: {core.get('battery_mv', '?')} mV")
            lines.append(f"  Queue: {core.get('queue_len', 0)}")
            lines.append(f"  Errors: {core.get('errors', 0)}")
        if 'radio' in stats:
            radio = stats['radio']
            lines.append(f"  Noise floor: {radio.get('noise_floor', '?')} dBm")
            lines.append(f"  Last RSSI: {radio.get('last_rssi', '?')} dBm")
            lines.append(f"  Last SNR: {radio.get('last_snr', '?')} dB")
            tx_s = radio.get('tx_air_secs', 0)
            rx_s = radio.get('rx_air_secs', 0)
            lines.append(f"  TX air time: {tx_s / 60:.1f} min")
            lines.append(f"  RX air time: {rx_s / 60:.1f} min")
        if 'packets' in stats:
            pkts = stats['packets']
            lines.append(f"  Packets TX: {pkts.get('sent', 0)} (flood: {pkts.get('flood_tx', 0)}, direct: {pkts.get('direct_tx', 0)})")
            lines.append(f"  Packets RX: {pkts.get('recv', 0)} (flood: {pkts.get('flood_rx', 0)}, direct: {pkts.get('direct_rx', 0)})")
        return "\n".join(lines)

    elif cmd == 'telemetry' and len(args) >= 2:
        contact_name = ' '.join(args[1:])
        result = device_manager.request_telemetry(contact_name)
        if not result:
            return "Telemetry unavailable"
        if 'error' in result:
            return f"Error: {result['error']}"
        lines = [f"Telemetry: {contact_name}"]
        for k, v in result.items():
            lines.append(f"  {k}: {v}")
        return "\n".join(lines)

    elif cmd == 'neighbors' and len(args) >= 2:
        contact_name = ' '.join(args[1:])
        result = device_manager.request_neighbors(contact_name)
        if not result:
            return "Neighbors unavailable"
        if 'error' in result:
            return f"Error: {result['error']}"
        if isinstance(result, list):
            lines = [f"Neighbors of {contact_name} ({len(result)}):"]
            for n in result:
                name = n.get('name', n.get('public_key', '?')[:8])
                snr = n.get('snr', '?')
                lines.append(f"  {name} (SNR: {snr})")
            return "\n".join(lines)
        lines = [f"Neighbors: {contact_name}"]
        for k, v in result.items():
            lines.append(f"  {k}: {v}")
        return "\n".join(lines)

    elif cmd == 'ping' and len(args) >= 2:
        target = ' '.join(args[1:])
        result = device_manager.ping(target)
        if result.get('success'):
            d = result['data']
            there = '?' if d.get('snr_there') is None else f"{d['snr_there']:.2f}"
            back = '?' if d.get('snr_back') is None else f"{d['snr_back']:.2f}"
            return (f"Ping {d.get('name') or d['target'][:12]} [{d['hash']}]: "
                    f"SNR there {there} dB, back {back} dB, {d['rtt_ms']} ms")
        return f"Error: {result.get('error')}"

    elif cmd == 'ping':
        return ("Usage: ping <name|key>\n"
                "  One-hop trace to a direct neighbour (repeaters, rooms, sensors)")

    elif cmd == 'trace' and len(args) >= 2:
        path = args[1]
        result = device_manager.send_trace(path)
        if result.get('success'):
            data = result['data']
            # Format like meshcore-cli: snr > [hash]snr > [hash]snr
            # Each element has snr + optional hash pointing to next hop
            output = ""
            for t in data.get('path', []):
                output += f"{t['snr']:.2f}"
                if 'hash' in t:
                    output += f" > [{t['hash']}]"
            return output if output else "(empty trace)"
        return f"Error: {result.get('error')}"

    elif cmd == 'trace':
        return "Usage: trace <path>\n  Path: comma-separated hex hashes (e.g. 5e,d1,e7)"

    # ── Repeater commands ────────────────────────────────────────

    elif cmd == 'login' and len(args) >= 3:
        name = args[1]
        password = ' '.join(args[2:])
        result = device_manager.repeater_login(name, password)
        if result.get('success'):
            role = 'admin' if result.get('is_admin') else 'guest'
            return f"Logged into {result.get('name') or name} as {role}"
        return f"Error: {result.get('error')}"

    elif cmd == 'login':
        return "Usage: login <name> <password>"

    elif cmd == 'logout' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.repeater_logout(name)
        if result.get('success'):
            return result.get('message', 'OK')
        return f"Error: {result.get('error')}"

    elif cmd == 'cmd' and len(args) >= 3:
        name = args[1]
        remote_cmd = ' '.join(args[2:])
        result = device_manager.repeater_cmd(name, remote_cmd)
        if result.get('success'):
            return result.get('message', 'OK')
        return f"Error: {result.get('error')}"

    elif cmd == 'cmd':
        return "Usage: cmd <name> <command>"

    elif cmd == 'req_status' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.repeater_req_status(name)
        if result.get('success'):
            data = result['data']
            lines = [f"Status of {name}:"]
            for k, v in data.items():
                lines.append(f"  {k}: {v}")
            return "\n".join(lines)
        return f"Error: {result.get('error')}"

    elif cmd == 'req_regions' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.repeater_req_regions(name)
        if result.get('success'):
            data = result['data']
            return f"{name} repeats {data}"
        return f"Error: {result.get('error')}"

    elif cmd == 'req_owner' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.repeater_req_owner(name)
        if result.get('success'):
            data = result['data']
            owner = data.get('owner', '')
            if owner:
                return f"{data.get('name', name)} is owned by {owner}"
            return f"{data.get('name', name)} has no owner set"
        return f"Error: {result.get('error')}"

    elif cmd == 'req_acl' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.repeater_req_acl(name)
        if result.get('success'):
            data = result['data']
            lines = [f"ACL of {name}:"]
            if isinstance(data, dict):
                for k, v in data.items():
                    lines.append(f"  {k}: {v}")
            else:
                lines.append(f"  {data}")
            return "\n".join(lines)
        return f"Error: {result.get('error')}"

    elif cmd == 'req_clock' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.repeater_req_clock(name)
        if result.get('success'):
            data = result['data']
            hex_data = data.get('data', '')
            timestamp = int.from_bytes(bytes.fromhex(hex_data[0:8]), byteorder="little", signed=False)
            return f"Clock of {name}: {_fmt_epoch(timestamp)} ({timestamp})"
        return f"Error: {result.get('error')}"

    elif cmd == 'req_neighbours' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.repeater_req_neighbours(name)
        if result.get('success'):
            data = result['data']
            total = data.get('neighbours_count', 0)
            got = data.get('results_count', 0)
            lines = [f"Got {got} neighbours out of {total} from {name}:"]
            for n in data.get('neighbours', []):
                pubkey = n.get('pubkey', '')
                ct_name = device_manager.resolve_contact_name(pubkey)
                if ct_name:
                    label = f"[{pubkey[0:8]}] {ct_name}"
                else:
                    label = f"[{pubkey}]"

                t_s = n.get('secs_ago', 0)
                if t_s >= 86400:
                    time_ago = f"{int(t_s / 86400)}d ago ({t_s}s)"
                elif t_s >= 3600:
                    time_ago = f"{int(t_s / 3600)}h ago ({t_s}s)"
                elif t_s >= 60:
                    time_ago = f"{int(t_s / 60)}m ago ({t_s}s)"
                else:
                    time_ago = f"{t_s}s"

                snr = n.get('snr', 0)
                lines.append(f" {label:30s} {time_ago}, {snr}dB SNR")
            return "\n".join(lines)
        return f"Error: {result.get('error')}"

    elif cmd == 'req_mma' and len(args) >= 4:
        name = args[1]
        try:
            from_secs = _parse_time_arg(args[2])
            to_secs = _parse_time_arg(args[3])
        except ValueError as e:
            return f"Error: {e}"
        result = device_manager.repeater_req_mma(name, from_secs, to_secs)
        if result.get('success'):
            data = result['data']
            lines = [f"MMA of {name} ({args[2]} → {args[3]}):"]
            for k, v in data.items():
                lines.append(f"  {k}: {v}")
            return "\n".join(lines)
        return f"Error: {result.get('error')}"

    elif cmd == 'req_mma':
        return "Usage: req_mma <name> <from_time> <to_time>\n  Time format: number with optional suffix s/m/h (default: minutes)"

    # ── Contact management commands ──────────────────────────────

    elif cmd == 'contact_info' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.contact_info(name)
        if result.get('success'):
            data = result['data']
            lines = [f"Contact: {data.get('adv_name', data.get('name', name))}"]
            for k, v in sorted(data.items()):
                if isinstance(v, bytes):
                    v = v.hex()
                lines.append(f"  {k}: {v}")
            return "\n".join(lines)
        return f"Error: {result.get('error')}"

    elif cmd == 'path' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.contact_path(name)
        if result.get('success'):
            data = result['data']
            opl = data.get('out_path_len', -1)
            raw = data.get('out_path', '')
            hash_mode = data.get('out_path_hash_mode', 0)
            if opl > 0:
                hop_count = opl
                hash_size = max(1, hash_mode + 1) if hash_mode >= 0 else 1
                chunk = hash_size * 2
                meaningful = raw[:hop_count * chunk]
                hops = [meaningful[i:i+chunk].upper() for i in range(0, len(meaningful), chunk)]
                path_str = ','.join(hops) if hops else f'len:{opl}'
                return f"Path to {name}: {path_str} ({hop_count} hops, {hash_size}B)"
            elif opl == 0:
                return f"Path to {name}: Direct"
            else:
                return f"Path to {name}: Flood (no path)"
        return f"Error: {result.get('error')}"

    elif cmd == 'disc_path' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.discover_path(name)
        if result.get('success'):
            data = result['data']
            lines = [f"Discovered path to {name}:"]
            for k, v in data.items():
                lines.append(f"  {k}: {v}")
            return "\n".join(lines)
        return f"Error: {result.get('error')}"

    elif cmd == 'reset_path' and len(args) >= 2:
        name = ' '.join(args[1:])
        contact, error = device_manager.find_contact(name)
        if error:
            return f"Error: {error}"
        result = device_manager.reset_path(contact.get('public_key', name))
        if result.get('success'):
            return f"Path reset for {contact.get('adv_name', name)}"
        return f"Error: {result.get('error')}"

    elif cmd == 'change_path' and len(args) >= 3:
        name = args[1]
        # Recombine remaining args so space-separated input ("d1 90 05 54") works
        raw = ' '.join(args[2:]).strip()
        # Special keyword: 'direct' sets the path to Direct (0 hops, empty path)
        if raw.lower() == 'direct':
            result = device_manager.change_path(name, '', hash_size=1)
            if result.get('success'):
                return result.get('message', 'OK')
            return f"Error: {result.get('error')}"
        # Split on commas, whitespace, or arrow separators. Each chunk = one hop.
        norm = raw.replace('→', ' ').replace('->', ' ')
        chunks = [c for c in re.split(r'[,\s]+', norm) if c]
        if len(chunks) >= 2:
            first_len = len(chunks[0])
            if first_len not in (2, 4, 6):
                return "Error: hop must be 1, 2, or 3 bytes (2/4/6 hex chars)"
            if any(len(c) != first_len for c in chunks):
                return "Error: all hops must have the same length"
            hash_size = first_len // 2
            path_hex = ''.join(chunks)
        elif len(chunks) == 1:
            # Single chunk: continuous hex, assume 1-byte hops
            path_hex = chunks[0]
            hash_size = 1
        else:
            return "Error: empty path"
        try:
            bytes.fromhex(path_hex)
        except ValueError:
            return f"Error: invalid hex in path: {raw}"
        if not path_hex or len(path_hex) % (hash_size * 2) != 0:
            return f"Error: path length not aligned to {hash_size}-byte hops"
        result = device_manager.change_path(name, path_hex, hash_size=hash_size)
        if result.get('success'):
            return result.get('message', 'OK')
        return f"Error: {result.get('error')}"

    elif cmd == 'change_path':
        return ("Usage: change_path <name> <hops|direct>\n"
                "  hops: comma-separated hex, e.g. d1,90,05,54  (1-byte hops)\n"
                "                                  5e34,d1ac     (2-byte hops)\n"
                "                                  5e346e,d1ac2c (3-byte hops)\n"
                "  direct: set path to Direct (0 hops)\n"
                "  Spaces or continuous hex also accepted.\n"
                "  (Use reset_path to set the path to Flood.)")

    elif cmd == 'advert_path' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.advert_path(name)
        if result.get('success'):
            data = result['data']
            lines = [f"Advert path to {name}:"]
            for k, v in data.items():
                lines.append(f"  {k}: {v}")
            return "\n".join(lines)
        return f"Error: {result.get('error')}"

    elif cmd == 'share_contact' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.share_contact(name)
        if result.get('success'):
            return result.get('message', 'OK')
        return f"Error: {result.get('error')}"

    elif cmd == 'export_contact' and len(args) >= 2:
        name = ' '.join(args[1:])
        result = device_manager.export_contact(name)
        if result.get('success'):
            uri = result['data'].get('uri', '')
            return f"URI: {uri}"
        return f"Error: {result.get('error')}"

    elif cmd == 'import_contact' and len(args) >= 2:
        uri = args[1]
        result = device_manager.import_contact_uri(uri)
        if result.get('success'):
            return result.get('message', 'OK')
        return f"Error: {result.get('error')}"

    elif cmd == 'remove_contact' and len(args) >= 2:
        name = ' '.join(args[1:])
        contact, error = device_manager.find_contact(name)
        if error:
            return f"Error: {error}"
        result = device_manager.delete_contact(contact.get('public_key', name))
        if result.get('success'):
            return f"Contact removed: {contact.get('adv_name', name)}"
        return f"Error: {result.get('error')}"

    elif cmd == 'change_flags' and len(args) == 2:
        contact, error = device_manager.find_contact(args[1])
        if error:
            return f"Error: {error}"
        flags = int(contact.get('flags') or 0)
        return (f"{contact.get('adv_name', args[1])}: flags {flags} (0x{flags:02x}) — "
                f"{describe_contact_flags(flags)}")

    elif cmd == 'change_flags' and len(args) >= 3:
        name = args[1]
        try:
            flags = int(args[2], 0)
        except ValueError:
            return "Error: flags must be an integer (decimal or 0x..)"
        result = device_manager.change_contact_flags(name, flags)
        if not result.get('success'):
            return f"Error: {result.get('error')}"
        old = result.get('old_flags', 0)
        lines = [
            result.get('message', 'OK'),
            f"  was: {old} (0x{old:02x}) — {describe_contact_flags(old)}",
            f"  now: {flags} (0x{flags:02x}) — {describe_contact_flags(flags)}",
        ]
        if flags & CONTACT_FLAG_REMOTE_CLI and not old & CONTACT_FLAG_REMOTE_CLI:
            lines.append("WARNING: this contact can now run ANY CLI command on your node over "
                         "the mesh (reboot, radio settings, Wi-Fi password), and you will not "
                         "see those commands.")
        elif old & CONTACT_FLAG_REMOTE_CLI and not flags & CONTACT_FLAG_REMOTE_CLI:
            lines.append("Remote CLI permission revoked.")
        return "\n".join(lines)

    elif cmd == 'change_flags':
        bits = "\n".join(f"  {bit:<3} (0x{bit:02x}) {name}" for bit, name in CONTACT_FLAG_BITS)
        return (
            "Usage:\n"
            "  change_flags <name>          — show the contact's flags\n"
            "  change_flags <name> <flags>  — replace the whole flags byte (decimal or 0x..)\n\n"
            f"Bits (add them up):\n{bits}\n\n"
            "Remote CLI (16) lets the contact run ANY command on your node over the mesh\n"
            "(firmware 1.18+). The new value replaces every bit, so read the current one\n"
            "first: e.g. 19 -> 3 revokes remote CLI and keeps favourite + base telemetry."
        )

    elif cmd == 'cli' and len(args) >= 2:
        result = device_manager.run_device_cli(' '.join(args[1:]))
        if not result.get('success'):
            return f"Error: {result.get('error')}"
        return result.get('reply') or result.get('message') or 'OK'

    elif cmd == 'cli':
        return (
            "Usage: cli <command> — run a command on the companion's own CLI\n"
            "(companion firmware 1.18+). Examples:\n"
            "  cli get radio            cli get cad\n"
            "  cli set txdelay 0.5      cli get tz.offset\n"
            "  cli get wifi.status      (Wi-Fi builds only)\n"
            "'poweroff' is refused; 'reboot' and 'set name' run the regular commands."
        )

    elif cmd == 'pending_contacts':
        result = device_manager.get_pending_contacts()
        if not result:
            return "No pending contacts"
        lines = [f"Pending contacts ({len(result)}):"]
        for c in result:
            name = c.get('adv_name', c.get('name', '?'))
            pk = c.get('public_key', '')[:12]
            lines.append(f"  {name} ({pk}...)")
        return "\n".join(lines)

    elif cmd == 'add_pending' and len(args) >= 2:
        key_or_name = ' '.join(args[1:])
        # Try to find in pending contacts
        pending = device_manager.get_pending_contacts()
        target = None
        for c in (pending or []):
            if c.get('public_key', '').startswith(key_or_name) or c.get('adv_name', '') == key_or_name:
                target = c
                break
        if not target:
            return f"Error: Not found in pending: {key_or_name}"
        result = device_manager.approve_contact(target['public_key'])
        if result.get('success'):
            return f"Contact added: {target.get('adv_name', key_or_name)}"
        return f"Error: {result.get('error')}"

    elif cmd == 'flush_pending':
        result = device_manager.clear_pending_contacts()
        if result.get('success'):
            return result.get('message', 'Pending contacts flushed')
        return f"Error: {result.get('error')}"

    elif cmd == 'manual_add' and len(args) >= 2:
        # Two variants:
        #   manual_add meshcore://contact/add?name=...&public_key=...&type=...
        #   manual_add <public_key> <type> <name with spaces>
        arg1 = args[1]
        parsed = parse_meshcore_uri(arg1)
        if parsed:
            result = device_manager.add_contact_manual(parsed['name'], parsed['public_key'], parsed['type'])
        elif len(args) >= 4:
            public_key = args[1]
            try:
                contact_type = int(args[2])
            except ValueError:
                return "Error: type must be integer (1=COM, 2=REP, 3=ROOM, 4=SENS)"
            name = ' '.join(args[3:])
            result = device_manager.add_contact_manual(name, public_key, contact_type)
        else:
            return (
                "Usage:\n"
                "  manual_add <URI>\n"
                "  manual_add <public_key> <type> <name>\n\n"
                "URI format: meshcore://contact/add?name=...&public_key=...&type=...\n"
                "Types: 1=COM, 2=REP, 3=ROOM, 4=SENS"
            )
        if result.get('success'):
            return result.get('message', 'Contact added')
        return f"Error: {result.get('error')}"

    elif cmd == 'manual_add':
        return (
            "Usage:\n"
            "  manual_add <URI>\n"
            "  manual_add <public_key> <type> <name>\n\n"
            "URI format: meshcore://contact/add?name=...&public_key=...&type=...\n"
            "Types: 1=COM, 2=REP, 3=ROOM, 4=SENS"
        )

    # ── Device management commands ───────────────────────────────

    elif cmd == 'get' and len(args) >= 2:
        param = args[1]
        result = device_manager.get_param(param)
        if result.get('help') == 'get':
            return (
                "Get parameters from device:\n"
                "  name             — node name\n"
                "  tx               — TX power\n"
                "  coords           — adv coordinates (lat, lon)\n"
                "  lat              — latitude\n"
                "  lon              — longitude\n"
                "  bat              — battery level in mV\n"
                "  radio            — radio parameters (freq, bw, sf, cr)\n"
                "  stats            — device status/statistics\n"
                "  custom           — all custom variables (JSON)\n"
                "  advert_loc_policy — location in adverts (0=none/1=share/2=prefs)\n"
                "  path_hash_mode   — path hash mode (0/1/2)"
            )
        if result.get('success'):
            data = result.get('data', {})
            lines = []
            for k, v in data.items():
                if isinstance(v, dict):
                    lines.append(f"  {k}:")
                    for k2, v2 in v.items():
                        lines.append(f"    {k2}: {v2}")
                else:
                    lines.append(f"  {k}: {v}")
            return "\n".join(lines) if lines else "OK"
        return f"Error: {result.get('error')}"

    elif cmd == 'get':
        return "Usage: get <param>\n  Type 'get help' for available params"

    elif cmd == 'set' and len(args) >= 3:
        param = args[1]
        value = ' '.join(args[2:])
        result = device_manager.set_param(param, value)
        if result.get('success'):
            if 'data' in result:
                data = result['data']
                lines = []
                for k, v in data.items():
                    lines.append(f"  {k}: {v}")
                return "\n".join(lines)
            return result.get('message', 'OK')
        return f"Error: {result.get('error')}"

    elif cmd == 'set' and len(args) == 2 and args[1] == 'help':
        result = device_manager.set_param('help', '')
        return (
            "Set device parameters:\n"
            " Device:\n"
            "  name <name>                    — node name\n"
            "  tx <dbm>                       — TX power\n"
            "  coords <lat>,<lon>             — coordinates\n"
            "  lat <lat>                      — latitude\n"
            "  lon <lon>                      — longitude\n"
            "  pin <pin>                      — BLE pin\n"
            "  radio <freq,bw,sf,cr>          — radio params\n"
            "  multi_acks <on/off>            — multi-acks feature\n"
            "  manual_add_contacts <on/off>   — manual contact approval\n"
            "  telemetry_mode_base <0-2>      — basic telemetry (0=off/1=selected/2=all)\n"
            "  telemetry_mode_loc <0-2>       — location telemetry (0=off/1=selected/2=all)\n"
            "  telemetry_mode_env <0-2>       — environment telemetry (0=off/1=selected/2=all)\n"
            "  advert_loc_policy <0-2>        — location in adverts (0=none/1=share/2=prefs)\n"
            "  path_hash_mode <0-2>           — path hash mode (0/1/2)\n"
            "  <custom_var> <value>           — set custom variable"
        )

    elif cmd == 'set':
        return "Usage: set <param> <value>\n  Type 'set help' for available params"

    elif cmd == 'clock':
        if len(args) >= 2 and args[1] == 'sync':
            import time as _time
            epoch = int(_time.time())
            result = device_manager.set_clock(epoch)
            if result.get('success'):
                return f"Clock synced to {_fmt_epoch(epoch)} ({epoch})"
            return f"Error: {result.get('error')}"
        result = device_manager.get_clock()
        if result.get('success'):
            data = result['data']
            timestamp = data.get('time', 0)
            return f"Current time: {_fmt_epoch(timestamp)} ({timestamp})"
        return f"Error: {result.get('error')}"

    elif cmd == 'time' and len(args) >= 2:
        try:
            epoch = int(args[1])
        except ValueError:
            return "Usage: time <epoch>"
        result = device_manager.set_clock(epoch)
        if result.get('success'):
            return result.get('message', 'OK')
        return f"Error: {result.get('error')}"

    elif cmd == 'reboot':
        result = device_manager.reboot_device()
        if result.get('success'):
            return result.get('message', 'OK')
        return f"Error: {result.get('error')}"

    elif cmd == 'ver':
        result = device_manager.query_device()
        if result.get('success'):
            data = result['data']
            fw_ver = data.get('fw ver', 0)
            if fw_ver >= 3:
                lines = ["Device info:"]
                lines.append(f"  Model: {data.get('model', '?')}")
                lines.append(f"  Version: {data.get('ver', '?')}")
                lines.append(f"  Build date: {data.get('fw_build', '?')}")
                if 'repeat' in data:
                    lines.append(f"  Repeat: {'on' if data['repeat'] else 'off'}")
                return "\n".join(lines)
            return f"Firmware version: {fw_ver}"
        return f"Error: {result.get('error')}"

    elif cmd == 'scope' and len(args) >= 2:
        scope = ' '.join(args[1:])
        result = device_manager.set_flood_scope(scope)
        if result.get('success'):
            return result.get('message', 'OK')
        return f"Error: {result.get('error')}"

    elif cmd == 'self_telemetry':
        result = device_manager.get_self_telemetry()
        if result.get('success'):
            data = result['data']
            lines = ["Self telemetry:"]
            lpp = data.get('lpp', [])
            for sensor in lpp:
                ch = sensor.get('channel', '?')
                stype = sensor.get('type', '?')
                val = sensor.get('value', '?')
                unit = ''
                if stype == 'voltage':
                    unit = ' V'
                elif stype == 'temperature':
                    unit = ' C'
                elif stype == 'humidity':
                    unit = ' %'
                elif stype == 'pressure':
                    unit = ' hPa'
                lines.append(f"  Ch {ch}: {stype} = {val}{unit}")
            if not lpp:
                lines.append("  (no sensor data)")
            return "\n".join(lines)
        return f"Error: {result.get('error')}"

    elif cmd == 'node_discover':
        type_filter = args[1] if len(args) >= 2 else None
        result = device_manager.node_discover(type_filter)
        if result.get('success'):
            data = result['data']
            if not data:
                return "No nodes discovered"
            type_names = ["NONE", "COM", "REP", "ROOM", "SENS"]
            lines = [f"Discovered nodes ({len(data)}):"]
            for node in data:
                if isinstance(node, dict):
                    pk = node.get('pubkey', '')
                    # Try to resolve name from contacts
                    name = None
                    if pk and device_manager.mc:
                        try:
                            contact = device_manager.mc.get_contact_by_key_prefix(pk)
                            if contact:
                                name = contact.get('adv_name', '')
                        except Exception:
                            pass
                    if name:
                        label = f"{pk[:6]} {name}"
                    else:
                        label = pk[:16] or '?'
                    nt = node.get('node_type', 0)
                    type_str = type_names[nt] if nt < len(type_names) else f"t:{nt}"
                    snr_in = node.get('SNR_in', 0)
                    snr = node.get('SNR', 0)
                    rssi = node.get('RSSI', 0)
                    lines.append(f"  {label:28} {type_str:>4} SNR: {snr_in:6.2f}->{snr:6.2f} RSSI: {rssi}")
                else:
                    lines.append(f"  {node}")
            return "\n".join(lines)
        return f"Error: {result.get('error')}"

    # ── Channel management commands ──────────────────────────────

    elif cmd == 'get_channel' and len(args) >= 2:
        try:
            idx = int(args[1])
        except ValueError:
            return "Usage: get_channel <index>"
        ch = device_manager.get_channel_info(idx)
        if ch and ch.get('name'):
            lines = [f"Channel [{idx}]:"]
            for k, v in ch.items():
                lines.append(f"  {k}: {v}")
            return "\n".join(lines)
        return f"Channel {idx} not configured"

    elif cmd == 'set_channel' and len(args) >= 3:
        try:
            idx = int(args[1])
            name = args[2]
            secret = bytes.fromhex(args[3]) if len(args) >= 4 else None
            result = device_manager.set_channel(idx, name, secret)
            if result.get('success'):
                return f"Channel [{idx}] set to: {name}"
            return f"Error: {result.get('error')}"
        except (ValueError, IndexError) as e:
            return f"Usage: set_channel <index> <name> [key_hex]"

    elif cmd == 'add_channel' and len(args) >= 2:
        name = args[1]
        secret = bytes.fromhex(args[2]) if len(args) >= 3 else None
        # Find next available channel slot
        idx = None
        for i in range(device_manager._max_channels):
            ch = device_manager.get_channel_info(i)
            if ch is not None and not ch.get('name'):    # a failed read is no free slot
                idx = i
                break
        if idx is None:
            return "Error: No free channel slots"
        result = device_manager.set_channel(idx, name, secret)
        if result.get('success'):
            return f"Channel [{idx}] added: {name}"
        return f"Error: {result.get('error')}"

    elif cmd == 'remove_channel' and len(args) >= 2:
        try:
            idx = int(args[1])
        except ValueError:
            return "Usage: remove_channel <index>"
        result = device_manager.remove_channel(idx)
        if result.get('success'):
            return f"Channel [{idx}] removed"
        return f"Error: {result.get('error')}"

    elif cmd == 'help':
        return (
            "Available commands:\n\n"
            " General\n"
            "  infos      — Device info (firmware, freq, etc.)\n"
            "  status     — Connection status, battery, contacts count\n"
            "  stats      — Device statistics (uptime, TX/RX, packets)\n"
            "  bat        — Battery voltage\n"
            "  contacts   — List device contacts with path info\n"
            "  contacts_all — List all known contacts (device + cached)\n"
            "  channels   — List configured channels\n\n"
            " Messaging\n"
            "  chan <idx> <msg> — Send channel message\n"
            "  msg <name> <msg> — Send direct message\n"
            "  advert     — Send advertisement\n"
            "  floodadv   — Send flood advertisement\n"
            "  telemetry <name> — Request sensor telemetry\n"
            "  neighbors <name> — List neighbors of a node\n"
            "  trace [tag]      — Send trace packet\n\n"
            " Contacts\n"
            "  contact_info <name>     — Contact details (JSON)\n"
            "  path <name>             — Show path to contact\n"
            "  disc_path <name>        — Discover new path\n"
            "  reset_path <name>       — Reset path to flood\n"
            "  change_path <name> <hops|direct> — Change path (e.g. d1,90,05,54 or direct)\n"
            "  advert_path <name>      — Get path from advert\n"
            "  share_contact <name>    — Share contact with mesh\n"
            "  export_contact <name>   — Export contact URI\n"
            "  import_contact <URI>    — Import contact from hex blob URI\n"
            "  manual_add <URI|params> — Add contact from mobile app URI or params\n"
            "  remove_contact <name>   — Remove contact from device\n"
            "  change_flags <n> [f]    — Show/change contact flags (incl. remote CLI)\n"
            "  pending_contacts        — Show pending contacts\n"
            "  add_pending <name>      — Add pending contact\n"
            "  flush_pending           — Flush pending list\n\n"
            " Repeaters\n"
            "  login <name> <pwd>  — Log into a repeater\n"
            "  logout <name>       — Log out of a repeater\n"
            "  cmd <name> <cmd>    — Send command to a repeater\n"
            "  req_status <name>      — Request repeater status\n"
            "  req_neighbours <name>  — Request repeater neighbours\n"
            "  req_regions <name>     — Request repeater regions\n"
            "  req_owner <name>       — Request repeater owner\n"
            "  req_acl <name>         — Request access control list\n"
            "  req_clock <name>       — Request repeater clock\n"
            "  req_mma <n> <f> <t>    — Request min/max/avg sensor data\n\n"
            " Management\n"
            "  get <param>          — Get device parameter\n"
            "  set <param> <value>  — Set device parameter\n"
            "  clock                — Get device clock\n"
            "  clock sync           — Sync device clock to now\n"
            "  time <epoch>         — Set device time\n"
            "  reboot               — Reboot device\n"
            "  cli <command>        — Companion's own CLI (firmware 1.18+)\n"
            "  ver                  — Firmware version\n"
            "  scope <scope>        — Set flood scope\n"
            "  self_telemetry       — Own telemetry data\n"
            "  node_discover [type] — Discover nodes in direct range (rep, sensor)\n"
            "  ping <name>          — One-hop ping of a direct neighbour\n\n"
            " Channels\n"
            "  get_channel <n>            — Channel info\n"
            "  set_channel <n> <nm> [key] — Set channel\n"
            "  add_channel <name> [key]   — Add channel\n"
            "  remove_channel <n>         — Remove channel\n\n"
            "  help       — Show this help"
        )

    else:
        return f"Unknown command: {cmd}\nType 'help' for available commands."


_shutdown_lock = threading.Lock()
_shut_down = False


def shutdown():
    """Stop the radio and the scheduler once (SIGTERM, atexit, or a server hook).

    Bounded by RadioGateway.stop() (about 6 s), inside Docker's 10 s grace.
    Safe to call more than once and before create_app() ran.
    """
    global _shut_down
    with _shutdown_lock:
        if _shut_down:
            return
        _shut_down = True
    logger.info("Shutting down")
    if auth_guard is not None:
        auth_guard.stop()
    if ws_hub is not None:
        ws_hub.shutdown()          # /api/v1/ws clients close with 1001
    if device_manager is not None:
        try:
            device_manager.stop()
        except Exception as e:
            logger.error(f"Radio shutdown failed: {e}")
    for name, database in (('Database', db), ('Server database', server_db)):
        if database is not None:
            try:
                database.close(timeout=2.0)      # finish queued writes (R6)
            except Exception as e:
                logger.error(f"{name} shutdown failed: {e}")
    try:
        from app.archiver.manager import stop_scheduler
        stop_scheduler()
    except Exception as e:
        logger.error(f"Scheduler shutdown failed: {e}")


def install_shutdown_handlers():
    """For the `python -m app.main` entry point only, never from create_app():
    tests build many apps and must not register process-wide handlers.

    Python is PID 1 in the container and ignores SIGTERM without a handler,
    so `docker stop` used to wait 10 s and then kill the radio mid-frame.
    """
    import atexit
    import signal
    import sys

    def on_sigterm(signum, frame):
        shutdown()
        sys.exit(0)

    atexit.register(shutdown)
    signal.signal(signal.SIGTERM, on_sigterm)


if __name__ == '__main__':
    app = create_app()
    install_shutdown_handlers()
    socketio.run(
        app,
        host=config.FLASK_HOST,
        port=config.FLASK_PORT,
        debug=config.FLASK_DEBUG,
        allow_unsafe_werkzeug=True
    )
