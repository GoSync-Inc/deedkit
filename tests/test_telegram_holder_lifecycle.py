"""Replace a read consumer while the holder owns the only synthetic Telegram connection."""
import asyncio
from contextlib import contextmanager
import json
import multiprocessing
import os
from pathlib import Path
import signal
import socket
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from telethon import functions, types

from messaging_service import session_claim
from messaging_service.archive import Archive
from messaging_service.collector_state import CollectorState, session_lock
from services.telegram_holder.attachment import attach
from services.telegram_holder.__main__ import main
from test_session_holder_role import drop, group, login
from services.telegram_holder.wire import RequestRefused

ACCOUNT = 'telegram-demo'


class SyntheticClient:
    """Telethon's holder-facing surface. All network observations belong to this process."""
    def __init__(self, events):
        self.session = SimpleNamespace(auth_key=object())
        self.events = events
        self.connected = False

    def record(self, event):
        with self.events.open('a') as stream:
            print(os.getpid(), event, file=stream)

    async def connect(self):
        assert not self.connected
        self.connected = True
        self.record('connect')

    async def get_me(self):
        assert self.connected
        return types.User(17, first_name='Fixture')

    async def __call__(self, req):
        assert isinstance(req, functions.users.GetUsersRequest)
        self.record('read')
        return [await self.get_me()]

    async def disconnect(self):
        self.connected = False
        self.record('disconnect')

    def is_connected(self):
        return self.connected


def holder_process(root):
    def fake_client(session, api_id, api_hash, **settings):
        assert Path(session) == root/'sessions'/'test.session'
        assert settings['receive_updates'] is False and settings['auto_reconnect'] is False
        return SyntheticClient(root/'events')

    main(['--account', ACCOUNT, '--session', str(root/'sessions'/'test.session'),
          '--socket-directory', str(root/'ipc'), '--database-url-file', str(root/'holder.dsn'),
          '--credentials-file', str(root/'credentials'), '--permit-file', str(root/'permit'),
          '--lock-directory', str(root/'locks')], client_type=fake_client)


def collector_process(directory, owner, epoch, dsn, pipe):
    async def collect():
        with ConnectionPool(dsn, min_size=1, max_size=2, kwargs={'row_factory': dict_row}) as pool:
            state = CollectorState(Archive(SimpleNamespace(pool=pool)), ACCOUNT, (owner, epoch))
            async with attach(directory, ACCOUNT, owner, epoch, read_policy=state.policy) as consumer:
                me = await consumer.client.get_me()
                assert consumer.client.session.auth_key is None
                pipe.send((os.getpid(), consumer.generation, me.id))
                await asyncio.to_thread(pipe.recv)
    asyncio.run(collect())


@contextmanager
def process(target, *args):
    child = multiprocessing.get_context('spawn').Process(target=target, args=args)
    child.start()
    try:
        yield child
    finally:
        if child.is_alive():
            child.terminate()
        child.join(5)
        if child.is_alive():
            child.kill()
            child.join(5)
        child.close()


def until(check):
    deadline = time.monotonic() + 10
    while not check():
        assert time.monotonic() < deadline, 'holder did not reach the expected state'
        time.sleep(.02)


@pytest.fixture
def fixture_home(seeded):
    if not hasattr(socket, 'SO_PEERCRED'):
        pytest.skip('Linux holder peer credentials')
    store, _, _ = seeded
    Archive(store).register(ACCOUNT, 'telegram', 'fixture', discover=True)
    group(store)
    password = 'fixture-' + uuid4().hex
    role = login(store, ACCOUNT, password=password)
    try:
        with TemporaryDirectory(prefix='th') as tmp:
            root = Path(tmp)
            for name in ('ipc', 'sessions', 'locks'):
                (root/name).mkdir(mode=0o700)
            (root/'sessions'/'test.session').touch(mode=0o600)
            for name, value in {
                'holder.dsn': make_conninfo(store.pool.conninfo, user=role, password=password),
                'credentials': json.dumps({'api_id': 123, 'api_hash': 'a'*32, 'expected_user_id': 17}),
                'permit': json.dumps({'account': ACCOUNT, 'expected_user_id': 17, 'prior_clients_stopped': True}),
            }.items():
                (root/name).touch(mode=0o600)
                (root/name).write_text(value)
            yield root, store
    finally:
        drop(store, role)


