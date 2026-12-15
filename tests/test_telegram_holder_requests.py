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
def test_home_dc_document_and_photo_use_the_existing_connection(socket_dir):
    async def scenario():
        main = AsyncMock(return_value=upload.File(storage.FileUnknown(), 0, b'part'))
        main.session.dc_id = 2
        exported = []

        @asynccontextmanager
        async def export(dc):
            exported.append(dc)
            if dc == main.session.dc_id:
                raise errors.DcIdInvalidError(request=None)
            yield main

        path = socket_dir / 'holder.sock'
        token = 'a' * 32
        server = await serve(path, token, authorize=AsyncMock(return_value=True), main=main, exported=export)
        client = RemoteTelegramClient(lambda lane, frame, dc: request(path, token, lane, frame, dc))
        document = types.Document(11, 22, b'ref', None, 'application/octet-stream', 4, 2, [])
        photo = types.InputPhotoFileLocation(33, 44, b'ref', 'x')
        async with server:
            assert [part async for part in client.iter_download(document)] == [b'part']
            assert [part async for part in client.iter_download(photo, dc_id=2, file_size=4)] == [b'part']
        assert exported == []
        assert [type(call.args[0].location) for call in main.await_args_list] == [
            types.InputDocumentFileLocation, types.InputPhotoFileLocation]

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


# spec: ANYM-938
def test_flood_wait_follows_the_request_and_dc_across_socket_and_collector_replacement(socket_dir, monkeypatch):
    import time

    now = 1800000000.25
    monkeypatch.setattr(time, 'time', lambda: now)
    connections = []
    media = functions.upload.GetFileRequest(types.InputDocumentFileLocation(11, 22, b'ref', ''), 0, 4096)

    @asynccontextmanager
    async def exported(dc):
        connections.append(dc)

        async def read_part(req):
            if len(connections) == 1:
                raise errors.FloodWaitError(request=req, capture=19)
            return upload.File(storage.FileUnknown(), 0, b'synthetic')

        yield read_part

    async def scenario():
        nonlocal now
        path = socket_dir / 'holder.sock'
        for index in range(2):
            key = ('a', 'b')[index] * 32
            server = await serve(path, key, authorize=AsyncMock(return_value=True),
                                 main=AsyncMock(), exported=exported)
            async with server:
                for remaining in ((19, 18) if not index else (17,)):
                    client = RemoteTelegramClient(lambda lane, frame, dc: request(path, key, lane, frame, dc))
                    with pytest.raises(errors.FloodWaitError) as err:
                        await client._call(await client._borrow_exported_sender(3), media)
                    assert err.value.seconds == remaining
                    now += 1.1
                assert connections == [3]
                if index:
                    await client._call(await client._borrow_exported_sender(4), media)
                    now += 16
                    await client._call(await client._borrow_exported_sender(3), media)
                    assert connections == [3, 4, 3]
            path.unlink(missing_ok=True)

    asyncio.run(scenario())


# spec: ANYM-938
def test_wait_is_specific_to_rpc_even_on_the_same_main_dc(tmp_path):
    from services.telegram_holder.storage import FloodWaits

    async def scenario():
        users = functions.users.GetUsersRequest([types.InputUserSelf()])
        history = functions.messages.GetHistoryRequest(types.InputPeerSelf(), 0, None, 0, 1, 0, 0, 0)
        provider = AsyncMock(side_effect=[errors.FloodWaitError(request=users, capture=60), True])
        provider.session.dc_id = 2
        waits = FloodWaits(tmp_path)
        assert await invoke(provider, None, 'read', pack(users), waits=waits) == {
            'rpc_error': 'flood_wait', 'seconds': 60}
        assert (tmp_path/'.holder-flood-waits').stat().st_mode & 0o777 == 0o600
        fresh = FloodWaits(tmp_path)
        assert unpack(await invoke(provider, None, 'read', pack(history), waits=fresh)) is True
        assert (await invoke(provider, None, 'read', pack(users), waits=fresh))['rpc_error'] == 'flood_wait'
        assert provider.await_count == 2

    asyncio.run(scenario())


