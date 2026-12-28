"""Contact-book throttling on one collector, with fake Telegram and disposable PostgreSQL."""
import asyncio
from types import SimpleNamespace

import pytest
from telethon import errors, functions, types

from messaging_service.collector_state import CollectorState
from messaging_service.commands import CommandRejected
from messaging_service.telegram_governor import RequestGovernor
from messaging_service.telegram_operations import execute
from test_archive import archive as archive
from test_telegram_governor import Clock
from test_telegram_operations import Client, job
from test_sending import sender as sender, submit

CONTACTS = functions.contacts.GetContactsRequest
ACCOUNT = 'archive-test'


def reader(ar, owner, clock):
    state = CollectorState(ar, ACCOUNT, (owner, ar.acquire(ACCOUNT, owner)))
    return RequestGovernor(state, clock=clock, sleep=clock.sleep)


async def limited(client, gate, name, **parameters):
    with pytest.raises(CommandRejected, match='^rate_limited$') as refusal:
        await execute(client, job(name, parameters), governor=gate)
    return refusal.value.retry_after


# spec: ANYM-673
@pytest.mark.parametrize('seconds', [13, 9928])
def test_contact_wait_survives_reader_change_without_blocking_sends_or_media(archive, seconds):
    ar, store, key, _ = archive
    clock = Clock()
    client = Client()
    client.responses[CONTACTS] = errors.FloodWaitError(CONTACTS(0), capture=seconds)

    async def scenario():
        gate = reader(ar, 'first', clock)
        assert await limited(client, gate, 'list_contacts', query='sample') == seconds
        assert gate.state.cooldown_remaining() == 0
        assert 0 < await limited(client, gate, 'get_contact', user_id='200') <= seconds
        assert len(client.calls) == 1

        ar.release(ACCOUNT, *gate.state.lease)
        gate = reader(ar, 'second', clock)
        assert 0 < await limited(client, gate, 'list_contacts', offset=1) <= seconds
        assert len(client.calls) == 1
        starts = []

        async def synthetic():
            starts.append(clock())

        for phase in ('provider_send', 'telegram_media'):
            await gate.call(synthetic, phase)
        assert starts == [0, 1]
        status = store.get_sync_status(key, refresh=True)
        source = next(s for s in status['sources'] if s['account'] == ACCOUNT)
        assert source['operations']['contact_book']['retry_at']
        assert source['outbound']['sender'] != 'cooling_down'

        with store.pool.connection() as c:
            c.execute("UPDATE collector_health SET operations=jsonb_set(operations,'{contact_book,retry_at}',"
                      "to_jsonb(clock_timestamp()-interval '1 second')) WHERE account=%s", (ACCOUNT,))
        client.responses[CONTACTS] = SimpleNamespace(contacts=[SimpleNamespace(user_id=200)], users=[types.User(200)])
        answer = await execute(client, job('get_contact', {'user_id': '200'}), governor=gate)
        assert answer['data']['found'] and len(client.calls) == 2

    asyncio.run(scenario())


# spec: ANYM-106
def test_global_wait_still_blocks_contacts_and_other_flood_errors_remain_global(archive):
    ar, store, _, _ = archive
    client = Client()

    async def scenario():
        gate = reader(ar, 'single', Clock())
        gate.state.defer(300)
        assert 0 < await limited(client, gate, 'list_contacts') <= 300
        assert not client.calls
        with store.pool.connection() as c:
            c.execute('UPDATE collector_health SET cooldown_until=NULL WHERE account=%s', (ACCOUNT,))
        client.responses[CONTACTS] = errors.FloodError(CONTACTS(0), 'FLOOD_UNKNOWN')
        assert await limited(client, gate, 'get_contact', user_id='200') == 60
        assert gate.state.cooldown_remaining() > 0
        assert len(client.calls) == 1

    asyncio.run(scenario())


# spec: ANYM-673
def test_contact_receipt_reports_retry_after_while_one_ordinary_send_finishes(sender):
    from messaging_service.commands import CommandWorker
    from messaging_service.outgoing import OutgoingWorker

    s, _, key, _, state = sender
    s.set_messenger_operations(state.account, ['list_contacts'])
    reader_key = s.issue_key('contact-reader', [state.account], permissions=['read', 'contacts-read'])
    call = s.execute_messenger_operation(reader_key, state.account, 'list_contacts', parameters={'query': 'sample'},
                                         request_id='contact-lookup-001')
    client, clock = Client(), Clock()
    client.responses[CONTACTS] = errors.FloodWaitError(CONTACTS(0), capture=9928)
    gate = RequestGovernor(state, clock=clock, sleep=clock.sleep)
    sends = []

    async def read(row):
        return await execute(client, row, governor=gate)

    async def fake_send(row):
        async def accept():
            sends.append(row['id'])
            return {'provider_message_id': '31'}
        return await gate.call(accept, 'provider_send', before=row['_preflight'])

    async def scenario():
        assert await CommandWorker(state, read).once()
        receipt = s.get_messenger_operation(reader_key, call['operation_id'])
        assert receipt['status'] == 'failed' and receipt['error_code'] == 'rate_limited'
        assert receipt['result']['data'] == {'code': 'rate_limited', 'retry_after': 9928}
        assert not receipt['automatic_retry'] and len(client.calls) == 1
        send_id = submit(s, key)['send_id']
        worker = OutgoingWorker(state, fake_send)
        assert await worker.once()
        assert s.get_send_status(key, send_id)['status'] == 'sent'
        assert submit(s, key)['send_id'] == send_id
        assert not await worker.once() and sends == [send_id]

    asyncio.run(scenario())


# spec: ANYM-106
def test_failed_method_deadline_write_keeps_a_durable_account_pause(archive, monkeypatch):
    ar, _, _, _ = archive
    gate = reader(ar, 'single', Clock())
    read = gate.state.contact_wait

    def broken_write(seconds=0):
        if seconds:
            raise TimeoutError()
        return read()

    monkeypatch.setattr(gate.state, 'contact_wait', broken_write)
    client = Client()
    client.responses[CONTACTS] = errors.FloodWaitError(CONTACTS(0), capture=9928)
    assert asyncio.run(limited(client, gate, 'list_contacts')) == 9928
    assert gate.state.cooldown_remaining() > 9900


# spec: ANYM-106
def test_flood_wait_without_a_matching_contact_rpc_is_never_scoped(archive):
    ar, _, _, _ = archive
    gate = reader(ar, 'single', Clock())
    client = Client()
    client.responses[CONTACTS] = errors.FloodWaitError(None, capture=30)
    assert asyncio.run(limited(client, gate, 'get_contact', user_id='200')) == 30
    assert gate.state.cooldown_remaining() > 0 and gate.state.contact_wait() == 0
