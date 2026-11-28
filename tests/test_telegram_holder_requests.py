"""Read requests across the session boundary. Uses real Telethon TL objects and no provider sockets."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock

import pytest
from telethon import errors, functions, types
from telethon.network import MTProtoSender
from telethon.tl.types import messages, storage, upload

from services.telegram_holder.local_socket import request, serve
from services.telegram_holder.remote import RemoteTelegramClient
from services.telegram_holder.requests import RequestRefused, invoke, pack, unpack


@pytest.fixture
def socket_dir():
    if not hasattr(socket, 'SO_PEERCRED'):
        pytest.skip('holder peer admission uses Linux Unix credentials')
    # Pytest node names can exceed the filesystem socket path limit.
    with TemporaryDirectory(prefix='th') as directory:
        yield Path(directory)


# spec: ANYM-938
def test_telegram_client_reads_history_and_cross_dc_parts_without_an_mtproto_sender(monkeypatch, socket_dir):
    async def scenario():
        peer = types.InputPeerUser(7, 90)
        user = types.User(7, access_hash=90, first_name='fixture')
        packet = types.Message(8, types.PeerUser(7), date=datetime.now(timezone.utc), message='fixture history')
        history = messages.Messages([packet], [], [], [user])
        part = upload.File(storage.FileUnknown(), 0, b'synthetic')
        calls = []

        async def main(request):
            calls.append(('main', type(request)))
            if isinstance(request, functions.users.GetUsersRequest):
                return [user]
            return history

        async def dc(request):
            calls.append(('dc_3', type(request)))
            return part

        @asynccontextmanager
        async def exported(dc_id):
            assert dc_id == 3
            yield dc

        path = socket_dir / 'holder.sock'
        async def transport(lane, frame, dc_id):
            return await request(path, 'f' * 32, lane, frame, dc_id)

        authorize = AsyncMock(return_value=True)
        server = await serve(path, 'f' * 32, authorize=authorize, main=main, exported=exported)
        connect = AsyncMock(side_effect=AssertionError('collector tried to open a provider connection'))
        monkeypatch.setattr(MTProtoSender, 'connect', connect)
        client = RemoteTelegramClient(transport)
        async with server:
            assert (await client.get_me()).id == 7
            observed = [message.message async for message in client.iter_messages(peer, limit=1)]
            assert observed == ['fixture history']
            assert (await client.get_input_entity(7)).access_hash == 90
            file = types.InputDocumentFileLocation(11, 22, b'file-reference', '')
            chunks = [chunk async for chunk in client.iter_download(file, dc_id=3, limit=1)]
            assert chunks == [b'synthetic']
            with pytest.raises(RequestRefused, match='telegram_holder_token_invalid'):
                await request(path, 'wrong-token', 'read', pack(functions.users.GetUsersRequest([types.InputUserSelf()])), None)
            authorize.return_value = False
            with pytest.raises(RequestRefused, match='telegram_holder_attach_refused'):
                await client.get_me()
        assert authorize.await_count == 4
        assert calls == [('main', functions.users.GetUsersRequest),
                         ('main', functions.messages.GetHistoryRequest), ('dc_3', functions.upload.GetFileRequest)]
        assert client.session.auth_key is None
        connect.assert_not_called()

    asyncio.run(scenario())


# spec: ANYM-938
def test_holder_checks_the_tl_type_and_lane_before_using_a_sender():
    async def scenario():
        provider = AsyncMock(side_effect=AssertionError('refusal reached provider'))
        exported = AsyncMock(side_effect=AssertionError('refusal asked for an exported sender'))
        auth = functions.auth.ExportAuthorizationRequest(2)
        reset = functions.account.ResetAuthorizationRequest(1234)
        layer = functions.InvokeWithoutUpdatesRequest(functions.users.GetUsersRequest([types.InputUserSelf()]))
        media = functions.upload.GetFileRequest(types.InputDocumentFileLocation(11, 22, b'ref', ''), 0, 4096)
        main = functions.users.GetUsersRequest([types.InputUserSelf()])
        for lane, candidate in [('read', auth), ('read', reset), ('read', layer), ('read', media), ('media', main)]:
            with pytest.raises(RequestRefused, match='telegram_holder_request_refused'):
                await invoke(provider, exported, lane, pack(candidate))
        with pytest.raises(RequestRefused, match='telegram_holder_request_refused'):
            await invoke(provider, exported, 'read', pack(main), dc_id=3)
        provider.assert_not_awaited()
        exported.assert_not_awaited()

    asyncio.run(scenario())


# spec: ANYM-938
def test_holder_rejects_trailing_tl_data_and_preserves_flood_wait():
    import base64

    async def scenario():
        req = functions.users.GetUsersRequest([types.InputUserSelf()])
        bad = {'tl': base64.b64encode(bytes(req) + b'\x00').decode()}
        with pytest.raises(RequestRefused, match='telegram_holder_invalid_tl'):
            unpack(bad)
        provider = AsyncMock(side_effect=errors.FloodWaitError(request=req, capture=19))

        async def transport(lane, frame, dc_id):
            return await invoke(provider, None, lane, frame, dc_id=dc_id)

        with pytest.raises(errors.FloodWaitError) as failure:
            await RemoteTelegramClient(transport)(req)
        assert failure.value.seconds == 19
        provider.assert_awaited_once()

    asyncio.run(scenario())


# spec: ANYM-938
def test_holder_serves_a_read_while_the_media_lane_is_busy(socket_dir):
    async def scenario():
        path = socket_dir / 'holder.sock'
        ready, release = asyncio.Event(), asyncio.Event()
        user = types.User(7, access_hash=90, first_name='fixture')

        async def main(req):
            assert isinstance(req, functions.users.GetUsersRequest)
            return [user]

        @asynccontextmanager
        async def exported(dc_id):
            assert dc_id == 3

            async def read_part(req):
                ready.set()
                await release.wait()
                return upload.File(storage.FileUnknown(), 0, b'synthetic')

            yield read_part

        server = await serve(path, 'f' * 32, authorize=AsyncMock(return_value=True), main=main, exported=exported)
        file = types.InputDocumentFileLocation(11, 22, b'ref', '')
        media = pack(functions.upload.GetFileRequest(file, 0, 4096))
        async with server:
            async with asyncio.timeout(3):
                first = asyncio.create_task(request(path, 'f' * 32, 'media', media, 3))
                try:
                    await ready.wait()
                    with pytest.raises(RequestRefused, match='telegram_holder_busy'):
                        await request(path, 'f' * 32, 'media', media, 3)
                    client = RemoteTelegramClient(lambda lane, frame, dc: request(path, 'f' * 32, lane, frame, dc))
                    assert (await client.get_me()).id == 7
                    assert not first.done()
                finally:
                    release.set()
                    assert unpack(await first).bytes == b'synthetic'

    asyncio.run(scenario())