# spec: ANYM-938
def test_replaced_consumer_uses_the_same_claim_and_connection(fixture_home):
    root, store = fixture_home
    archive = Archive(store)
    ipc, session, events = root/'ipc', root/'sessions'/'test.session', root/'events'
    with process(holder_process, root) as holder:
        until(lambda: (ipc/'control.sock').exists() or not holder.is_alive())
        assert holder.is_alive()
        row = session_claim.row(store.pool, ACCOUNT)
        assert row['holder_kind'] == 'holder'
        with pytest.raises(RuntimeError, match='session_already_owned'), session_lock(session):
            pass
        with pytest.raises(RuntimeError, match='session_already_owned'), session_claim.host_lock(ACCOUNT, root/'locks'):
            pass
        with pytest.raises(RequestRefused, match='collector_lease_invalid'):
            asyncio.run(try_attach(ipc, 'forged', 1))
        assert not events.exists()

        reports = []
        for owner in ('before-update', 'after-update'):
            epoch = archive.acquire(ACCOUNT, owner)
            with collector_pipe() as (control, child_pipe):
                with process(collector_process, ipc, owner, epoch, store.pool.conninfo, child_pipe) as child:
                    assert control.poll(10)
                    report = control.recv()
                    assert report[0] == child.pid and report[2] == 17
                    reports.append(report)
                    with pytest.raises(RequestRefused, match='holder_busy'):
                        asyncio.run(try_attach(ipc, owner, epoch))
                    if owner == 'before-update':
                        child.terminate()  # a real process death, with its control socket still open
                    else:
                        control.send('stop')
                    child.join(5)
                    assert child.exitcode == (-signal.SIGTERM if owner == 'before-update' else 0)
            archive.release(ACCOUNT, owner, epoch)
            current = session_claim.row(store.pool, ACCOUNT)
            assert (current['holder_id'], current['generation'], current['released_at']) == (
                row['holder_id'], row['generation'], None)
        assert reports[0][0] != reports[1][0]
        assert reports[0][1] == reports[1][1] > 0
        assert events.read_text().splitlines() == [f'{holder.pid} {e}' for e in ('connect','read','read')]
        holder.terminate()
        holder.join(5)
        assert holder.exitcode == 0
    assert events.read_text().splitlines()[-1].endswith(' disconnect')
    assert session_claim.row(store.pool, ACCOUNT)['released_at'] is not None


@contextmanager
def collector_pipe():
    parent, child = multiprocessing.Pipe()
    try:
        yield parent, child
    finally:
        parent.close()
        child.close()


async def try_attach(directory, owner, epoch):
    async with attach(directory, ACCOUNT, owner, epoch, read_policy=lambda: {'enabled': True}):
        pass


# spec: ANYM-938
def test_only_fresh_versioned_policy_can_keep_a_connection_through_detach(fixture_home):
    from services.telegram_holder.local_socket import WIRE, close, read_frame, write_frame

    root, store = fixture_home
    ipc = root/'ipc'
    events = root/'events'
    archive = Archive(store)
    epoch = archive.acquire(ACCOUNT, 'reader')

    async def hello(**overrides):
        reader, writer = await asyncio.open_unix_connection(ipc/'control.sock')
        assert (await read_frame(reader))['wire'] == WIRE
        frame = {'account': ACCOUNT, 'supported': [1, 1], 'wire': WIRE, 'owner': 'reader', 'epoch': epoch,
                 'token': (ipc/'token').read_text(), 'policy': fresh()}
        await write_frame(writer, {**frame, **overrides})
        return reader, writer, await read_frame(reader)

    def fresh(**fields):
        return {'enabled': True, 'version': epoch << 20, 'expires_at': time.time() + 30, **fields}

    async def scenario():
        for fields, error in [
            ({'token': 'old'}, 'telegram_holder_token_invalid'),
            ({'wire': {**WIRE, 'tl_layer': WIRE['tl_layer'] + 1}}, 'holder_protocol_unsupported'),
            ({'policy': fresh(enabled=False)}, 'collector_disabled'),
            ({'policy': fresh(expires_at=time.time()-1)}, 'policy_expired'),
            ({'policy': fresh(version=(epoch+1) << 20)}, 'invalid_policy'),
        ]:
            _, writer, result = await hello(**fields)
            assert result == {'error': error}
            await close(writer)
        assert not events.exists()
        reader, writer, ready = await hello()
        first = ready['generation']
        await write_frame(writer, {'policy': fresh(version=(epoch << 20)+1, expires_at=time.time()+0.4)})
        assert await read_frame(reader) == {'ok': True}
        await write_frame(writer, {'policy': fresh()})
        assert await read_frame(reader) == {'error': 'invalid_policy'}
        await close(writer)
        await asyncio.to_thread(until, lambda: events.read_text().endswith(' disconnect\n'))
        assert holder.is_alive()
        # A successor's higher epoch and fresh policy start exactly one new connection.
        archive.release(ACCOUNT, 'reader', epoch)
        successor = archive.acquire(ACCOUNT, 'successor')
        async with attach(ipc, ACCOUNT, 'successor', successor, read_policy=lambda: {'enabled': True}) as attached:
            assert attached.generation == first + 1

    with process(holder_process, root) as holder:
        until(lambda: (ipc/'control.sock').exists())
        asyncio.run(scenario())


