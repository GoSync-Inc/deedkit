"""One holder owns the provider; a sequence of leased collectors may use its read transport.

Update capture is opt-in. Only a verified account with a current collector policy can start
publishing a journal. The read transport never submits mutations.
"""
import asyncio
from contextlib import asynccontextmanager, contextmanager, suppress
import fcntl
import hmac
import json
import sys
import os
from pathlib import Path
import secrets
import stat
import time

from psycopg import Error as DatabaseError
from psycopg_pool import PoolTimeout
from telethon import errors, functions

from messaging_service import session_claim
from messaging_service.session_files import private_session_directory, session_lock

from .local_socket import (METHODS, POLICY_EPOCH_BITS, POLICY_TTL, WIRE, close, compatible, read_frame, require_peer,
                           require_private_directory, serve, write_frame)
from .peers import Peers
from .storage import FloodWaits, private_write
from .wire import RequestRefused, pack

def event(name, generation, **fields):
    print(json.dumps(dict(event='holder.'+name, generation=generation, **fields)), file=sys.stderr, flush=True)


def lease_remaining(pool, account, owner, epoch):
    with pool.connection(timeout=2) as c:
        c.execute("SET LOCAL statement_timeout='2s'")
        row = c.execute("""SELECT extract(epoch FROM expires_at-clock_timestamp()) AS remaining
                           FROM collector_leases WHERE account=%s AND owner=%s AND epoch=%s""",
                        (account, owner, epoch)).fetchone()
        return float(row['remaining']) if row else 0


def clear_stale_socket(path):
    # Only after acquiring the session's host lock, flock and claim; one private directory per account.
    if path.exists() or path.is_symlink():
        if not stat.S_ISSOCK(path.lstat().st_mode):
            raise RequestRefused('telegram_holder_socket_exists')
        path.unlink()


