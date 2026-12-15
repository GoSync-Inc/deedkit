"""Read a stored messages_send independently of the call which advances it."""
import asyncio

import pytest

from messaging_service import send_intent
from messaging_service.commands import CommandWorker
from messaging_service.store import APIError
from test_messages_send import ACCOUNT, CHAT, phone_world, world  # noqa: F401
from test_phone_send import PHONE, answer, local


def records(store):
    with store.pool.connection() as c:
        return [c.execute('SELECT md5(row_to_json(r)::text) FROM ' + table + ' r ORDER BY 1').fetchall()
                for table in ('send_previews', 'send_intents', 'outgoing_messages', 'messenger_commands')]


def refused(store, key, code='not_found', **kwargs):
    with pytest.raises(APIError) as exc:
        store.get_send_status(key, **kwargs)
    assert exc.value.code == code


# spec: ANYM-546, ANYM-160, ANYM-544
def test_parent_and_direct_receipts_never_fall_back_to_one_another(world):  # noqa: F811
    s, key, request = world.s, world.key, 'same-key-0001'
    direct = s.send_message(key, account=ACCOUNT, chat_id=CHAT, text='Synthetic direct', request_id=request)
    refused(s, key, parent_request_id=request)
    world.call(to=CHAT, text='Synthetic parent', request_id=request, wait_s=0)
    before = records(s)
    assert list(map(len, before)) == [0, 1, 2, 0]
    assert s.get_send_status(key, request_id=request)['send_id'] == direct['send_id']
    result = s.get_send_status(key, parent_request_id=request)
    assert result['recorded_state'] == 'running' and result['delivery'] == 'unknown'
    assert result['steps'][0]['observed_status'] == 'queued'
    assert 'Synthetic' not in str(result) and direct['send_id'] not in str(result)
    for extra in ({'send_id': direct['send_id']}, {'request_id': request}, {'confirm_token': 'unused'}):
        refused(s, key, 'invalid_parameters', parent_request_id=request, **extra)
    sibling = s.issue_key('send-agent', [ACCOUNT], permissions=['send'])
    refused(s, sibling, parent_request_id=request)
    s.set_access('send-agent', chats=[])
    refused(s, key, parent_request_id=request)
    assert records(s) == before


# spec: ANYM-546, ANYM-544
def test_replaced_previews_identify_one_parent_without_confirming_the_old_recipient(world):  # noqa: F811
    s, key = world.s, world.key
    token = world.call(to=CHAT, text='Synthetic', dry_run=True)['confirm_token']
    refused(s, key, confirm_token=token)
    with s.pool.connection() as c:
        c.execute("UPDATE chats SET provider_chat='999' WHERE id=%s", (CHAT,))
    with pytest.raises(APIError) as stale:
        world.call(confirm_token=token)
    replacement = stale.value.confirm_token
    world.call(confirm_token=replacement, wait_s=0)
    with s.pool.connection() as c:
        c.execute("UPDATE send_previews SET expires_at=clock_timestamp()-interval '1 second'")
    before = records(s)
    for t, match in [(token, 'replacement_used'), (replacement, 'exact')]:
        result = s.get_send_status(key, confirm_token=t)
        assert result['preview_match'] == match and result['admission'] == 'recorded'
        assert all(value not in str(result) for value in (t, send_intent._hash(t), CHAT, 'Synthetic'))
        refused(s, key, 'invalid_parameters', request_id='another-key', confirm_token=t)
    refused(s, s.issue_key('send-agent', [ACCOUNT], permissions=['send']), confirm_token=replacement)
    assert records(s) == before


