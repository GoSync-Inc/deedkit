"""Collector side of the read attachment. Only the control connection owns the attachment."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import stat
import time

from .local_socket import (WIRE, close, read_frame, request, require_peer, require_private_directory,
                           write_frame)
from .remote import RemoteTelegramClient
from .wire import RequestRefused, unpack

POLICY_TTL = 45
POLICY_EPOCH_BITS = 20
METHODS = ('read', 'media')


def compatible(frame):
    wire, supported = frame.get('wire'), frame.get('supported')
    return (isinstance(wire, dict) and type(wire.get('protocol')) is int
            and wire.get('telethon') == WIRE['telethon'] and type(wire.get('tl_layer')) is int
            and wire['tl_layer'] == WIRE['tl_layer'] and isinstance(supported, list) and len(supported) == 2
            and all(type(n) is int for n in supported) and supported[0] == 1 <= supported[1]
            and supported[0] <= wire['protocol'] <= supported[1])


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


async def policy(epoch, read_policy):
    # CollectorState.policy reads the enabled policy under its write lease. Timestamp the read,
    # not its completion: a stalled DB request must not extend an old decision.
    expires = time.time() + POLICY_TTL
    snapshot = await asyncio.to_thread(read_policy)
    return {'version': epoch << POLICY_EPOCH_BITS, 'expires_at': expires, 'enabled': snapshot['enabled']}


@dataclass
class Attachment:
    client: RemoteTelegramClient
    generation: int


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
            entities='entities' in hello['methods'], me=unpack(ready['me']) if 'me' in ready else None)

        finishing = asyncio.Event()

        async def keepalive():
            while True:
                try:
                    await asyncio.wait_for(finishing.wait(), 15)
                except TimeoutError:
                    pass
                async with asyncio.timeout(5):
                    await write_frame(writer, {'policy': await policy(epoch, read_policy)})
                    await response(reader)
                if finishing.is_set():
                    return

        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(keepalive())
            try:
                yield Attachment(client, ready['generation'])
            finally:
                finishing.set()
    finally:
        await close(writer)
