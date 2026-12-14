"""Synthetic dispatch, crash and reconnect tests against the pinned sender."""
import asyncio
from collections import defaultdict
import logging
from unittest.mock import AsyncMock

import pytest
from telethon import functions, types
from telethon.network import MTProtoSender
from telethon.network.requeststate import RequestState

from services.telegram_holder.wire import RequestRefused, pack


def send(text='example'):
    return functions.messages.SendMessageRequest(types.InputPeerSelf(), text, random_id=17)


# spec: ANYM-940
def test_holder_durable_reservation_precedes_dispatch_and_survives_lost_reply(tmp_path):
    from services.telegram_holder.steps import Steps, envelope

    async def scenario():
        steps = Steps(tmp_path, 'tg')
        key = envelope('tg', 'outgoing', '41', 1, send())
        started = asyncio.Event()
        release = asyncio.Event()

        async def wait(request):
            started.set()
            await release.wait()
            return True

        provider = AsyncMock(side_effect=wait)
        assert steps.receipt(key) == {'state': 'not_attempted'}
        task = asyncio.create_task(steps.run(provider, key))
        await started.wait()
        assert await steps.run(provider, key) == {'state': 'pending'}
        with pytest.raises(RequestRefused, match='step_payload_mismatch'):
            await steps.run(provider, envelope('tg', 'outgoing', '41', 1, send('changed')))
        release.set()
        assert (await task) == {'state': 'answered', 'outcome': pack(True)}
        restored = Steps(tmp_path, 'tg')
        assert await restored.run(provider, key) == restored.receipt(key) == task.result()
        assert provider.await_count == 1
        with pytest.raises(RequestRefused, match='step_invalid'):
            await restored.run(provider, dict(key, account='other'))
        read = functions.users.GetUsersRequest([types.InputUserSelf()])
        with pytest.raises(RequestRefused, match='step_invalid'):
            await restored.run(provider, envelope('tg', 'operation', '1', 1, read))

    asyncio.run(scenario())


# spec: ANYM-940
@pytest.mark.parametrize('failure', ['disconnect', 'cancel', 'timeout'])
@pytest.mark.parametrize('kind', ['outgoing', 'operation', 'press'])
def test_holder_never_requeues_an_inflight_mutation(kind, failure, tmp_path):
    from services.telegram_holder.steps import Steps, envelope

    async def scenario():
        request = {
            'press': functions.messages.GetBotCallbackAnswerRequest(types.InputPeerSelf(), 23, data=b'x'),
            'operation': functions.messages.HideChatJoinRequestRequest(types.InputPeerSelf(), types.InputUserSelf()),
            'outgoing': send(),
        }[kind]
        provider = AsyncMock()
        sender = MTProtoSender(None, loggers=defaultdict(lambda: logging.getLogger('synthetic')))
        provider._sender = sender
        sender._user_connected, sender._connection = True, AsyncMock()
        sender._connect = AsyncMock()
        sender._send_loop_handle = asyncio.create_task(asyncio.sleep(0))
        sender._recv_loop_handle = asyncio.create_task(asyncio.sleep(0))
        started = asyncio.Event()

        async def dispatch(req):
            state = RequestState(req)
            state.msg_id = 1
            sender._pending_state[1] = state
            started.set()
            if failure == 'disconnect':
                await sender._reconnect(ConnectionError('lost'))
            return await state.future

        provider.side_effect = dispatch
        steps = Steps(tmp_path, 'tg')
        key = envelope('tg', kind, '99', 1, request)
        task = asyncio.create_task(steps.run(provider, key, timeout=.05 if failure == 'timeout' else 2))
        await asyncio.wait_for(started.wait(), 1)
        if failure == 'cancel':
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            assert await task == {'state': 'unknown'}
        assert not sender._pending_state and not sender._send_queue._deque
        assert '_reconnect' not in sender.__dict__
        assert await Steps(tmp_path, 'tg').run(provider, key) == {'state': 'unknown'}
        assert provider.await_count == 1

    asyncio.run(scenario())


# spec: ANYM-940
def test_holder_step_journal_fails_closed_across_crashes(tmp_path, monkeypatch):
    from services.telegram_holder import steps

    async def scenario():
        provider = AsyncMock(return_value=True)
        store = steps.Steps(tmp_path, 'tg')
        key = steps.envelope('tg', 'outgoing', '1', 1, send())
        write = steps.private_write
        with monkeypatch.context() as patch:
            patch.setattr(steps, 'private_write', lambda *args: (_ for _ in ()).throw(OSError()))
            with pytest.raises(OSError):
                await store.run(provider, key)
        assert provider.await_count == 0

        def lose_outcome(path, content):
            if path.exists():
                raise OSError()
            write(path, content)

        monkeypatch.setattr(steps, 'private_write', lose_outcome)
        assert await store.run(provider, key) == {'state': 'unknown'}
        monkeypatch.undo()
        assert await steps.Steps(tmp_path, 'tg').run(provider, key) == {'state': 'unknown'}
        assert provider.await_count == 1

    asyncio.run(scenario())


