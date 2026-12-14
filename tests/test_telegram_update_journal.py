"""Crash boundaries of the Telegram session owner. All Telegram objects and sessions are local."""
import asyncio
from datetime import datetime, timezone
import json
import time

import pytest
from telethon import TelegramClient, types
from telethon.sessions import MemorySession
from telethon._updates.messagebox import GapError

from services.telegram_holder.journal import Journal, install_capture
from services.telegram_holder.wire import RequestRefused

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def policy(**changes):
    return dict({'version': 1, 'expires_at': time.time()+45, 'enabled': True, 'discover': True,
                 'include': [], 'exclude': []}, **changes)


def message(peer=17, pts=11):
    return types.UpdateShortMessage(123, peer, 'fixture', pts, 1, NOW)


# spec: ANYM-939
def test_restart_between_dispatch_and_ack_preserves_order_entities_and_watermark(tmp_path):
    updates = Journal(tmp_path)
    updates.append(message(), [types.User(17, first_name='Test')], [], policy())
    updates.append(message(19), [], [], policy())
    first = updates.read()
    assert first['seq'] == 1 and first['version'] == 1
    update = Journal.decode(first)
    assert update.user_id == 17 and update._entities[17].first_name == 'Test'
    replacement = Journal(tmp_path)
    assert replacement.read() == first
    with pytest.raises(RequestRefused):
        replacement.ack(2)
    replacement.ack(1)
    replacement.ack(1)
    assert Journal(tmp_path).read()['seq'] == 2
    replacement.ack(2)
    assert not list(tmp_path.rglob('*.json'))
    fresh = Journal(tmp_path)
    assert fresh.read() is None
    fresh.append(message(21), [], [], policy(version=3))
    assert fresh.read()['seq'] == 3


# spec: ANYM-939
def test_crash_during_trim_cannot_redeliver_an_acknowledged_update(tmp_path, monkeypatch):
    updates = Journal(tmp_path)
    updates.append(message(), [], [], policy())
    monkeypatch.setattr(updates.queue, 'discard', lambda name: (_ for _ in ()).throw(OSError()))
    with pytest.raises(OSError):
        updates.ack(1)
    assert Journal(tmp_path).read() is None
    assert not list(tmp_path.rglob('*.json'))


# spec: ANYM-939
def test_exclusions_and_unidentified_updates_never_reach_disk(tmp_path):
    updates = Journal(tmp_path)
    rules = policy(discover=False, include=['17', '18'], exclude=['18'])
    for update in [message(18), message(19), types.UpdateShortChatMessage(2, 17, 10, 'secret', 1, 1, NOW),
                   types.UpdateReadChannelInbox(42, 1, 1, 4), types.UpdateConfig()]:
        updates.append(update, [], [], rules)
    assert updates.unidentified == 1 and updates.read() is None
    with pytest.raises(RequestRefused, match='expired'):
        updates.append(message(), [], [], policy(expires_at=time.time()-1))
    updates.append(message(), [types.User(17, first_name='ok'), types.User(18, first_name='excluded')], [], rules)
    assert list(Journal.decode(updates.read())._entities) == [17]
    assert len(list(tmp_path.rglob('*.json'))) == 1


# spec: ANYM-939
def test_telegram_journal_detects_missing_or_tampered_records(tmp_path):
    updates = Journal(tmp_path)
    updates.append(message(), [], [], policy())
    updates.append(message(18), [], [], policy())
    files = sorted(tmp_path.rglob('*.json'), key=lambda f: json.loads(f.read_text())['seq'])
    files[0].unlink()
    with pytest.raises(RequestRefused, match='journal'):
        Journal(tmp_path)
    files[1].write_text('{}')
    with pytest.raises(RequestRefused, match='journal'):
        Journal(tmp_path)


