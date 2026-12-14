"""Only the synthetic Telegram account of the currently fenced collector can be settled."""
import asyncio
from unittest.mock import AsyncMock

import pytest
from telethon import functions, types

from messaging_service.outgoing import OutgoingWorker
from services.telegram_holder.steps import Steps, envelope
from test_sending import sender as sender, submit


# spec: ANYM-940
@pytest.mark.parametrize('case', ['exact', 'short', 'wrong_chat', 'unrelated_update', 'interrupted', 'scheduled'])
def test_replacement_collector_can_only_settle_a_bound_send_once(sender, tmp_path, case):
    from messaging_service.telegram_send_recovery import reconcile
    store, _, key, _, state = sender
    queued = submit(store, key)
    worker = OutgoingWorker(state, None)
    job = worker.claim()
    peer = types.InputPeerUser(200 if case == 'wrong_chat' else 100, 16)
    req = functions.messages.SendMessageRequest(peer, job['body'], random_id=42,
                                               schedule_date=123 if case == 'scheduled' else None)
    frame = envelope(state.account, 'outgoing', job['id'], 1, req)
    steps = Steps(tmp_path, state.account)
    reply = types.Updates([types.UpdateMessageID(75, 55 if case == 'unrelated_update' else 42)], [], [], None, 1)
    if case == 'short':
        reply = types.UpdateShortSentMessage(75, 12, 1, None, out=True)
    fake = AsyncMock(return_value=reply, side_effect=ConnectionError if case == 'interrupted' else None)
    asyncio.run(steps.run(fake, frame))
    worker.finish(job, 'unknown', code='sender_interrupted')
    lookup = AsyncMock(side_effect=Steps(tmp_path, state.account).send_receipt)
    assert asyncio.run(reconcile(state, lookup)) == (1 if case in ('short', 'exact') else 0)
    assert asyncio.run(reconcile(state, lookup)) == 0
    row = store.get_send_status(key, queued['send_id'])
    if case in ('short', 'exact'):
        assert row['status'] == 'sent' and row['provider_message_id'] == '75'
    else:
        assert row['status'] == 'unknown'
    assert fake.await_count == 1 and worker.claim() is None