# spec: ANYM-160, ANYM-546
@pytest.mark.parametrize('case', ['offline', 'unknown', 'sent', 'file'])
def test_recording_a_parent_does_not_prove_queueing_or_delivery(world, case):  # noqa: F811
    if case == 'offline':
        world.state.phase('connection', 'retry_wait', 'provider_temporarily_unavailable')
    args = {'to': CHAT, 'text': 'Synthetic'}
    if case == 'file':
        args['files'] = [{'upload_id': world.upload(b'Synthetic', f'synthetic-file-{n}')} for n in range(2)]
    token = world.call(**args, dry_run=True)['confirm_token']
    world.call(confirm_token=token, wait_s=0)
    world.crash = case == 'unknown'
    world.work()
    before = records(world.s)
    result = world.s.get_send_status(world.key, confirm_token=token)
    assert result['delivery'] == 'unknown' and 'next' not in result
    if case == 'offline':
        assert result['queue_state'] == 'not_queued' and result['reason'] == 'account_offline'
        assert not before[2] and not before[3]
    else:
        assert result['recorded_state'] == 'running' and 'queue_state' not in result
        if case == 'file':
            assert result['steps'][0]['observed_status'] == 'succeeded'
            assert result['steps'][1]['state'] == 'pending' and len(before[3]) == 1
        else:
            assert result['steps'][0]['observed_status'] == case
    assert records(world.s) == before


# spec: ANYM-546, ANYM-160
def test_reading_a_completed_chat_open_never_starts_the_text(phone_world):  # noqa: F811
    store, state, key = phone_world

    async def adapter(job):
        return local(job) if job['parameters'].get('create') else answer(name='Synthetic')

    async def prepare():
        preview = asyncio.create_task(send_intent.send(store, key, dict(to='+' + PHONE, text='Synthetic', dry_run=True)))
        worker = CommandWorker(state, adapter)
        async with asyncio.timeout(9):
            while not preview.done():
                await worker.once()
                await asyncio.sleep(0.03)
        token = (await preview)['confirm_token']
        await send_intent.send(store, key, dict(confirm_token=token, wait_s=0))
        assert await worker.once()
        return token

    token = asyncio.run(prepare())
    before = records(store)
    result = store.get_send_status(key, confirm_token=token)
    step, = result['steps']
    assert step['observation_of'] == 'chat_open' and step['observed_status'] == 'succeeded'
    assert not before[2] and records(store) == before


def hold_schedule(fixture, kind):
    from datetime import datetime, timedelta, timezone
    from messaging_service.outgoing import OutgoingWorker

    when = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)
    payload = {'text': 'Synthetic schedule'} if kind == 'text' else {
        'files': [{'upload_id': fixture.upload(b'Synthetic', 'held-file-001')}]}
    token = fixture.call(to=CHAT, schedule_at=when.isoformat(), dry_run=True, **payload)['confirm_token']
    initial = fixture.call(confirm_token=token, wait_s=0)
    assert initial['state'] == 'running'

    async def adapter(job):
        if kind == 'text':
            return {'scheduled': True, 'provider_message_id': '971', 'schedule_at': when}
        return {'outcome': 'scheduled', 'basis': 'provider_scheduled_message', 'provider_chat_id': '100',
                'provider_message_id': '971', 'schedule_at': when.isoformat()}

    worker = OutgoingWorker if kind == 'text' else CommandWorker
    assert asyncio.run(worker(fixture.state, adapter).once())
    return token, initial['operation']['id']


# spec: ANYM-464, ANYM-546
@pytest.mark.parametrize('kind', ['text', 'file'])
@pytest.mark.parametrize('published', [False, True])
def test_completed_schedule_is_not_a_publication_and_the_receipt_follows_telegram(world, kind, published):  # noqa: F811
    from messaging_service import scheduled_send

    token, parent = hold_schedule(world, kind)
    done = world.s.messages_send_advance(world.key, parent, {})['result']
    assert done['steps'][0]['receipt']['status'] == 'scheduled'
    assert done['state'] == 'succeeded' and done['detail_state'] == 'scheduled'
    assert done['next'] is None
    # Older completed submissions stored "sent" even when Telegram held the step.
    with world.s.pool.connection() as c:
        c.execute("""UPDATE send_intents SET result=jsonb_set(result-'hint','{detail_state}','"sent"')
                     WHERE id=%s""", (parent,))
    stored = records(world.s)
    assert world.s.messages_send_advance(world.key, parent, {})['result'] == done
    assert records(world.s) == stored
    for changed in (False, True):
        if changed:
            update = dict(kind='deleted', chat='100', ids=[971], sent=[172] if published else None)
            assert scheduled_send.apply_update(world.state, update) == 1
        before = records(world.s)
        receipt = world.s.get_send_status(world.key, confirm_token=token)
        assert receipt['delivery'] == 'unknown' and 'next' not in receipt
        step, = receipt['steps']
        assert step['recorded_status'] == 'scheduled'
        delivered = 'sent' if kind == 'text' else 'succeeded'
        current = delivered if published else 'scheduled_cancelled'
        assert step['observed_status'] == (current if changed else 'scheduled')
        assert records(world.s) == before


