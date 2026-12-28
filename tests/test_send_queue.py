"""ANYM-159: a send waits in the queue and leaves by itself; first WhatsApp messages to new people are spaced.
Synthetic rows and providers on the disposable database."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from telethon import errors, functions, types

from messaging_service import send_admission, send_queue
from messaging_service.commands import CommandWorker
from messaging_service.envelope import stable_id
from messaging_service.outgoing import OutgoingWorker
from messaging_service.store import APIError
from services.telegram_holder.steps import Steps, envelope
from test_archive import event
from test_messenger_commands import operation_args, operator as operator
from test_sending import sender as sender, submit, wa_group


def rows(store, table='outgoing_messages'):
    with store.pool.connection() as c:
        return c.execute(f'''SELECT id,chat,status,error_code,started_at,
            extract(epoch FROM expires_at-created_at)::int AS hold FROM {table} ORDER BY created_at,id''').fetchall()


def run(worker):
    return asyncio.run(worker.once())


# spec: ANYM-159
def test_a_send_waits_a_day_and_a_guarded_one_ten_minutes(sender):
    store, _, key, _, _ = sender
    submit(store, key)
    chat = stable_id('chat', 'send-fixture', '100')
    store.send_message(key, 'send-fixture', chat, 'Guarded', 'synthetic-request-0002',
                       expected_last_message_id=stable_id('msg', 'send-fixture', '100', '1'))
    assert [r['hold'] for r in rows(store)] == [86400, 600]


# spec: ANYM-159
def test_a_send_that_never_left_goes_out_later_under_its_own_id(sender):
    store, _, key, _, state = sender
    sent = submit(store, key)
    attempts = []

    async def provider(job):
        attempts.append(job.get('_attempt'))
        job['_provider_phase']('waiting')
        if len(attempts) == 1: raise RuntimeError('provider_disconnected')
        job['_provider_phase']('started')
        return {'provider_message_id': '77'}

    worker = OutgoingWorker(state, provider)
    assert run(worker) is False
    assert store.get_send_status(key, sent['send_id'])['status'] == 'queued'
    assert submit(store, key)['send_id'] == sent['send_id']
    assert run(worker) is True
    assert store.get_send_status(key, sent['send_id'])['status'] == 'sent' and run(worker) is False
    assert attempts[0] is None and attempts[1].startswith(sent['send_id']+':')


# spec: ANYM-159
def test_a_local_failure_without_a_pause_ends_after_a_few_attempts(sender):
    store, _, key, _, state = sender
    sent = submit(store, key)

    async def provider(job):
        job['_provider_phase']('waiting')
        raise RuntimeError('synthetic')

    worker = OutgoingWorker(state, provider)
    for _ in range(send_queue.LOCAL_ATTEMPTS): assert run(worker) is False
    assert run(worker) is True
    status = store.get_send_status(key, sent['send_id'])
    assert (status['status'], status['error_code']) == ('failed', 'send_not_started')


# spec: ANYM-159
def test_telegram_refusing_with_a_wait_keeps_the_send_and_the_retry_is_a_new_journal_step(sender, tmp_path):
    from messaging_service.telegram_send_recovery import reconcile
    store, _, key, _, state = sender
    sent = submit(store, key)
    steps = Steps(tmp_path, state.account)
    replies = [errors.FloodWaitError(None, capture=40),
               types.Updates([types.UpdateMessageID(75, 2)], [], [], None, 1)]
    tl = AsyncMock(side_effect=replies)

    async def provider(job):
        job['_provider_phase']('started')
        number = tl.await_count+1
        frame = envelope(state.account, 'outgoing', job.get('_attempt') or job['id'], 1,
            functions.messages.SendMessageRequest(types.InputPeerUser(100, 16), job['body'], random_id=number))
        answer = await steps.run(tl, frame)
        if answer['outcome'].get('rpc_error') == 'flood_wait':
            state.defer(answer['outcome']['seconds'])
            job['_provider_phase']('refused')
            raise RuntimeError('flood')
        raise ConnectionError  # The answer to the second attempt is lost: only the journal knows it was sent.

    worker = OutgoingWorker(state, provider)
    assert run(worker) is False and run(worker) is False and tl.await_count == 1  # it waits for the pause
    assert store.get_send_status(key, sent['send_id'])['status'] == 'queued'
    with store.pool.connection() as c: c.execute('UPDATE collector_health SET cooldown_until=NULL')
    assert run(worker) is True and tl.await_count == 2
    assert store.get_send_status(key, sent['send_id'])['status'] == 'unknown'
    assert run(worker) is False and tl.await_count == 2  # an uncertain attempt is never repeated
    assert asyncio.run(reconcile(state, AsyncMock(side_effect=steps.send_receipt))) == 1
    assert store.get_send_status(key, sent['send_id'])['provider_message_id'] == '75'


# spec: ANYM-159
def test_whatsapp_accepts_a_large_batch_and_spaces_first_messages_while_replies_pass(sender, monkeypatch):
    store, archive, _, _, _ = sender
    key, group = wa_group(store, archive)
    from messaging_service.collector_state import CollectorState
    with store.pool.connection() as c:
        lease = c.execute("SELECT owner,epoch FROM collector_leases WHERE account='wa-group'").fetchone()
    state = CollectorState(archive, 'wa-group', (lease['owner'], lease['epoch']))
    for number, direction in ((1, 'outgoing'), (2, 'outgoing'), (3, 'incoming')):
        archive.ingest(event(account='wa-group', platform='whatsapp', chat=f'1555000000{number}@c.us', provider_id='9',
                             direction=direction, metadata={'chat_type': 'private'}))
    cold, other, talking = (stable_id('chat', 'wa-group', f'1555000000{n}@c.us') for n in (1, 2, 3))
    for number, chat in enumerate((cold, other, talking, group)):
        store.send_message(key, 'wa-group', chat, 'Hello', f'batch-request-{number:04d}')
    for number in range(4, 70):
        assert store.send_message(key, 'wa-group', group, f'Text {number}', f'batch-request-{number:04d}')['status'] == 'queued'
    clock = [1000.]
    monkeypatch.setattr('messaging_service.outgoing.time.monotonic', lambda: clock[0])
    worker = OutgoingWorker(state, None)
    assert worker.claim()['chat'] == cold
    assert worker.claim() is None  # at most one WhatsApp message a second
    clock[0] += 1
    assert worker.claim()['chat'] == talking
    clock[0] += 1
    assert worker.claim()['chat'] == group
    clock[0] = 1000+send_queue.FIRST_CONTACT_INTERVAL_S
    assert worker.claim()['chat'] == other


# spec: ANYM-159, ANYM-748
def test_the_same_text_is_refused_for_as_long_as_the_first_one_waits(sender):
    store, _, key, _, _ = sender
    submit(store, key)
    with store.pool.connection() as c: c.execute("UPDATE outgoing_messages SET created_at=created_at-interval '5 hours'")
    chat = stable_id('chat', 'send-fixture', '100')
    with pytest.raises(APIError, match='duplicate_send_unresolved'):
        store.send_message(key, 'send-fixture', chat, 'Exact synthetic text', 'synthetic-request-0009', duplicate_guard=True)


# spec: ANYM-159, ANYM-671
def test_a_queue_that_moves_is_not_reported_as_stalled(sender):
    store, _, key, _, _ = sender
    submit(store, key)
    chat = stable_id('chat', 'send-fixture', '100')
    store.send_message(key, 'send-fixture', chat, 'Second', 'synthetic-request-0002')
    with store.pool.connection() as c:
        c.execute("UPDATE outgoing_messages SET created_at=created_at-interval '10 minutes'")

    def alerts():
        return next(s for s in store.get_sync_status(key, refresh=True)['sources'] if s['account'] == 'send-fixture')['alerts']
    assert 'outbound_queue_stalled' in alerts()
    with store.pool.connection() as c:
        c.execute("UPDATE outgoing_messages SET status='sent',started_at=clock_timestamp() WHERE body<>'Second'")
    assert 'outbound_queue_stalled' not in alerts()


# spec: ANYM-159
def test_a_forward_waits_out_the_account_pause_and_other_operations_keep_ten_minutes(operator):
    store, _, key, state = operator
    call = {'account': 'command-fixture', 'operation': 'forward_message',
            'chat_id': stable_id('chat', 'command-fixture', '200'), 'parameters': {
                'source_message_id': stable_id('msg', 'command-fixture', '100', '1'), 'source_revision': 1}}
    draft = store.preview_messenger_operation(key, **call)
    store.execute_messenger_operation(key, **call, preview_digest=draft['preview_digest'], request_id='synthetic-forward-01')
    store.execute_messenger_operation(key, **{**operation_args(operation='get_message_info')}, request_id='synthetic-info-0001')
    assert [r['hold'] for r in rows(store, 'messenger_commands')] == [86400, 600]
    attempts = []

    async def provider(job):
        attempts.append(job['_attempt'])
        job['_provider_phase']('waiting')
        if len(attempts) == 1:
            state.defer(40)
            raise RuntimeError('synthetic')
        job['_provider_phase']('started')
        return {'outcome': 'confirmed', 'provider_message_id': '8'}

    worker = CommandWorker(state, provider)
    assert run(worker) is False and rows(store, 'messenger_commands')[0]['status'] == 'queued'
    with store.pool.connection() as c: c.execute('UPDATE collector_health SET cooldown_until=NULL')
    assert run(worker) is True
    assert rows(store, 'messenger_commands')[0]['status'] == 'succeeded' and attempts[0] is None and attempts[1]


# spec: ANYM-159
@pytest.mark.parametrize('outage', ['retry_wait', 'connecting', 'reader_gone'])
def test_a_send_made_while_the_account_reconnects_waits_and_leaves_once(sender, outage):
    store, archive, key, _, state = sender
    if outage == 'reader_gone': archive.release(state.account, *state.lease)
    else: state.phase('connection', outage, 'provider_disconnected')
    queued = asyncio.run(send_admission.enqueue_chat(store, key, dict(account='send-fixture',
        chat_id=stable_id('chat', 'send-fixture', '100'), text='During an outage', request_id='synthetic-outage-0001')))
    assert queued['status'] == 'queued'
    if outage == 'reader_gone': state.lease = (state.lease[0], archive.acquire(state.account, state.lease[0]))
    state.phase('connection', 'connected', 'provider_ready')
    provider = AsyncMock(return_value={'provider_message_id': '78'})
    worker = OutgoingWorker(state, provider)
    assert run(worker) is True and run(worker) is False and provider.await_count == 1
    assert store.get_send_status(key, queued['send_id'])['status'] == 'sent'


# spec: ANYM-159
def test_a_file_like_send_queues_during_an_outage_but_not_once_the_owner_must_act(operator):
    store, _, key, state = operator
    call = {'account': 'command-fixture', 'operation': 'forward_message',
            'chat_id': stable_id('chat', 'command-fixture', '200'), 'parameters': {
                'source_message_id': stable_id('msg', 'command-fixture', '100', '1'), 'source_revision': 1}}
    digest = store.preview_messenger_operation(key, **call)['preview_digest']
    state.phase('connection', 'retry_wait', 'provider_disconnected')
    assert store.execute_messenger_operation(key, **call, preview_digest=digest,
                                             request_id='synthetic-forward-02')['status'] == 'queued'
    with pytest.raises(APIError, match='sender_not_ready'):
        store.execute_messenger_operation(key, **operation_args(operation='get_message_info'), request_id='synthetic-info-0002')
    state.phase('connection', 'blocked', 'provider_auth_failed')
    with pytest.raises(APIError, match='sender_not_ready'):
        store.execute_messenger_operation(key, **call, preview_digest=digest, request_id='synthetic-forward-03')