class Holder:
    def __init__(self, account, session, directory, pool, expected_user_id, make_client):
        self.account = account
        self.session = session
        self.directory = directory
        self.pool = pool
        self.expected_user_id = expected_user_id
        self.make_client = make_client
        self.client = None
        self.disconnect_uncertain = False
        self.journal = None
        self.steps = None
        self.generation = None
        self.version = 0
        self.token = secrets.token_hex(32)

    async def verify(self, owner, epoch, *, cached=0):
        asked = time.monotonic()
        try:
            remaining = await asyncio.to_thread(lease_remaining, self.pool, self.account, owner, epoch)
        except (DatabaseError, PoolTimeout):
            if time.monotonic() < cached:
                return cached
            raise RequestRefused('collector_lease_unverified') from None
        deadline = asked + remaining
        if deadline <= time.monotonic():
            raise RequestRefused('collector_lease_invalid')
        return deadline

    def apply_policy(self, value, epoch, timer):
        if not isinstance(value, dict):
            raise RequestRefused('invalid_policy')
        version, expires = value.get('version'), value.get('expires_at')
        if (type(version) is not int or version >> POLICY_EPOCH_BITS != epoch or version < self.version
                or type(expires) not in (float, int) or not 0 < expires < 2**63):
            raise RequestRefused('invalid_policy')
        if value.get('enabled') is not True:
            raise RequestRefused('collector_disabled')
        left = min(POLICY_TTL, expires - time.time())
        if left <= 0:
            raise RequestRefused('policy_expired')
        if self.journal is not None:
            if type(value.get('discover')) is not bool or any(
                    not isinstance(value.get(k), list) or any(not isinstance(v, str) or not v for v in value[k])
                    for k in ('include', 'exclude')):
                raise RequestRefused('invalid_policy')
            self.policy = {**value, 'expires_at': min(expires, time.time() + left)}
        self.version = version
        timer.reschedule(asyncio.get_running_loop().time() + left)

    async def disconnect(self):
        if self.disconnect_uncertain:
            raise RuntimeError('telegram_holder_disconnect_unverified')
        if self.client is not None:
            self.disconnect_uncertain = True
            async with asyncio.timeout(15):
                await self.client.disconnect()
            if self.client.is_connected():
                raise RuntimeError('telegram_holder_disconnect_unverified')
            self.disconnect_uncertain = False
            self.client = None
            event('provider_disconnected', self.generation)

    async def start(self):
        if self.client is not None:
            if self.client.is_connected():
                return
            await self.disconnect()
        # A terminal session remains blocked across holder restarts. Pairing replaces the session file.
        marker = self.session.parent / '.holder-terminal'
        info = self.session.stat()
        identity = f'{info.st_dev}:{info.st_ino}'
        if marker.exists() and marker.read_text() == identity:
            raise RequestRefused('provider_auth_failed')
        terminal = None
        self.waits = FloodWaits(self.session.parent)
        self.client = self.make_client()
        try:
            verified = asyncio.Event()
            if self.journal is not None:
                from .journal import install_capture
                install_capture(self.client, self.journal, lambda: self.policy, verified=verified,
                                account=self.account)
            try:
                if self.client.session.auth_key is None:
                    terminal = 'telegram_pairing_required'
                else:
                    # Telethon may call get_me inside connect when its update state is empty.
                    identity_key = self.waits.key(self.client, functions.users.GetUsersRequest)
                    if self.waits.remaining(identity_key) or self.waits.remaining('connect'):
                        raise RequestRefused('flood_wait')
                    await self.client.connect()
                    me = await self.client.get_me()
                    if me is None:
                        terminal = 'telegram_pairing_required'
                    elif me.id != self.expected_user_id:
                        terminal = 'telegram_identity_mismatch'
            except errors.FloodWaitError as exc:
                if exc.seconds > 0:
                    key = identity_key if isinstance(exc.request, functions.users.GetUsersRequest) else 'connect'
                    self.waits.record(key, exc.seconds)
                raise RequestRefused('flood_wait') from None
            except (errors.UnauthorizedError, errors.AuthKeyDuplicatedError):
                terminal = 'provider_auth_failed'
            if terminal:
                private_write(marker, identity)
                event('session_terminal', self.generation, reason=terminal)
                raise RequestRefused(terminal)
        except BaseException:
            # A socket error or cancellation during identity verification cannot leave a reusable connection.
            await self.disconnect()
            raise
        verified.set()
        self.me = me
        self.peers = Peers()
        self.peers.observe([me])
        counter = self.session.parent / '.holder-generation'
        self.generation = 1 + (int(counter.read_text()) if counter.exists() else 0)
        private_write(counter, str(self.generation))
        event('provider_connected', self.generation)

    @asynccontextmanager
    async def exported(self, dc):
        client = self.client
        sender = await client._borrow_exported_sender(dc)
        try:
            yield lambda req: client._call(sender, req)
        finally:
            await client._return_exported_sender(sender)

    async def conversation(self, reader, writer, timer):
        require_peer(writer)
        methods = (*METHODS, 'entities', 'me')
        if self.steps is not None:
            methods += ('mutation', 'receipt')
        if self.journal is not None:
            methods += ('updates',)
        async with asyncio.timeout(5):
            await write_frame(writer, {'wire': WIRE, 'supported': [1, 1], 'account': self.account,
                                       'methods': methods, 'holder_source_sha': os.getenv('DEEDKIT_SOURCE_SHA','unknown')})
            hello = await read_frame(reader)
        if not compatible(hello) or hello.get('account') != self.account:
            raise RequestRefused('holder_protocol_unsupported')
        token = hello.get('token')
        if not isinstance(token, str) or not token.isascii() or not hmac.compare_digest(self.token, token):
            raise RequestRefused('telegram_holder_token_invalid')
        owner, epoch = hello.get('owner'), hello.get('epoch')
        if not isinstance(owner, str) or not 1 <= len(owner) <= 64 or type(epoch) is not int or not 0 < epoch < 2**63:
            raise RequestRefused('collector_lease_invalid')
        verified_until = await self.verify(owner, epoch)
        self.apply_policy(hello.get('policy'), epoch, timer)
        draining = self.journal is not None and self.journal.full
        if draining:
            await self.disconnect()
        else:
            await self.start()

        async def leased():
            return time.monotonic() < verified_until and asyncio.get_running_loop().time() < timer.when()

        async def admitted():
            return self.client is not None and self.client.is_connected() and await leased()

        if not await leased() or (not draining and not await admitted()):
            raise RequestRefused('collector_lease_invalid')
        confirmed = False

        def confirm(generation):
            nonlocal confirmed
            if type(generation) is not int or generation != self.generation or draining:
                raise RequestRefused('telegram_holder_attach_refused')
            if not confirmed:
                event('attached', generation)
                confirmed = True
            return {'generation': generation}

        key = secrets.token_hex(32)
        handlers = set()
        data = await serve(self.directory/'read.sock', key, authorize=admitted, main=self.client,
                           exported=self.exported, handlers=handlers, waits=None if draining else self.waits,
                           peers=None if draining else self.peers, journal=self.journal, authorize_updates=leased,
                           steps=None if draining else self.steps, confirm=confirm)
        try:
            ready = {'generation': self.generation or 0, 'attachment': key, 'draining': draining}
            if not draining:
                ready['me'] = pack(self.me)
            await write_frame(writer, ready)
            while True:
                async with asyncio.timeout_at(verified_until):
                    frame = await read_frame(reader)
                verified_until = await self.verify(owner, epoch, cached=verified_until)
                self.apply_policy(frame.get('policy'), epoch, timer)
                if draining and not self.journal.full:
                    await write_frame(writer, {'ok': True, 'reconnect': True})
                    return
                if not draining and not self.client.is_connected():
                    await self.disconnect()
                    raise RequestRefused('provider_disconnected')
                await write_frame(writer, {'ok': True})
        finally:
            if confirmed:
                event('detached', self.generation)
            data.close()
            for task in list(handlers):
                task.cancel()
            await asyncio.gather(*handlers, return_exceptions=True)
            data.abort_clients()
            await data.wait_closed()

    async def run(self):
        loop = asyncio.get_running_loop()
        waiting = loop.create_future()

        def accept(reader, writer):
            if waiting.done():
                writer.write(b'{"error":"holder_busy"}\n')
                writer.close()
            else:
                waiting.set_result((reader, writer))

        path = self.directory/'control.sock'
        require_private_directory(path)
        clear_stale_socket(path)
        clear_stale_socket(self.directory/'read.sock')
        private_write(self.directory/'token', self.token)
        server = await asyncio.start_unix_server(accept, path=path, limit=8192)
        path.chmod(0o600)
        try:
            while True:
                # One policy deadline spans every consumer and the idle time between them.
                try:
                    async with asyncio.timeout(None) as timer:
                        while True:
                            reader, writer = await waiting
                            try:
                                await self.conversation(reader, writer, timer)
                            except (RequestRefused, ConnectionError, TimeoutError) as exc:
                                if isinstance(exc, RequestRefused):
                                    with suppress(OSError, TimeoutError):
                                        await asyncio.wait_for(write_frame(writer, {'error': str(exc)}), 1)
                            finally:
                                try:
                                    await close(writer)
                                finally:
                                    waiting = loop.create_future()
                except TimeoutError:
                    if not timer.expired():
                        raise
                    if waiting.cancelled():
                        waiting = loop.create_future()
                    await self.disconnect()
        finally:
            server.close()
            if waiting.done() and not waiting.cancelled():
                await close(waiting.result()[1])
            server.abort_clients()
            await server.wait_closed()
            (self.directory/'token').unlink(missing_ok=True)


