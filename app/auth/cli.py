"""Owner-side auth commands, run inside the container:

    docker exec -it mc-webui python -m app.auth reset-password
    docker exec -i  mc-webui python -m app.auth reset-password --password-stdin < pw.txt
    docker exec     mc-webui python -m app.auth status
    docker exec     mc-webui python -m app.auth logout-browsers
    docker exec     mc-webui python -m app.auth revoke-tokens

Works while the server runs (SQLite WAL; the server re-checks open sockets
within a minute). Never prints a password or a token.
"""

import argparse
import getpass
import sys
from pathlib import Path

from app.auth.instance import InstanceKeys, load_or_create
from app.auth.service import AuthError, AuthService


def build_service(config) -> AuthService:
    from app.storage.server_db import ServerDatabase
    sdb = ServerDatabase(config.server_db_path)
    keys = InstanceKeys(load_or_create(Path(sdb.path).parent / 'instance.key'))
    return AuthService(sdb.auth, keys, Path(config.MC_CONFIG_DIR) / 'setup-code.txt',
                       env_password=config.MC_OWNER_PASSWORD)


def _read_new_password(args) -> str:
    if args.password_stdin:
        return sys.stdin.readline().rstrip('\r\n')
    first = getpass.getpass('New owner password: ')
    second = getpass.getpass('Repeat it: ')
    if first != second:
        raise AuthError('passwords_differ')
    return first


def main(argv=None, config=None, service=None) -> int:
    parser = argparse.ArgumentParser(prog='python -m app.auth', description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('reset-password', help='set a new owner password; logs out every browser')
    p.add_argument('--password-stdin', action='store_true', help='read the password from stdin')
    sub.add_parser('status', help='password set? how many devices and browser sessions')
    sub.add_parser('logout-browsers', help='end every browser session')
    sub.add_parser('revoke-tokens', help='revoke every paired device token')
    args = parser.parse_args(argv)

    if service is None:
        if config is None:
            from app.config import config as app_config
            config = app_config
        service = build_service(config)
    try:
        if args.cmd == 'reset-password':
            if service.password_managed_by_env:
                print('MC_OWNER_PASSWORD is set: change it there instead.', file=sys.stderr)
                return 2
            ended = service.reset_password(_read_new_password(args), source='cli')
            print(f'Owner password set. {ended} browser session(s) ended; '
                  'device tokens are unchanged.')
        elif args.cmd == 'status':
            sessions = service.repo.list_sessions(service.now())
            print(f"password set: {'yes' if service.has_password() else 'no'}")
            print(f'paired devices: {len(service.repo.list_devices())}')
            print(f'browser sessions: {len(sessions)}')
        elif args.cmd == 'logout-browsers':
            print(f'{service.logout_all_sessions()} browser session(s) ended.')
        elif args.cmd == 'revoke-tokens':
            print(f'{service.revoke_all_devices()} device token(s) revoked.')
    except AuthError as e:
        print(f'Refused: {e.code}', file=sys.stderr)
        return 1
    return 0
