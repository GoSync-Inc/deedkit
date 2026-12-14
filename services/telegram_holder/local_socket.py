"""Private Unix socket for the holder's read and media request lanes."""

import asyncio
from contextlib import suppress
import hmac
import json
import os
from pathlib import Path
import socket
import stat
import struct

import telethon
from telethon.tl.alltlobjects import LAYER

from .peers import Peers
from .requests import invoke
from .storage import FloodWaits
from .wire import MAX_BASE64_BYTES, RequestRefused


FRAME_LIMIT = MAX_BASE64_BYTES + 4096
WIRE = {'protocol': 1, 'telethon': telethon.__version__, 'tl_layer': LAYER}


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


def require_private_directory(path):
    try:
        info = path.parent.lstat()
    except OSError:
        raise RequestRefused('telegram_holder_directory_refused') from None
    if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.getuid():
        raise RequestRefused('telegram_holder_directory_refused')


def require_peer(writer):
    connection = writer.get_extra_info('socket')
    if connection is None or not hasattr(socket, 'SO_PEERCRED'):
        raise RequestRefused('telegram_holder_peer_refused')
    credentials = struct.Struct('3i')
    _, uid, _ = credentials.unpack(connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, credentials.size))
    if uid != os.getuid():
        raise RequestRefused('telegram_holder_peer_refused')


async def read_frame(reader):
    try:
        line = await reader.readline()
        if not line.endswith(b'\n') or len(line) > FRAME_LIMIT:
            raise ValueError
        frame = json.loads(line)
        if not isinstance(frame, dict):
            raise ValueError
    except (ValueError, RecursionError):
        raise RequestRefused('telegram_holder_frame_invalid') from None
    return frame


async def write_frame(writer, frame):
    line = json.dumps(frame, separators=(',', ':')).encode() + b'\n'
    if len(line) > FRAME_LIMIT:
        raise RequestRefused('telegram_holder_frame_invalid')
    writer.write(line)
    await writer.drain()


async def close(writer):
    writer.close()
    with suppress(OSError, TimeoutError):
        async with asyncio.timeout(1):
            await writer.wait_closed()


async def serve(path, token, *, authorize, main, exported, handlers=None, waits=None, peers=None,
                journal=None, authorize_updates=None, steps=None, confirm=None):
    path = Path(path)
    require_private_directory(path)
    if not isinstance(token, str) or not 32 <= len(token) <= 256 or not token.isascii():
        raise RequestRefused('telegram_holder_token_invalid')
    if path.exists() or path.is_symlink():
        raise RequestRefused('telegram_holder_socket_exists')
    if waits is None:
        waits = FloodWaits(path.parent)
    if peers is None:
        peers = Peers()
    lanes = {name: asyncio.Lock() for name in ('read', 'media', 'entities')}

    if steps is not None:
        lanes['mutation'] = asyncio.Lock()
        lanes['receipt'] = asyncio.Lock()
        if confirm and journal is not None:
            lanes['ready'] = asyncio.Lock()
    if journal is not None:
        from .journal import Delivery
        delivery = Delivery(journal)
        lanes['updates'] = asyncio.Lock()

    async def handle(reader, writer):
        try:
            async with asyncio.timeout(32):
                require_peer(writer)
                request = await read_frame(reader)
                wire = request.get('wire')
                if (set(request) != {'wire', 'token', 'lane', 'payload', 'dc_id'} or wire != WIRE
                        or type(wire['protocol']) is not int or type(wire['tl_layer']) is not int):
                    raise RequestRefused('telegram_holder_protocol_unsupported')
                presented = request['token']
                if not isinstance(presented, str) or not presented.isascii() or not hmac.compare_digest(presented, token):
                    raise RequestRefused('telegram_holder_token_invalid')
                lane = request['lane']
                if not isinstance(lane, str) or lane not in lanes:
                    raise RequestRefused('telegram_holder_request_refused')
                if lanes[lane].locked():
                    raise RequestRefused('telegram_holder_busy')
                async with lanes[lane]:
                    check = authorize_updates if lane == 'updates' and authorize_updates is not None else authorize
                    if await check() is not True:
                        raise RequestRefused('telegram_holder_attach_refused')
                    if lane == 'updates':
                        if request['dc_id'] is not None:
                            raise RequestRefused('telegram_holder_request_refused')
                        result = await delivery.request(request['payload'], check)
                    elif lane == 'ready':
                        if request['dc_id'] is not None:
                            raise RequestRefused('telegram_holder_request_refused')
                        result = confirm(request['payload'])
                    elif lane in ('mutation', 'receipt'):
                        if request['dc_id'] is not None:
                            raise RequestRefused('telegram_holder_request_refused')
                        if lane == 'receipt':
                            frame = request['payload']
                            if isinstance(frame, dict) and set(frame) == {'send_id'}:
                                result = steps.send_receipt(frame['send_id'])
                            else:
                                result = steps.receipt(frame)
                        else:
                            result = await steps.run(main, request['payload'], waits=waits)
                    elif lane == 'entities':
                        result = peers.lookup(main, request['payload'], request['dc_id'])
                    else:
                        result = await invoke(main, exported, lane, request['payload'],
                                              dc_id=request['dc_id'], waits=waits, peers=peers)
                await write_frame(writer, {'result': result})
        except (OSError, TimeoutError, RequestRefused) as exc:
            reason = str(exc) if isinstance(exc, RequestRefused) else 'telegram_holder_unavailable'
            with suppress(OSError, TimeoutError):
                async with asyncio.timeout(1):
                    await write_frame(writer, {'error': reason})
        finally:
            await close(writer)

    def accept(reader, writer):
        task = asyncio.create_task(handle(reader, writer))
        if handlers is not None:
            handlers.add(task)
            task.add_done_callback(handlers.discard)

    server = await asyncio.start_unix_server(accept, path=path, limit=FRAME_LIMIT)
    path.chmod(0o600)
    return server


async def request(path, token, lane, frame, dc_id):
    path = Path(path)
    require_private_directory(path)
    try:
        async with asyncio.timeout(34):
            reader, writer = await asyncio.open_unix_connection(path, limit=FRAME_LIMIT)
            try:
                require_peer(writer)
                await write_frame(writer, {'wire': WIRE, 'token': token, 'lane': lane, 'payload': frame, 'dc_id': dc_id})
                reply = await read_frame(reader)
            finally:
                await close(writer)
    except (OSError, TimeoutError):
        raise RequestRefused('telegram_holder_unavailable') from None
    if set(reply) == {'error'} and isinstance(reply['error'], str):
        raise RequestRefused(reply['error'])
    if set(reply) != {'result'} or not isinstance(reply['result'], dict):
        raise RequestRefused('telegram_holder_frame_invalid')
    return reply['result']
