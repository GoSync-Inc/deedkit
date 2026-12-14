"""Own a Telegram session and serve the attached collector over its private socket."""
import argparse
import asyncio
import logging
import os
from pathlib import Path
import signal

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from telethon import TelegramClient

from messaging_service import session_claim
from messaging_service.security_logging import redact_library_logs
from messaging_service.telegram_handover import read_identity

from .lifecycle import run_holder, stop_aware_sleep


async def run(args, client_type):
    if args.session.suffix != '.session' or not args.session.is_absolute():
        raise ValueError('invalid_session_filename')
    auth = read_identity(args.account, args.credentials_file, args.permit_file)
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stopping.set)

    def make_client():
        return client_type(str(args.session), auth['api_id'], auth['api_hash'], receive_updates=args.capture_updates,
                           catch_up=args.capture_updates,
                           auto_reconnect=False, connection_retries=0, request_retries=0,
                           flood_sleep_threshold=0, raise_last_call_error=True)

    def open_pool():
        return ConnectionPool(args.database_url_file.read_text().strip(), min_size=1, max_size=2,
                              kwargs={'row_factory': dict_row})

    def check_binding(pool):
        with pool.connection() as c:
            bound = c.execute("""SELECT 1 FROM session_holder_accounts b JOIN pg_roles r ON r.rolname=b.role_name
                                 WHERE b.role_name=current_user AND current_user=session_user AND account=%s
                                 AND NOT r.rolsuper AND NOT r.rolbypassrls
                                 AND pg_has_role(current_user,'session_holder','USAGE')""", (args.account,)).fetchone()
            if not bound:
                raise RuntimeError('session_holder_binding_required')

    pool = await session_claim.open_waiting(open_pool, check_binding, args.account, sleep=stop_aware_sleep(stopping))
    try:
        await run_holder(account=args.account, session=args.session, locks=args.lock_directory,
                         directory=args.socket_directory, expected_user_id=auth['expected_user_id'],
                         pool=pool, make_client=make_client, stopping=stopping, capture_updates=args.capture_updates,
                         mutations=args.mutations)
    finally:
        pool.close()


def main(argv=None, *, client_type=TelegramClient):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--account', required=True)
    parser.add_argument('--mutations', action='store_true')
    parser.add_argument('--capture-updates', action='store_true')
    parser.add_argument('--lock-directory', type=Path)
    for option in ('session', 'socket-directory', 'credentials-file', 'permit-file', 'database-url-file'):
        parser.add_argument('--' + option, required=True, type=Path)
    args = parser.parse_args(argv)
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO)
    redact_library_logs()
    asyncio.run(run(args, client_type))


if __name__ == '__main__':
    main()