# spec: ANYM-938
def test_terminal_identity_refusal_survives_holder_restart(fixture_home):
    root, store = fixture_home
    ipc = root/'ipc'
    for file in ('credentials', 'permit'):
        values = json.loads((root/file).read_text())
        (root/file).write_text(json.dumps({**values, 'expected_user_id': 99}))
    epoch = Archive(store).acquire(ACCOUNT, 'reader')
    for error in ('telegram_identity_mismatch', 'provider_auth_failed'):
        with process(holder_process, root) as holder:
            until(lambda: (ipc/'control.sock').exists())
            with pytest.raises(RequestRefused, match=error):
                asyncio.run(try_attach(ipc, 'reader', epoch))
            assert holder.is_alive()
    events = [line.split()[1] for line in (root/'events').read_text().splitlines()]
    assert events == ['connect', 'disconnect']


# spec: ANYM-938
def test_a_failed_disconnect_keeps_the_durable_claim(fixture_home):
    from services.telegram_holder.lifecycle import run_holder

    root, store = fixture_home
    epoch = Archive(store).acquire(ACCOUNT, 'reader')

    class UncertainDisconnect(SyntheticClient):
        async def disconnect(self):
            self.record('disconnect_uncertain')
            raise OSError('synthetic disconnect failure')

    async def scenario():
        stopping = asyncio.Event()
        task = asyncio.create_task(run_holder(
            account=ACCOUNT, session=root/'sessions'/'test.session', locks=root/'locks',
            directory=root/'ipc', pool=store.pool, expected_user_id=17,
            make_client=lambda: UncertainDisconnect(root/'events'), stopping=stopping))
        try:
            await asyncio.to_thread(until, lambda: (root/'ipc'/'control.sock').exists())
            await try_attach(root/'ipc', 'reader', epoch)
        finally:
            stopping.set()
            with pytest.raises(OSError, match='synthetic disconnect failure'):
                await task

    asyncio.run(scenario())
    assert session_claim.row(store.pool, ACCOUNT)['released_at'] is None
    assert [line.split()[1] for line in (root/'events').read_text().splitlines()] == ['connect', 'disconnect_uncertain']


# spec: ANYM-938
def test_holder_restart_respects_identity_flood_wait_before_telethon_connect(tmp_path):
    from telethon import errors
    from services.telegram_holder.lifecycle import Holder

    class Limited(SyntheticClient):
        async def get_me(self):
            raise errors.FloodWaitError(request=functions.users.GetUsersRequest([types.InputUserSelf()]), capture=60)

    session = tmp_path/'test.session'
    session.touch()
    events = tmp_path/'events'

    def start():
        holder = Holder(ACCOUNT, session, tmp_path, None, 17, lambda: Limited(events))
        asyncio.run(holder.start())

    for _ in range(2):
        with pytest.raises(RequestRefused, match='^flood_wait$'):
            start()
    assert [line.split()[1] for line in events.read_text().splitlines()].count('connect') == 1
    assert not (tmp_path/'.holder-terminal').exists()