# spec: ANYM-546
def test_immediate_submission_keeps_sent_detail(world):  # noqa: F811
    done = world.drive(to=CHAT, text='Synthetic immediate', request_id='immediate-001')
    assert done['state'] == 'succeeded' and done['detail_state'] == 'sent'


# spec: ANYM-464, ANYM-546
@pytest.mark.parametrize('kind', ['text', 'file'])
def test_cancelled_schedule_before_collection_cannot_be_resumed(world, kind):  # noqa: F811
    from messaging_service import scheduled_send

    token, parent = hold_schedule(world, kind)
    assert scheduled_send.apply_update(world.state, dict(kind='deleted', chat='100', ids=[971], sent=None)) == 1
    done = world.call(confirm_token=token, wait_s=0)
    assert done['state'] == 'failed' and done['steps'][0]['error'] == 'scheduled_cancelled'
    assert done['resumable'] is False and done['next'] is None
    assert done['detail_state'] == 'scheduled_cancelled'
    assert world.s.get_send_status(world.key, confirm_token=token)['steps'][0]['recorded_status'] == 'scheduled_cancelled'
    # A legacy failure advertised resume. Reading it must also prevent a new child.
    with world.s.pool.connection() as c:
        c.execute("""UPDATE send_intents SET result=result ||
                     '{"detail_state":"step_failed","resumable":true,"hint":"resume"}' WHERE id=%s""", (parent,))
    before = records(world.s)
    assert world.call(confirm_token=token, resume=True, wait_s=0) == done
    assert records(world.s) == before


# spec: ANYM-546, ANYM-167, ANYM-160
@pytest.mark.parametrize('outcome,expected', [('confirmed', 'succeeded'), ('unknown', 'unknown')])
def test_late_file_result_is_visible_without_resuming_an_uncertain_batch(world, outcome, expected):  # noqa: F811
    files = [{'upload_id': world.upload(f'file {n}'.encode(), f'late-receipt-{n}')} for n in range(2)]
    token = world.call(to=CHAT, files=files, dry_run=True)['confirm_token']
    parent = 'late-file-receipt'
    intent = world.call(confirm_token=token, request_id=parent, wait_s=0)['operation']['id']
    observed = []

    async def adapter(job):
        # The worker still owns the dispatch when the foreground read sees an expired command.
        with world.s.pool.connection() as c:
            c.execute("UPDATE messenger_commands SET expires_at=clock_timestamp()-interval '1 ms' WHERE id=%s",
                      (job['id'],))
        observed.append(world.s.messages_send_advance(world.key, intent, {})['result'])
        return {'outcome': outcome, 'provider_message_id': '207'} if outcome == 'confirmed' else {'outcome': outcome}

    assert asyncio.run(CommandWorker(world.state, adapter).once())
    initial, = observed
    assert initial['state'] == 'unknown' and not initial['next']
    before = records(world.s)
    assert len(before[3]) == 1
    for selector in ({'confirm_token': token}, {'parent_request_id': parent}):
        receipt = world.s.get_send_status(world.key, **selector)
        assert receipt['recorded_state'] == receipt['delivery'] == 'unknown' and 'next' not in receipt
        first, second = receipt['steps']
        assert first['state'] == 'unknown' and first['observation_of'] == 'file'
        assert first['observed_status'] == expected
        assert second['state'] == 'pending' and not second['has_handle']
    assert records(world.s) == before