# spec: ANYM-939
def test_real_message_box_saves_only_journaled_state_even_on_disconnect(tmp_path, monkeypatch):
    async def exercise():
        journal = Journal(tmp_path)
        client = TelegramClient(MemorySession(), 1, 'fixture', catch_up=True)
        box = client._message_box
        box.set_state(types.updates.State(10, 7, NOW, 4, 0))
        box.try_set_channel_state(42, 39)
        install_capture(client, journal, policy)
        pending = []
        users, chats = box.process_updates(message(), client._mb_entity_cache, pending)
        assert pending and pending[0].pts == 11
        await client._save_states_and_entities()
        assert client.session.get_update_state(0).pts == 10
        assert await client._preprocess_updates(pending, users, chats) == []
        await client._save_states_and_entities()
        assert client.session.get_update_state(0).pts == 11
        assert journal.read()['seq'] == 1
        pending = []
        users, chats = box.process_updates(message(17, 12), client._mb_entity_cache, pending)
        def fail(*args):
            raise OSError('full')
        monkeypatch.setattr(journal.queue, 'put', fail)
        with pytest.raises(OSError):
            await client._preprocess_updates(pending, users, chats)
        await client.disconnect()
        saved = client.session.get_update_state(0)
        assert (saved.pts, saved.qts, saved.seq) == (11, 7, 4)
        assert client.session.get_update_state(42).pts == 39
        fresh = TelegramClient(client.session, 1, 'fixture', catch_up=True)
        fresh._message_box.set_state(saved)
        restarted = Journal(tmp_path)
        restarted.ack(1)
        install_capture(fresh, restarted, policy)
        with pytest.raises(GapError):
            fresh._message_box.process_updates(types.UpdatesTooLong(), fresh._mb_entity_cache, [])
        request = fresh._message_box.get_difference()
        assert request.pts == 11
        missed = types.Message(124, types.PeerUser(17), date=NOW, message='after disk failure')
        diff = types.updates.Difference([missed], [], [], [], [], types.updates.State(12, 7, NOW, 5, 0))
        batch = fresh._message_box.apply_difference(diff, fresh._mb_entity_cache)
        await fresh._save_states_and_entities()
        assert fresh.session.get_update_state(0).pts == 11
        await fresh._preprocess_updates(*batch)
        assert Journal.decode(restarted.read()).message.id == 124
        await fresh.disconnect()
        assert fresh.session.get_update_state(0).pts == 12
    asyncio.run(exercise())


# spec: ANYM-939
def test_full_spool_allows_signaling_and_rechecks_policy_before_waking(tmp_path):
    async def exercise():
        journal = Journal(tmp_path, max_entries=1)
        rules = policy()
        journal.append(message(), [], [], rules)
        waiting = asyncio.create_task(journal.capture(message(18), [], [], lambda: rules))
        await asyncio.sleep(0)
        assert not waiting.done()
        signal = types.UpdatePhoneCallSignalingData(17, b'frame')
        await asyncio.wait_for(journal.capture(signal, [], [], lambda: rules), 1)
        rules.update(version=2, exclude=['18'])
        journal.ack(1)
        await asyncio.wait_for(waiting, 1)
        assert Journal.decode(journal.read()).data == b'frame'
        journal.ack(2)
        assert journal.read() is None
    asyncio.run(exercise())


# spec: ANYM-939
def test_telegram_journal_stops_advancing_at_a_persistent_capacity_limit(tmp_path):
    async def exercise():
        journal = Journal(tmp_path, max_entries=1)
        journal.append(message(), [], [], policy())
        with pytest.raises(RequestRefused, match='journal_full'):
            await journal.capture(message(18), [], [], policy, timeout=0.01)
        assert journal.full and journal.tail == 1
        replacement = Journal(tmp_path, max_entries=1)
        assert replacement.full
        replacement.ack(1)
        assert not replacement.full
        assert not Journal(tmp_path, max_entries=1).full
    asyncio.run(exercise())


