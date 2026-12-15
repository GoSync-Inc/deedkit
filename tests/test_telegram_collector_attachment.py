"""The production adapter can change without opening credentials or a second provider."""
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telethon import TelegramClient, types
from telethon.sessions import MemorySession

from messaging_service.telegram_collector import configuration, TelethonProvider
from services.telegram_holder.journal import Journal
from services.telegram_holder.lifecycle import Holder
from services.telegram_holder.steps import Steps
from test_telegram_update_journal import message


def config(tmp_path, directory, **changes):
    permit = tmp_path/'permit'
    permit.write_text(json.dumps({'account': 'fixture', 'expected_user_id': 23, 'prior_clients_stopped': True}))
    path = tmp_path/'collector.json'
    path.write_text(json.dumps({'enabled': True, 'account': 'fixture', 'session_holder': True,
                                'holder_socket_directory': str(directory), 'spool_directory': str(tmp_path/'spool'),
                                'permit_file': str(permit), **changes}))
    for f in (permit, path):
        f.chmod(0o600)
    return configuration(path)


# spec: ANYM-940
def test_attached_reader_cannot_fall_back_to_local_credentials(tmp_path):
    cfg, auth = config(tmp_path, tmp_path)
    assert set(auth) == {'expected_user_id'}
    for key in ('credentials_file', 'session_file', 'session_lock_directory'):
        with pytest.raises(ValueError):
            config(tmp_path, tmp_path, **{key: '/must-not-be-read'})
    with pytest.raises(ValueError):
        config(tmp_path, tmp_path, session_holder=False)


# spec: ANYM-940
def test_real_telegram_adapter_replaces_failed_reader_without_ack_or_second_provider(tmp_path, capsys):
    connections = []
    seen = []

    class LocalOnly(TelegramClient):
        def __init__(self):
            super().__init__(MemorySession(), 1, 'fixture', catch_up=True)
            self.session.auth_key = object()
            self.online = False

        def is_connected(self):
            return self.online

        async def connect(self):
            self.online = True
            connections.append(self)
            self.first = asyncio.create_task(self._preprocess_updates(
                [message()], [types.User(17, first_name='source', access_hash=12)], []))

        async def get_me(self):
            return types.User(23, first_name='self', is_self=True, access_hash=11)

        async def disconnect(self):
            self.online = False

    async def exercise(directory):
        session = tmp_path/'test.session'
        session.touch(mode=0o600)
        holder = Holder('fixture', session, directory, None, 23, LocalOnly)
        holder.verify = AsyncMock(return_value=time.monotonic()+60)
        holder.journal = Journal(tmp_path)
        holder.steps = Steps(tmp_path, 'fixture')
        task = asyncio.create_task(holder.run())
        try:
            async with asyncio.timeout(6):
                while not (directory/'control.sock').exists():
                    await asyncio.sleep(.01)
                for epoch in (1, 2):
                    reader = TelethonProvider(*config(tmp_path, directory))
                    state = SimpleNamespace(account='fixture', lease=('reader', epoch),
                                            policy=lambda: {'enabled': True, 'discover_chats': True})
                    reader.bind_state(state)
                    accepted = asyncio.Event()

                    async def capture(event):
                        seen.append((event.id, epoch))
                        accepted.set()

                    reader.subscribe(capture, AsyncMock())
                    reader.holder.captured = lambda: epoch == 2
                    try:
                        await reader.connect()
                        assert reader.verified_self.id == 23
                        if epoch == 2:
                            await reader.holder.confirm()
                        assert reader.client.session.auth_key is None
                        await accepted.wait()
                        if epoch == 1:
                            with pytest.raises(RuntimeError):
                                await reader.wait_disconnected()
                            assert holder.journal.read() is not None
                        else:
                            while holder.journal.read() is not None:
                                await asyncio.sleep(.01)
                    finally:
                        await reader.disconnect()
                    assert len(connections) == 1 and connections[0].online
                    assert holder.generation == 1
                assert seen == [(123, 1), (123, 2)]
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await holder.disconnect()

    with TemporaryDirectory(dir='/tmp') as ipc:
        asyncio.run(exercise(Path(ipc)))
    events = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith('{')]
    assert [event['generation'] for event in events if event['event'] == 'holder.attached'] == [1]
    assert [event['generation'] for event in events if event['event'] == 'holder.provider_connected'] == [1]