@contextmanager
def socket_owner(directory):
    fd = private_session_directory(directory/'control.sock')
    try:
        # Another account misconfigured with this directory must never unlink the owner's socket.
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def stop_aware_sleep(stopping):
    async def sleep(seconds):
        try:
            await asyncio.wait_for(stopping.wait(), seconds)
        except TimeoutError:
            return
        raise asyncio.CancelledError
    return sleep


async def run_holder(*, account, session, locks, directory, pool, expected_user_id, make_client, stopping,
                     capture_updates=False, mutations=False):
    """Run the independent socket service. The factory is called only under claim and fresh attachment policy."""
    session = Path(session)
    info = session.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise RuntimeError('private_session_required')
    with session_claim.host_lock(account, locks) as host, session_lock(session), socket_owner(Path(directory)):
        claim = await session_claim.acquire_waiting(pool, host, 'holder', sleep=stop_aware_sleep(stopping))
        holder = Holder(account, session, Path(directory), pool, expected_user_id, make_client)
        try:
            if mutations:
                from .steps import Steps
                holder.steps = Steps(session.parent, account)
            if capture_updates:
                from .journal import Journal
                holder.journal = Journal(session.parent)
            async with asyncio.TaskGroup() as group:
                keep = group.create_task(session_claim.keep(pool, claim))
                service = group.create_task(holder.run())
                await stopping.wait()
                service.cancel()
                keep.cancel()
        finally:
            await holder.disconnect()
            await session_claim.release_bounded(pool, claim)