# spec: ANYM-939
def test_update_delivery_requires_attachment_and_durable_capture_before_ack(tmp_path):
    from services.telegram_holder.local_socket import request, serve
    from services.telegram_holder.remote import RemoteTelegramClient
    from tempfile import TemporaryDirectory
    from pathlib import Path
    from unittest.mock import AsyncMock

    async def exercise(directory):
        journal = Journal(tmp_path)
        journal.append(message(), [types.User(17, first_name='Fixture')], [], policy())
        key = 'x'*32
        authorize = AsyncMock(return_value=True)
        path = directory / 'read.sock'
        def connect():
            return RemoteTelegramClient(lambda lane, frame, dc: request(path, key, lane, frame, dc))
        async with await serve(path, key, authorize=authorize, main=None, exported=None, journal=journal):
            with pytest.raises(RequestRefused, match='out_of_order'):
                await request(path, key, 'updates', {'ack': 1}, None)
            with pytest.raises(RequestRefused, match='token_invalid'):
                await request(path, 'z'*32, 'updates', {'after_seq': 0}, None)
            with pytest.raises(OSError):
                await connect().consume_update(AsyncMock(side_effect=OSError('capture failed')))
            assert journal.read()['seq'] == 1
            capture = AsyncMock(return_value=True)
            authorize.return_value = False
            with pytest.raises(RequestRefused, match='attach_refused'):
                await connect().consume_update(capture)
            authorize.return_value = True
            assert await connect().consume_update(capture)
            capture.assert_awaited_once()
            assert capture.call_args.args[0]._entities[17].first_name == 'Fixture'
            assert journal.read() is None
    with TemporaryDirectory(dir='/tmp') as ipc:
        asyncio.run(exercise(Path(ipc)))


# spec: ANYM-939
def test_first_connect_and_replacement_dispatch_only_durable_updates_in_one_generation(tmp_path):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from unittest.mock import AsyncMock
    from telethon import events
    from services.telegram_holder.attachment import attach
    from services.telegram_holder.lifecycle import Holder

    connected = []
    captured = []
    class SyntheticTelegram(TelegramClient):
        def __init__(self):
            super().__init__(MemorySession(), 1, 'fixture', catch_up=True)
            self.session.auth_key = object()
            self.online = False

        def is_connected(self):
            return self.online

        async def connect(self):
            self.online = True
            connected.append(self)
            self.first = asyncio.create_task(self._preprocess_updates(
                [message()], [types.User(17, first_name='source', access_hash=12)], []))

        async def get_me(self):
            return types.User(23, first_name='self', is_self=True, access_hash=11)

        async def disconnect(self):
            self.online = False

    async def exercise(directory):
        session = tmp_path/'test.session'
        session.touch(mode=0o600)
        holder = Holder('fixture', session, directory, None, 23, SyntheticTelegram)
        holder.verify = AsyncMock(return_value=time.monotonic()+60)
        holder.journal = Journal(tmp_path)
        task = asyncio.create_task(holder.run())
        try:
            async with asyncio.timeout(5):
                while not (directory/'control.sock').exists():
                    await asyncio.sleep(.01)
            assert not connected
            def rules():
                return {'enabled': True, 'discover_chats': True, 'exclude_chats': []}
            async with attach(directory, 'fixture', 'one', 1, read_policy=rules) as before:
                assert before.generation == 1 and before.updates
                await connected[0].first
                async def broken(event):
                    raise OSError('fixture spool unavailable')
                before.client.add_event_handler(broken, events.NewMessage())
                with pytest.raises(OSError):
                    await before.client.dispatch_next(lambda: True)
            assert holder.journal.read()['seq'] == 1
            await asyncio.sleep(.03)
            async with attach(directory, 'fixture', 'two', 2, read_policy=rules) as after:
                assert after.generation == before.generation
                async def record(event):
                    captured.append((event.id, event.sender.first_name))
                after.client.add_event_handler(record, events.NewMessage())
                assert await after.client.dispatch_next(lambda: True)
                assert holder.journal.read() is None
                assert captured == [(123, 'source')]
                assert len(connected) == 1
                assert after.client.session.auth_key is None
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await holder.disconnect()
    with TemporaryDirectory(dir='/tmp') as ipc:
        asyncio.run(exercise(Path(ipc)))