# spec: ANYM-938
def test_replacement_telegram_reader_resolves_peers_from_holder_without_a_provider_lookup(socket_dir):
    from telethon.sessions import MemorySession

    class Provider:
        def __init__(self):
            self.session = MemorySession()
            self.calls = []
            self.user = types.User(22, access_hash=234, first_name='Fixture')
            self.session.process_entities([self.user])

        async def __call__(self, req):
            self.calls.append(type(req))
            assert isinstance(req, functions.users.GetUsersRequest)
            assert req.id == [types.InputUser(22, 234)]
            return [self.user]

    async def scenario():
        provider = Provider()
        path = socket_dir/'read.sock'
        authorize = AsyncMock(return_value=True)
        server = await serve(path, 'a'*32, authorize=authorize, main=provider, exported=None)

        async def transport(lane, frame, dc):
            return await request(path, 'a'*32, lane, frame, dc)

        async with server:
            client = RemoteTelegramClient(transport)
            assert await client.get_input_entity(types.PeerUser(22)) == types.InputPeerUser(22, 234)
            assert not provider.calls
            assert (await client.get_entity(22)).first_name == 'Fixture'
            fresh = RemoteTelegramClient(transport)
            assert await fresh.get_input_entity(22) == types.InputPeerUser(22, 234)
            assert await fresh.get_input_entity('Fixture') == types.InputPeerUser(22, 234)
            assert provider.calls == [functions.users.GetUsersRequest]
            with pytest.raises(RequestRefused, match='telegram_holder_request_refused'):
                await transport('entities', {'ids': [22]*65}, None)
            with pytest.raises(RequestRefused, match='telegram_holder_request_refused'):
                await transport('entities', {'ids': [True]}, None)
            authorize.return_value = False
            with pytest.raises(RequestRefused, match='telegram_holder_attach_refused'):
                await transport('entities', {'ids': [22]}, None)

    asyncio.run(scenario())


# spec: ANYM-938
def test_dialog_and_group_access_hashes_survive_replacing_the_telegram_consumer(socket_dir):
    from telethon.sessions import MemorySession

    async def scenario():
        path = socket_dir/'read.sock'
        now = datetime.now(timezone.utc)
        channel = types.Channel(15, 'Channel', types.ChatPhotoEmpty(), now, access_hash=678, megagroup=True)
        chat = types.Chat(16, 'Group', types.ChatPhotoEmpty(), 2, now, 1)
        me = types.User(17, is_self=True, bot=False, access_hash=12, first_name='Self')
        dialog = types.Dialog(types.PeerChannel(15), 11, 0, 0, 1, 0, 0, 0, types.PeerNotifySettings())
        packet = types.Message(11, types.PeerChannel(15), date=now, message='fixture')
        main = AsyncMock(side_effect=[
            messages.Dialogs([dialog], [packet], [channel, chat], []),
            messages.Chats([chat]), messages.Chats([channel])])
        main.session = MemorySession()
        server = await serve(path, 'f'*32, authorize=AsyncMock(return_value=True), main=main, exported=None)

        async def transport(lane, frame, dc):
            return await request(path, 'f'*32, lane, frame, dc)

        async with server:
            first = RemoteTelegramClient(transport, me=me)
            assert first._self_id == 17
            assert [d.title async for d in first.iter_dialogs(limit=1)] == ['Channel']
            fresh = RemoteTelegramClient(transport, me=me)
            channel_peer = await fresh.get_input_entity(types.PeerChannel(15))
            assert channel_peer == types.InputPeerChannel(15, 678)
            assert await fresh.get_input_entity(-16) == types.InputPeerChat(16)
            assert main.await_count == 1
            assert (await fresh.get_entity(-16)).title == 'Group'
            assert (await fresh.get_entity(-1000000000015)).title == 'Channel'
            assert main.await_count == 3
            assert main.await_args.args[0].id == [types.InputChannel(15, 678)]
            assert fresh.session.auth_key is None

    asyncio.run(scenario())


# spec: ANYM-938
def test_telegram_reader_never_substitutes_a_cached_group_for_a_user_with_the_same_number():
    async def scenario():
        transport = AsyncMock(return_value=pack([types.InputPeerUser(22, 234)]))
        client = RemoteTelegramClient(transport)
        client.session.process_entities([types.InputPeerChat(22)])
        assert await client.get_input_entity(22) == types.InputPeerUser(22, 234)
        assert await client.get_input_entity(-22) == types.InputPeerChat(22)
        assert await client.get_input_entity(22) == types.InputPeerUser(22, 234)
        transport.assert_awaited_once_with('entities', {'ids': [22]}, None)

    asyncio.run(scenario())