# spec: ANYM-940
def test_holder_socket_step_scope_and_resuming_a_batch_after_a_lost_reply():
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from services.telegram_holder.local_socket import request, serve
    from services.telegram_holder.remote import RemoteTelegramClient
    from services.telegram_holder.steps import Steps

    async def scenario(root):
        provider = AsyncMock(return_value=True)
        path = root / 'holder.sock'
        token = 'a' * 32
        seen = []
        lost = True

        async def transport(lane, frame, dc):
            nonlocal lost
            reply = await request(path, token, lane, frame, dc)
            seen.append((lane, frame['step']))
            if lost and frame['step'] == 2:
                lost = False
                raise ConnectionError('response lost after dispatch')
            return reply

        def decision(user):
            return functions.messages.HideChatJoinRequestRequest(
                types.InputPeerSelf(), types.InputUser(user, 57), approved=True)

        async def batch():
            client = RemoteTelegramClient(transport, mutation_account='tg')
            with pytest.raises(RequestRefused):
                await client(decision(14))
            with client.job('operation', 19):
                for user in (14, 15):
                    assert await client(decision(user)) is True

        server = await serve(path, token, authorize=AsyncMock(return_value=True), main=provider,
                             exported=None, steps=Steps(root, 'tg'))
        async with server:
            await batch()
            await batch()
            assert seen == [('mutation', 1), ('mutation', 2), ('receipt', 2),
                            ('mutation', 1), ('mutation', 2)]
            assert provider.await_count == 2

    with TemporaryDirectory() as directory:
        asyncio.run(scenario(Path(directory)))


# spec: ANYM-940
def test_outgoing_holder_uses_the_database_row_after_the_governor_and_reads_a_lost_receipt(tmp_path):
    from messaging_service.telegram_collector import TelethonProvider
    from services.telegram_holder.remote import RemoteTelegramClient
    from services.telegram_holder.steps import Steps

    async def scenario():
        provider = TelethonProvider.__new__(TelethonProvider)
        steps = Steps(tmp_path, 'tg')
        actions = []

        async def reply(req):
            actions.append(('wire', req.message))
            return types.UpdateShortSentMessage(57, 12, 1, None, out=True)

        async def transport(lane, frame, dc):
            actions.append((lane, frame['kind'], frame['row_id'], frame['step']))
            if lane == 'receipt':
                return steps.receipt(frame)
            await steps.run(AsyncMock(side_effect=reply), frame)
            raise ConnectionError('lost after sending')

        client = RemoteTelegramClient(transport, mutation_account='tg', me=types.User(7, access_hash=15))
        client.session.process_entities([types.User(17, access_hash=19)])
        provider.client = client

        async def preflight():
            actions.append('preflight')

        receipt = await provider.send_text({'id': 'db-row', 'request_id': 'other', 'body': 'fixture',
                                            'provider_chat': '17', 'expires_at': 4102444800, '_preflight': preflight})
        assert receipt['provider_message_id'] == '57'
        assert actions == ['preflight', ('mutation', 'outgoing', 'db-row', 1), ('wire', 'fixture'),
                           ('receipt', 'outgoing', 'db-row', 1)]

    asyncio.run(scenario())


# spec: ANYM-940
def test_call_broker_binds_signaling_to_the_call_row_and_keeps_its_allowlist(tmp_path):
    from tempfile import TemporaryDirectory
    from pathlib import Path
    from types import SimpleNamespace
    from services.calls.telegram_broker import BrokerClient, BrokerError, SessionBroker
    from services.telegram_holder.remote import RemoteTelegramClient
    from services.telegram_holder.steps import Steps

    async def scenario(path):
        provider = AsyncMock(return_value=True)
        store = Steps(tmp_path, 'tg')
        seen = []

        async def invoke(lane, frame, dc):
            seen.append((frame['kind'], frame['row_id'], frame['step']))
            return await store.run(provider, frame)

        async def rpc(operation, phase):
            return await operation()

        client = RemoteTelegramClient(invoke, mutation_account='tg')
        broker = SessionBroker(SimpleNamespace(client=client, rpc=rpc, expected_user_id=1), path, 'fixture')
        await broker.start()
        try:
            worker = BrokerClient(path, 'fixture', 17)
            worker.call_row = 'call-17'
            await worker.connect()
            try:
                with pytest.raises(BrokerError):
                    await worker._call(None, send())
                assert await worker._call(None, functions.messages.GetDhConfigRequest(0, 256)) is True
                assert seen == [('call', 'call-17', 1)]
            finally:
                await worker.close()
        finally:
            await broker.close()

    with TemporaryDirectory() as d:
        asyncio.run(scenario(Path(d) / 'broker.sock'))