# spec: ANYM-939
def test_channel_fetch_observations_follow_journal_order_before_the_message(tmp_path):
    from types import SimpleNamespace
    from telethon._updates.messagebox import State
    from messaging_service.envelope import stable_id
    from services.telegram_holder.remote import RemoteTelegramClient
    from services.telegram_holder.journal import Delivery
    from unittest.mock import AsyncMock, Mock

    async def exercise():
        journal = Journal(tmp_path)
        client = TelegramClient(MemorySession(), 1, 'fixture')
        install_capture(client, journal, policy, account='test')
        box = client._message_box
        box.map[42] = State(pts=5, deadline=asyncio.get_running_loop().time()-1)
        box.next_deadline = 42
        box.check_deadlines()
        cache = SimpleNamespace(self_bot=False, get=lambda key: SimpleNamespace(id=key, hash=99),
                                extend=lambda users, chats: None)
        request = box.get_channel_difference(cache)
        item = types.Message(124, types.PeerChannel(42), date=NOW, message='fixture text')
        response = types.updates.ChannelDifference(final=True, pts=8, new_messages=[item],
                                                   other_updates=[], chats=[], users=[])
        batch = box.apply_channel_difference(request, response, cache)
        assert box.session_state()[1][42] == 5
        await client._preprocess_updates(*batch)
        assert box.session_state()[1][42] == 8
        delivery = Delivery(journal)
        async def invoke(lane, entry, dc):
            assert lane == 'updates'
            return await delivery.request(entry, AsyncMock(return_value=True))
        remote = RemoteTelegramClient(invoke)
        observer = SimpleNamespace(record_read_gap=AsyncMock(), channel_event=Mock())
        assert await remote.dispatch_next(lambda: True, observer=observer)
        observer.record_read_gap.assert_awaited_once()
        assert await remote.dispatch_next(lambda: True, observer=observer)
        event = observer.channel_event.call_args.args[0]
        assert event['chat'] == stable_id('chat', 'test', '-1000000000042')
        assert event['trigger'] == 'timeout' and event['messages'] == 1
        assert 'fixture text' not in json.dumps(event)
        assert Journal.decode(journal.read()).message.id == 124
    asyncio.run(exercise())


# spec: ANYM-939
def test_expired_policy_and_identity_check_protect_updates_arriving_during_connect(tmp_path):
    async def exercise():
        journal = Journal(tmp_path)
        rules = policy()
        client = TelegramClient(MemorySession(), 1, 'fixture')
        box = client._message_box
        box.set_state(types.updates.State(10, 7, NOW, 4, 0))
        verified = asyncio.Event()
        install_capture(client, journal, lambda: rules, verified=verified)
        pending = []
        users, chats = box.process_updates(message(), client._mb_entity_cache, pending)
        task = asyncio.create_task(client._preprocess_updates(pending, users, chats))
        await asyncio.sleep(0)
        assert not task.done() and journal.read() is None
        rules.update(expires_at=time.time()-1)
        verified.set()
        with pytest.raises(RequestRefused, match='expired'):
            await task
        await client.disconnect()
        assert client.session.get_update_state(0).pts == 10
        assert journal.read() is None
    asyncio.run(exercise())


# spec: ANYM-939
def test_recovered_full_journal_drains_before_reconnecting_the_provider(tmp_path):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from unittest.mock import AsyncMock
    from services.telegram_holder.attachment import attach
    from services.telegram_holder.lifecycle import Holder
    from services.telegram_holder.storage import private_write

    async def exercise(directory):
        session = tmp_path/'test.session'
        session.touch(mode=0o600)
        def client():
            pytest.fail('must not dial before the queue drains')
        holder = Holder('fixture', session, directory, None, 23, client)
        holder.verify = AsyncMock(return_value=time.monotonic()+60)
        journal = Journal(tmp_path, max_entries=2)
        for peer in (17, 18):
            journal.append(message(peer), [], [], policy())
        private_write(journal.blocked, 'journal_full')
        holder.journal = Journal(tmp_path, max_entries=2)
        task = asyncio.create_task(holder.run())
        try:
            async with asyncio.timeout(5):
                while not (directory/'control.sock').exists():
                    await asyncio.sleep(.01)
            async with attach(directory, 'fixture', 'one', 1, read_policy=lambda: {'enabled': True, 'discover_chats': True}) as before:
                assert before.draining and before.updates
                capture = AsyncMock(return_value=True)
                assert await before.client.consume_update(capture)
                assert holder.journal.full
                assert await before.client.consume_update(capture)
                assert not holder.journal.full
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await holder.disconnect()
    with TemporaryDirectory(dir='/tmp') as ipc:
        asyncio.run(exercise(Path(ipc)))