# spec: ANYM-938, ANYM-896
@pytest.mark.parametrize('marker,reason', [
    ('current', 'session_window'), ('missing', 'holder_restart'),
    ('stale', 'holder_restart'), ('malformed', 'holder_restart'), ('capture', None),
    ('capture_connection', None),
])
def test_reader_reports_the_generation_and_window_of_a_closed_holder(seeded, tmp_path, monkeypatch, marker, reason):
    from contextlib import asynccontextmanager
    from datetime import datetime, timedelta, timezone
    import os

    from messaging_service import telegram_attached
    from messaging_service.archive import Archive
    from messaging_service.collector_state import CollectorState
    from services.telegram_holder.wire import RequestRefused

    store, _, _ = seeded
    archive = Archive(store)
    archive.register('fixture', 'telegram', 'Synthetic', discover=True)
    state = CollectorState(archive, 'fixture', ('reader', archive.acquire('fixture', 'reader')))
    end = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()

    def status():
        with store.pool.connection() as c:
            return c.execute("SELECT operations FROM collector_health WHERE account='fixture'").fetchone()['operations']

    async def exercise():
        lost = asyncio.Event()

        async def updates(*args, **kwargs):
            await lost.wait()
            if marker == 'capture_connection':
                raise ConnectionError('capture')
            if marker == 'capture':
                raise RequestRefused('telegram_capture_incomplete')
            raise ExceptionGroup('holder', [RequestRefused('telegram_holder_frame_invalid')])

        @asynccontextmanager
        async def attach(*args, **kwargs):
            client = SimpleNamespace(mutation_account='fixture', attached_self=types.User(23, is_self=True),
                                     invoke=AsyncMock(return_value={'generation': 7}), dispatch_next=updates)
            yield SimpleNamespace(client=client, generation=7, updates=True, draining=False)

        monkeypatch.setattr(telegram_attached, 'attach', attach)
        provider = TelethonProvider(*config(tmp_path, tmp_path))
        provider.bind_state(state)
        await provider.connect()
        try:
            await provider.holder.confirm()
            state.phase('connection', 'connected', 'provider_ready')
            connected = status()
            path = tmp_path / '.planned-stop'
            if marker != 'missing':
                path.write_text('{' if marker == 'malformed' else json.dumps(
                    {'reason': 'session_window', 'planned_end': end}))
                if marker == 'stale':
                    os.utime(path, (1, 1))
            lost.set()
            with pytest.raises(RuntimeError, match='^provider_disconnected$') as stopped:
                await provider.wait_disconnected()
            state.connection_failed(str(stopped.value), getattr(stopped.value, 'detail', None))
            holder = status()['holder']
            assert holder['state'] == 'disconnected' and holder['generation'] == 7
            assert holder['code'] == 'provider_disconnected' and holder.get('reason') == reason
            assert holder.get('planned_end') == (end if marker == 'current' else None)
            assert connected['holder']['state'] == 'attached' and connected['holder']['generation'] == 7
            assert status()['connection']['state'] == 'retry_wait'
            assert state.connection_gate()['remaining_seconds'] > 0
            state.phase("connection", "connecting", "collector_starting")
            assert "holder" not in status()
        finally:
            await provider.disconnect()

    asyncio.run(exercise())


# spec: ANYM-938, ANYM-275
def test_replacing_the_lease_retires_the_old_reader_attachment(seeded):
    from messaging_service.archive import Archive
    from messaging_service.collector_state import CollectorState

    store, _, _ = seeded
    archive = Archive(store)
    archive.register('fixture', 'telegram', 'Synthetic', discover=True)
    state = CollectorState(archive, 'fixture', ('reader', archive.acquire('fixture', 'reader')))
    state.telegram_holder = {'state': 'attached', 'generation': 7}
    state.phase('connection', 'connected', 'provider_ready')
    with store.pool.connection() as c:
        c.execute("UPDATE collector_leases SET expires_at=clock_timestamp() WHERE account='fixture'")
    archive.acquire('fixture', 'replacement')
    with store.pool.connection() as c:
        record = c.execute("SELECT operations FROM collector_health WHERE account='fixture'").fetchone()['operations']
    assert record['connection']['state'] == 'connecting'
    assert 'holder' not in record


# spec: ANYM-938, ANYM-896
@pytest.mark.parametrize('reply', [{'error': 'provider_disconnected'}, {'ok': True}, None])
def test_provider_disconnect_survives_the_earlier_close_of_the_data_socket(monkeypatch, reply):
    from services.telegram_holder import attachment
    from services.telegram_holder.local_socket import WIRE, close, read_frame, write_frame
    from services.telegram_holder.wire import RequestRefused
    from messaging_service.telegram_attached import socket_lost

    async def exercise(directory):
        policy_received = asyncio.Event()
        release_reply = asyncio.Event()
        finished = asyncio.Event()

        async def control(reader, writer):
            try:
                await write_frame(writer, dict(wire=WIRE, account='fixture', supported=[1, 1], methods=['read', 'media']))
                await read_frame(reader)
                await write_frame(writer, dict(attachment='fixture', generation=3))
                await read_frame(reader)
                policy_received.set()
                await release_reply.wait()
                if reply is not None:
                    await write_frame(writer, reply)
            finally:
                await close(writer)
                finished.set()

        (directory/'token').write_text('a'*64)
        (directory/'token').chmod(0o600)
        async with await asyncio.start_unix_server(control, path=directory/'control.sock'):
            async with asyncio.timeout(3):
                with pytest.raises(ExceptionGroup) as lost:
                    async with attachment.attach(directory, 'fixture', 'reader', 1, read_policy=lambda: {'enabled': True}):
                        await policy_received.wait()
                        # Holder.conversation tears down the data lane before run posts the control error.
                        release_reply.set()
                        raise RequestRefused('telegram_holder_frame_invalid')
                await finished.wait()
                if reply and 'error' in reply:
                    assert not socket_lost(lost.value)
                    assert any(isinstance(e, RequestRefused) and e.args == ('provider_disconnected',)
                               for e in lost.value.exceptions)
                else:
                    assert socket_lost(lost.value)

    monkeypatch.setattr(attachment, 'KEEPALIVE_SECONDS', .01)
    with TemporaryDirectory(dir='/tmp') as ipc:
        asyncio.run(exercise(Path(ipc)))
