"""One chat command across reader startup, with a synthetic collector and real PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Event

import pytest
from starlette.testclient import TestClient

from messaging_service import outgoing
from messaging_service.app import create_app
from messaging_service.envelope import stable_id
from test_sending import queued_count, sender as sender


ARGS = dict(account='send-fixture', chat_id=stable_id('chat', 'send-fixture', '100'),
            text='Synthetic handover', request_id='synthetic-handover-1')


def send(client, key, transport='rest', **changes):
    headers = {'Authorization': 'Bearer ' + key}
    args = {**ARGS, **changes}
    if transport == 'rest':
        return client.post('/v1/send_message', headers=headers, json=args).json()
    result = client.post('/mcp', headers={**headers, 'Accept': 'application/json, text/event-stream'},
                         json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                               'params': {'name': 'send_message', 'arguments': args}}).json()['result']
    return result.get('structuredContent', result)


def audits(store):
    with store.pool.connection() as c:
        return [row['outcome'] for row in c.execute("SELECT outcome FROM audit_log WHERE operation='send_message'")]


# spec: ANYM-159
@pytest.mark.parametrize('transport', ['rest', 'mcp'])
def test_one_call_during_collector_startup_gets_one_receipt(sender, monkeypatch, transport):
    store, _, key, _, state = sender
    state.phase('connection', 'connecting', 'collector_starting')
    checked = Event()
    original = outgoing.connection_blocks

    def observe(row):
        blocked = original(row)
        if blocked:
            checked.set()
        return blocked

    monkeypatch.setattr(outgoing, 'connection_blocks', observe)
    with TestClient(create_app(store, ['testserver'])) as client, ThreadPoolExecutor(1) as pool:
        first = pool.submit(send, client, key, transport)
        assert checked.wait(3)
        assert queued_count(store) == 0
        state.phase('connection', 'connected', 'provider_ready')
        receipt = first.result(timeout=4)
        assert receipt.get('status') == 'queued', receipt
        assert audits(store) == ['ok']
        state.phase('connection', 'retry_wait', 'provider_disconnected')
        # A lost response can be recovered by the caller's original ID even during another outage.
        assert store.get_send_status(key, request_id=ARGS['request_id'])['send_id'] == receipt['send_id']
        assert send(client, key)['send_id'] == receipt['send_id']
        assert send(client, key, text='Different')['error'] == 'idempotency_conflict'
        assert queued_count(store) == 1


# spec: ANYM-159
def test_slow_start_is_one_explicit_refusal_without_deferred_work(sender, monkeypatch):
    from messaging_service import send_admission
    store, _, key, _, state = sender
    state.phase('connection', 'connecting', 'collector_starting')
    monkeypatch.setattr(send_admission, 'STARTUP_WAIT_S', 0.04)
    with TestClient(create_app(store, ['testserver'])) as client:
        refusal = send(client, key)
        assert refusal['error'] == 'sender_not_ready' and refusal['state'] == 'not_queued'
        assert refusal['retryable'] is False and refusal['next_action'] == 'check_sender_readiness'
        assert 'send_id' not in refusal
    state.phase('connection', 'connected', 'provider_ready')
    assert audits(store) == ['denied']
    assert queued_count(store) == 0


# spec: ANYM-159
@pytest.mark.parametrize('change,code', [
    ('revoke', 'unauthorized'), ('scope', 'not_found'), ('disable', 'sending_disabled'),
    ('disconnect', 'sender_not_ready'), ('lease', 'sender_not_ready'),
])
def test_startup_releases_locks_and_rechecks_before_insert(sender, monkeypatch, change, code):
    from messaging_service import send_admission
    store, archive, key, _, state = sender
    state.phase('connection', 'connecting', 'collector_starting')

    def intervene(*args):
        assert queued_count(store) == 0
        with store.pool.connection() as c:
            for lock in ('acl:send-agent', 'outgoing:send-agent'):
                assert c.execute('SELECT pg_try_advisory_xact_lock(hashtextextended(%s,0)) AS ok',
                                 (lock,)).fetchone()['ok']
        state.phase('connection', 'connected', 'provider_ready')
        if change == 'scope':
            store.set_access('send-agent', chats=[])
        elif change == 'revoke':
            store.revoke(key)
        elif change == 'disable':
            archive.set_sending('send-fixture', False)
        elif change == 'disconnect':
            state.phase('connection', 'retry_wait', 'provider_disconnected')
        elif change == 'lease':
            archive.release(state.account, *state.lease)
        return original(*args)

    original = send_admission.still_starting
    monkeypatch.setattr(send_admission, 'still_starting', intervene)
    monkeypatch.setattr(send_admission, 'POLL_S', .001)
    with TestClient(create_app(store, ['testserver'])) as client:
        assert send(client, key)['error'] == code
    assert queued_count(store) == 0
    assert audits(store) == ['denied']


# spec: ANYM-159
def test_two_arrivals_during_startup_share_the_committed_receipt(sender, monkeypatch):
    from threading import Barrier
    from messaging_service import send_admission
    store, _, key, _, state = sender
    state.phase('connection', 'connecting', 'collector_starting')
    both = Barrier(2, action=lambda: state.phase('connection', 'connected', 'provider_ready'), timeout=3)

    def rendezvous(*args):
        both.wait()
        return False

    monkeypatch.setattr(send_admission, 'still_starting', rendezvous)
    monkeypatch.setattr(send_admission, 'POLL_S', .001)
    with TestClient(create_app(store, ['testserver'])) as client, ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda path: send(client, key, path), ('mcp', 'rest')))
    assert results[0]['send_id'] == results[1]['send_id']
    assert queued_count(store) == 1 and audits(store) == ['ok', 'ok']


# spec: ANYM-160
def test_response_lost_after_commit_never_reenters_admission(sender, monkeypatch):
    import asyncio
    from messaging_service import send_admission
    store, _, key, _, _ = sender
    committed = []
    original = store.send_message

    def lose_response(*args, **kwargs):
        committed.append(original(*args, **kwargs)['send_id'])
        raise TimeoutError

    monkeypatch.setattr(store, 'send_message', lose_response)
    with pytest.raises(TimeoutError):
        asyncio.run(send_admission.enqueue_chat(store, key, ARGS))
    assert committed == [store.get_send_status(key, request_id=ARGS['request_id'])['send_id']]
    assert queued_count(store) == 1


# spec: ANYM-159
def test_late_poll_cannot_admit_a_command_after_the_startup_deadline(sender, monkeypatch):
    from time import sleep
    from messaging_service import send_admission
    store, _, key, _, state = sender
    state.phase('connection', 'connecting', 'collector_starting')

    def late(*args):
        sleep(.1)
        state.phase('connection', 'connected', 'provider_ready')
        return False

    monkeypatch.setattr(send_admission, 'still_starting', late)
    monkeypatch.setattr(send_admission, 'POLL_S', .001)
    monkeypatch.setattr(send_admission, 'STARTUP_WAIT_S', .05)
    with TestClient(create_app(store, ['testserver'])) as client:
        assert send(client, key).get('state') == 'not_queued'
    assert queued_count(store) == 0 and audits(store) == ['denied']


# spec: ANYM-159
def test_cancelled_startup_never_queues_in_the_background(sender, monkeypatch):
    import asyncio
    from messaging_service import send_admission
    store, _, key, _, state = sender
    state.phase('connection', 'connecting', 'collector_starting')
    polling = Event()

    def observe(*args):
        polling.set()
        return True

    async def cancel():
        command = asyncio.create_task(send_admission.enqueue_chat(store, key, ARGS))
        assert await asyncio.to_thread(polling.wait, 3)
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command
        state.phase('connection', 'connected', 'provider_ready')

    monkeypatch.setattr(send_admission, 'still_starting', observe)
    monkeypatch.setattr(send_admission, 'POLL_S', .01)
    asyncio.run(cancel())
    assert queued_count(store) == 0


# spec: ANYM-736
def test_new_message_during_startup_invalidates_the_chat_guard(sender, monkeypatch):
    from messaging_service import send_admission
    from test_archive import event
    store, archive, key, _, state = sender
    state.phase('connection', 'connecting', 'collector_starting')

    def newer(*args):
        archive.ingest(event(account=state.account, provider_id='2', body='Synthetic update'))
        state.phase('connection', 'connected', 'provider_ready')
        return False

    monkeypatch.setattr(send_admission, 'still_starting', newer)
    monkeypatch.setattr(send_admission, 'POLL_S', .001)
    with TestClient(create_app(store, ['testserver'])) as client:
        result = send(client, key, expected_last_message_id=stable_id('msg', state.account, '100', '1'))
    assert result['error'] == 'chat_changed_since_seen'
    assert queued_count(store) == 0


# spec: ANYM-160
def test_unknown_receipt_is_final_even_if_a_collector_is_starting(sender, monkeypatch):
    from messaging_service import send_admission
    store, _, key, _, state = sender
    monkeypatch.setattr(send_admission, 'still_starting', lambda *args: pytest.fail('unexpected wait'))
    with TestClient(create_app(store, ['testserver'])) as client:
        first = send(client, key)
        with store.pool.connection() as c:
            c.execute("UPDATE outgoing_messages SET status='unknown',error_code='send_result_unknown' WHERE id=%s",
                      (first['send_id'],))
        state.phase('connection', 'connecting', 'collector_starting')
        receipt = send(client, key)
    assert receipt['status'] == 'unknown' and receipt['send_id'] == first['send_id']
    assert receipt['automatic_retry'] is False and queued_count(store) == 1


# spec: ANYM-160, ANYM-546
def test_direct_and_composite_tools_explain_different_recovery_after_a_lost_reply(sender):
    store, _, key, _, _ = sender
    headers = {'Authorization': 'Bearer ' + key, 'Accept': 'application/json, text/event-stream'}
    with TestClient(create_app(store, ['testserver'])) as client:
        listing = client.post('/mcp', headers=headers, json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
        tools = {t['name']: t['description'] for t in listing.json()['result']['tools']}
    direct = tools['send_message']
    assert 'get_send_status' in direct and 'original request_id' in direct and 'not_found' in direct
    assert 'HTTP trace' in direct and 'do not resend' in direct and 'reuse it after network' not in direct
    composite = tools['messages_send']
    assert 'continue pending steps' in composite and 'do not resend' in composite
    assert 'get_send_status' in composite and 'repeat it after a network failure' not in composite
    assert 'confirm_token if supplied, otherwise parent_request_id' in composite and 'not_found' in composite
    receipt = tools['get_send_status']
    assert 'direct' in receipt and 'Never use a composite' in receipt and 'unrelated' in receipt


# spec: ANYM-159
@pytest.mark.parametrize('transport', ['rest', 'mcp'])
def test_known_telegram_pause_outlasting_the_send_window_refuses_before_queueing(sender, transport):
    store, _, key, _, state = sender
    state.defer(9928)
    with TestClient(create_app(store, ['testserver'])) as client:
        refusal = send(client, key, transport)
        if transport == 'mcp':
            assert refusal['isError']
            refusal = json.loads(refusal['content'][0]['text'].removeprefix('Error executing tool send_message: '))
        assert refusal['error'] == 'rate_limited'
        assert refusal['state'] == 'not_queued' and refusal['reason'] == 'account_cooldown'
        assert refusal['retryable'] is False and refusal['next_action'] == 'check_sender_readiness'
        assert 9900 <= refusal['retry_after_s'] <= 9928 and 'send_id' not in refusal
    assert queued_count(store) == 0 and audits(store) == ['denied']


# spec: ANYM-159
def test_short_pause_allows_queue_and_long_pause_preserves_existing_receipt(sender):
    store, _, key, reader, state = sender
    state.defer(300)
    with TestClient(create_app(store, ['testserver'])) as client:
        receipt = send(client, key)
        assert receipt['status'] == 'queued'
        state.defer(900)
        assert send(client, key)['send_id'] == receipt['send_id']
        assert send(client, key, text='Changed')['error'] == 'idempotency_conflict'
        assert send(client, reader)['error'] == 'forbidden'
        assert send(client, key, request_id='different-1', text='Different')['state'] == 'not_queued'
    assert queued_count(store) == 1


# spec: ANYM-175
def test_only_whatsapp_has_a_local_minute_limit_and_both_keep_receipts(sender):
    from test_sending import wa_group
    store, archive, key, _, state = sender
    wa_key, chat = wa_group(store, archive)
    with TestClient(create_app(store, ['testserver'])) as client:
        for token, account, target in ((key, state.account, ARGS['chat_id']), (wa_key, 'wa-group', chat)):
            def enqueue(n):
                return send(client, token, account=account, chat_id=target,
                            request_id=f'fixture-{account}-{n}', text=f'Synthetic text {n}')

            first = enqueue(0)
            assert first['status'] == 'queued'
            for n in range(1, 60):
                assert enqueue(n)['status'] == 'queued'
            if token == key:
                assert enqueue(60)['status'] == 'queued'
                state.defer(9928)
                assert enqueue(61)['reason'] == 'account_cooldown'
            else:
                assert enqueue(60)['error'] == 'rate_limited'
            assert enqueue(0)['send_id'] == first['send_id']
    assert queued_count(store) == 121


# spec: ANYM-270
def test_send_minute_limit_advertises_only_the_platform_it_applies_to(sender):
    store, _, key, _, _ = sender
    limits = store.capabilities(key, sections=['limits'])['limits']
    assert limits['send_per_account_per_minute'] == 60
    assert limits['send_per_account_per_minute_applies_to'] == ['whatsapp']
