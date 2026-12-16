"""Collector side of the read attachment. Only the control connection owns the attachment."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import stat
import time

from .local_socket import (METHODS, POLICY_EPOCH_BITS, POLICY_TTL, WIRE, close, compatible, read_frame, request,
                           require_peer, require_private_directory, write_frame)
from .remote import RemoteTelegramClient
from .wire import RequestRefused, unpack

KEEPALIVE_SECONDS = 15


def read_token(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as src:
        info = os.fstat(src.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid()
                or info.st_size != 64):
            raise RequestRefused('telegram_holder_token_invalid')
        return src.read(64).decode('ascii')


async def response(reader):
    frame = await read_frame(reader)
    if isinstance(frame.get('error'), str):
        raise RequestRefused(frame['error'])
    return frame


async def policy(epoch, read_policy, revision=0):
    # CollectorState.policy reads the enabled policy under its write lease. Timestamp the read,
    # not its completion: a stalled DB request must not extend an old decision.
    expires = time.time() + POLICY_TTL
    snapshot = await asyncio.to_thread(read_policy)
    if revision >= 1 << POLICY_EPOCH_BITS:
        raise RequestRefused('policy_version_exhausted')
    return {'version': (epoch << POLICY_EPOCH_BITS) + revision, 'expires_at': expires, 'enabled': snapshot['enabled'],
            'include': list(snapshot.get('include_chats', [])), 'exclude': list(snapshot.get('exclude_chats', [])),
            'discover': snapshot.get('discover_chats', False)}


@dataclass
class Attachment:
    client: RemoteTelegramClient
    generation: int
    updates: bool = False
    draining: bool = False


@asynccontextmanager
async def attach(directory, account, owner, epoch, *, read_policy):
    directory = Path(directory)
    path = directory / 'control.sock'
    require_private_directory(path)
    reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(path, limit=8192), 5)
    try:
        require_peer(writer)
        async with asyncio.timeout(30):
            hello = await response(reader)
            if (not compatible(hello) or hello.get('account') != account
                    or not set(METHODS).issubset(hello.get('methods', []))):
                raise RequestRefused('holder_protocol_unsupported')
            await write_frame(writer, {'wire': WIRE, 'supported': [1, 1], 'account': account,
                                       'token': read_token(directory/'token'),
                                       'owner': owner, 'epoch': epoch, 'policy': await policy(epoch, read_policy)})
            ready = await response(reader)
        key = ready['attachment']
        client = RemoteTelegramClient(
            lambda lane, frame, dc: request(directory/'read.sock', key, lane, frame, dc),
            mutation_account=account if not ready.get('draining') and
            {'mutation', 'receipt'}.issubset(hello['methods']) else None,
            entities='entities' in hello['methods'], me=unpack(ready['me']) if 'me' in ready else None)

        finishing = asyncio.Event()
        awaiting_reply = False

        async def keepalive():
            nonlocal awaiting_reply
            revision = 0
            while True:
                try:
                    await asyncio.wait_for(finishing.wait(), KEEPALIVE_SECONDS)
                except TimeoutError:
                    pass
                async with asyncio.timeout(5):
                    revision += 1
                    await write_frame(writer, {'policy': await policy(epoch, read_policy, revision)})
                    awaiting_reply = True
                    reply = await response(reader)
                    awaiting_reply = False
                if finishing.is_set():
                    return
                if reply.get('reconnect'):
                    raise RequestRefused('holder_reconnect')

        async with asyncio.TaskGroup() as tasks:
            control = tasks.create_task(keepalive())
            try:
                yield Attachment(client, ready['generation'], 'updates' in hello['methods'], ready.get('draining', False))
            except RequestRefused as exc:
                # The holder closes the data lane before reporting a provider disconnect on
                # control. Let that in-flight reply finish within its existing timeout.
                if awaiting_reply and exc.args in (('telegram_holder_frame_invalid',), ('telegram_holder_unavailable',)):
                    finishing.set()
                    await asyncio.wait({control})
                raise
            finally:
                finishing.set()
    finally:
        await close(writer)