# spec: ANYM-939
def test_mixed_telegram_batch_signals_bypass_a_blocked_message_without_advancing_the_cursor(tmp_path):
    async def exercise():
        journal = Journal(tmp_path, max_entries=1)
        rules = policy()
        journal.append(message(12, 10), [], [], rules)
        client = TelegramClient(MemorySession(), 1, 'fixture')
        box = client._message_box
        box.set_state(types.updates.State(10, 7, NOW, 4, 0))
        install_capture(client, journal, lambda: rules)
        updates = []
        users, chats = box.process_updates(message(17, 11), client._mb_entity_cache, updates)
        updates.extend([types.UpdatePhoneCallSignalingData(17, b'first'),
                        message(22, 12), types.UpdatePhoneCallSignalingData(17, b'second')])
        pending = asyncio.create_task(client._preprocess_updates(updates, users, chats))
        try:
            await asyncio.sleep(0)
            assert not pending.done() and journal.tail == 3
            await client._save_states_and_entities()
            assert client.session.get_update_state(0).pts == 10
            recovered = Journal(tmp_path, max_entries=1)
            assert [Journal.decode(recovered._load(recovered.pending[i])).data for i in (2, 3)] == [b'first', b'second']
            rules.update(version=2, exclude=['22'])
            journal.ack(1)
            assert await asyncio.wait_for(pending, 1) == []
            for seq, frame in enumerate((b'first', b'second'), 2):
                assert Journal.decode(journal.read()).data == frame
                journal.ack(seq)
            assert journal.read()['version'] == 2 and Journal.decode(journal.read()).user_id == 17
            journal.ack(4)
            assert journal.read() is None
            await client._save_states_and_entities()
            assert client.session.get_update_state(0).pts == 11
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await client.disconnect()

    asyncio.run(exercise())


# spec: ANYM-939
def test_mixed_telegram_batch_preserves_arrival_order_when_space_is_available(tmp_path):
    async def exercise():
        journal = Journal(tmp_path, max_entries=2)
        client = TelegramClient(MemorySession(), 1, 'fixture')
        install_capture(client, journal, policy)
        updates = [message(), types.UpdatePhoneCallSignalingData(17, b'frame'), message(18)]
        assert await client._preprocess_updates(updates, [], []) == []
        for seq, original in enumerate(updates, 1):
            assert bytes(Journal.decode(journal.read())) == bytes(original)
            journal.ack(seq)
        assert journal.read() is None
        await client.disconnect()

    asyncio.run(exercise())


# spec: ANYM-939, ANYM-940
def test_mixed_batch_reaches_only_the_active_broker_in_order_over_the_holder_socket(tmp_path):
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from telethon import events
    from services.calls.telegram_broker import SessionBroker, unpack
    from services.telegram_holder.local_socket import request, serve
    from services.telegram_holder.remote import RemoteTelegramClient

    async def exercise(directory):
        journal = Journal(tmp_path, max_entries=1)
        journal.append(message(), [], [], policy())
        socket = directory / 'read.sock'
        key = 'z'*32
        client = RemoteTelegramClient(lambda lane, frame, dc: request(socket, key, lane, frame, dc))
        broker = SessionBroker(SimpleNamespace(client=client), directory/'broker.sock', 'test')
        writer = Mock(drain=AsyncMock())
        broker.current = {'call': types.InputPhoneCall(17, 3), 'writer': writer, 'write_lock': asyncio.Lock()}
        client.add_event_handler(broker._update, events.Raw())
        batch = [message(18), types.UpdatePhoneCallSignalingData(17, b'first'),
                 types.UpdatePhoneCallSignalingData(19, b'unrelated'), types.UpdatePhoneCallSignalingData(17, b'last')]
        async with await serve(socket, key, authorize=AsyncMock(return_value=True), main=None, exported=None,
                               journal=journal):
            pending = asyncio.create_task(journal.capture_batch(batch, [], [], policy))
            try:
                await asyncio.sleep(0)
                assert journal.tail == 4
                for _ in range(5):
                    assert await client.dispatch_next(lambda: True)
                await asyncio.wait_for(pending, 1)
                assert journal.acked == journal.tail == 5
                assert [unpack(json.loads(call.args[0])['update']).data
                        for call in writer.write.call_args_list] == [b'first', b'last']
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    with TemporaryDirectory(dir='/tmp') as ipc:
        asyncio.run(exercise(Path(ipc)))