# spec: ANYM-940
def test_holder_keeps_callback_refusal_distinct_from_unknown_or_submitted(tmp_path):
    from telethon import errors
    from services.telegram_holder.remote import RemoteTelegramClient
    from services.telegram_holder.steps import Steps

    async def scenario():
        steps = Steps(tmp_path, 'tg')
        provider = AsyncMock(side_effect=errors.DataInvalidError(request=None))

        async def transport(lane, frame, dc):
            return await steps.run(provider, frame)

        client = RemoteTelegramClient(transport, mutation_account='tg')
        for _ in range(2):
            with client.job('press', 'row-1'), pytest.raises(errors.DataInvalidError):
                await client(functions.messages.GetBotCallbackAnswerRequest(types.InputPeerSelf(), 12, data=b'x'))
        assert provider.await_count == 1

    asyncio.run(scenario())


# spec: ANYM-940, ANYM-242
@pytest.mark.parametrize('failure', ['lost_response', 'provider_disconnect', 'refusal'])
def test_remote_interrupted_batch_keeps_individual_outcomes_and_never_resends(failure, tmp_path):
    from telethon import errors
    from messaging_service.telegram_collector import TelethonProvider
    from services.telegram_holder.remote import RemoteTelegramClient
    from services.telegram_holder.steps import Steps
    from test_telegram_operations import SUPERGROUP, job

    async def scenario():
        dispatched, frames = [], []
        steps = Steps(tmp_path, 'tg')

        async def provider(request):
            user = request.user_id.user_id
            dispatched.append(user)
            if user == 202:
                if failure == 'provider_disconnect':
                    raise ConnectionError()
                if failure == 'refusal':
                    raise errors.HideRequesterMissingError(request)
            return True

        async def transport(lane, frame, dc):
            if lane == 'receipt':
                return steps.receipt(frame)
            assert lane == 'mutation'
            frames.append(frame)
            response = await steps.run(provider, frame)
            if frame['step'] == 2 and failure == 'lost_response':
                raise ConnectionError()
            return response

        client = RemoteTelegramClient(transport, mutation_account='tg', me=types.User(7, access_hash=15))
        client.session.process_entities([types.Channel(100, 'fixture', None, None, access_hash=1, megagroup=True),
                                         *(types.User(uid, access_hash=57) for uid in (201, 202, 203))])
        adapter = TelethonProvider.__new__(TelethonProvider)
        adapter.client, adapter.verified_self, adapter.governor = client, '7', None
        task = job('approve_join_requests', {'user_ids': ['201', '202', '203']},
                   provider_chat=SUPERGROUP, id=101, request_id='not-a-row')
        result = await adapter.execute_operation(task)
        unknown = failure == 'provider_disconnect'
        assert result['outcome'] == ('unknown' if unknown else 'confirmed'), result
        middle = {'lost_response': 'applied', 'provider_disconnect': 'unknown', 'refusal': 'refused'}[failure]
        rows = result['data']['results']
        assert [(r['id'], r['state']) for r in rows] == [
            ('201', 'applied'), ('202', middle), ('203', 'not_attempted' if unknown else 'applied')]
        if failure == 'refusal':
            assert rows[1]['provider_code'] == 'HIDE_REQUESTER_MISSING'
        expected = [201, 202] if unknown else [201, 202, 203]
        assert [(f['kind'], f['row_id'], f['step']) for f in frames] == [
            ('operation', '101', n) for n in range(1, len(expected) + 1)]
        restored = Steps(tmp_path, 'tg')
        for frame in frames:
            assert await restored.run(provider, frame) == steps.receipt(frame)
        assert dispatched == expected

    asyncio.run(scenario())


# spec: ANYM-940, ANYM-242
def test_remote_join_refusal_codes_match_the_operation_contract():
    from messaging_service.telegram_operations import JOIN_REFUSAL_ERRORS
    from services.telegram_holder.requests import JOIN_ERRORS

    assert {error: code for code, error in JOIN_ERRORS.items()} == JOIN_REFUSAL_ERRORS
