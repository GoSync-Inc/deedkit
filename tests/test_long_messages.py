"""Platform-aware ordinary sends. All providers are synthetic."""
import asyncio

import pytest

from messaging_service.outgoing import dispatch_payload
from messaging_service.store import APIError
from test_messages_send import ACCOUNT, CHAT, world as world  # noqa: F401


# spec: ANYM-1014
def test_long_preview_one_request_and_ordered_dispatch(world):
    text = 'я' * 3900 + '\n\n' + 'b' * 4096 + '👨‍👩‍👧'
    args = dict(to=CHAT, account=ACCOUNT, text=text)
    preview = world.call(**args, dry_run=True)
    parts = preview['preview']['text']['parts']
    assert parts == [text[:3902], text[3902:7998], text[7998:]]
    assert not world.texts
    call = dict(confirm_token=preview['confirm_token'], wait_s=0)
    assert world.call(**call)['state'] == 'running'
    assert world.call(**call)['state'] == 'running'
    assert world.drive(**call)['state'] == 'succeeded'
    assert [dispatch_payload(job, 'telegram')['text'] for job in world.texts] == parts
    assert world.drive(**call)['state'] == 'succeeded' and len(world.texts) == 3


# spec: ANYM-1014
def test_partial_failure_blocks_remainder_and_duplicates(world):
    args = dict(account=ACCOUNT, chat_id=CHAT, text='a' * 9000, request_id='synthetic-parts')
    row = world.s.send_message(world.key, **args)
    assert row['part_count'] == 3
    assert asyncio.run(world.outbox.once())
    assert world.s.send_message(world.key, **args)['status'] == 'queued'
    world.crash = True
    world.work()
    after = world.s.get_send_status(world.key, row['send_id'])
    assert after['status'] == 'unknown' and after['sent_count'] == 1
    assert [p['status'] for p in after['parts']] == ['sent', 'unknown', 'cancelled']
    with pytest.raises(APIError, match='duplicate_send_unresolved'):
        world.s.send_message(world.key, **{**args, 'request_id':'another-request','duplicate_guard':True})
    assert len(world.texts) == 2


# spec: ANYM-1014
def test_whatsapp_large_message_and_utf16_boundary(world):
    from messaging_service.collector_state import CollectorState
    from messaging_service.envelope import stable_id
    from messaging_service.outgoing import OutgoingWorker
    from test_archive import event
    account, peer = 'long-whatsapp', 'fixture@c.us'
    archive = world.archive
    archive.register(account, 'whatsapp', 'Synthetic WhatsApp', discover=True)
    archive.ingest(event(account=account, platform='whatsapp', chat=peer, provider_id='1', body='Synthetic'))
    archive.set_sending(account, True)
    key = world.s.issue_key('long-wa-agent', [account], permissions=['read', 'send'])
    chat = stable_id('chat', account, peer)
    lease = archive.acquire(account, 'long-wa-worker')
    state = CollectorState(archive, account, ('long-wa-worker', lease))
    state.phase('connection', 'connected', 'provider_ready')
    seen = []

    async def synthetic(job):
        seen.append(dispatch_payload(job, 'whatsapp')['text'])
        return {'provider_message_id': str(len(seen))}

    worker = OutgoingWorker(state, synthetic)
    try:
        for index, text in enumerate(['я' * 65536, 'x' * 65535 + '😀z']):
            row = world.s.send_message(key, account=account, chat_id=chat, text=text, request_id=f'long-wa-{index}')
            while asyncio.run(worker.once()):
                pass
            assert world.s.get_send_status(key, row['send_id'])['status'] == 'sent'
        assert seen == ['я' * 65536, 'x' * 65535, '😀z']
    finally:
        archive.release(account, 'long-wa-worker', lease)


# spec: ANYM-1014
@pytest.mark.parametrize('symbol', ['👨‍👩‍👧', '🇮🇩', '👍🏼', 'е́', '\r\n'])
def test_telegram_boundary(symbol):
    from messaging_service.long_messages import split
    assert split('telegram', 'a' * 4095 + symbol + 'b') == ['a' * 4095, symbol + 'b']
    assert split('telegram', '😀' * 4096) == ['😀' * 4096]


# spec: ANYM-1014
def test_lost_lease_does_not_release_waiting_part(world):
    req = dict(account=ACCOUNT, chat_id=CHAT, text='a' * 9000, request_id='long-lost-lease')
    first = world.s.send_message(world.key, **req)
    claimed = world.outbox.claim()
    assert claimed['id'] == first['send_id'] and world.outbox.claim() is None
    with world.s.pool.connection() as c:
        c.execute("UPDATE outgoing_messages SET lease_epoch=-1 WHERE id=%s", (claimed['id'],))
    assert world.s.get_send_status(world.key, first['send_id'])['status'] == 'unknown'
    world.work()
    assert world.s.send_message(world.key, **req)['status'] == 'unknown'
    assert not world.texts


# spec: ANYM-1014
def test_partial_definite_failure_is_not_resumable(world):
    args = dict(to=CHAT, text='a' * 9000, request_id='long-stop-after-first', wait_s=0)
    assert world.call(**args)['state'] == 'running'
    assert asyncio.run(world.outbox.once())
    world.archive.set_sending(ACCOUNT, False)
    world.work()
    result = world.call(**args)
    assert result['state'] == 'failed' and not result['resumable']
    assert result['steps'][0]['progress']['sent_count'] == 1
    world.archive.set_sending(ACCOUNT, True)
    assert world.drive(**args, resume=True)['state'] == 'failed'
    assert len(world.texts) == 1


# spec: ANYM-1014
def test_rate_admission_before_inserting_any_part(world):
    with pytest.raises(APIError, match='rate_limited'):
        world.s.send_message(world.key, account=ACCOUNT, chat_id=CHAT, text='y' * (4096*60+1),
                             request_id='long-rate-gate')
    assert world.outbox.claim() is None


# spec: ANYM-1014
def test_text_only_key_over_the_old_http_limit(world):
    from starlette.testclient import TestClient
    from messaging_service.app import create_app
    key = world.s.issue_key('long-text-only', [ACCOUNT], permissions=['read', 'send'])
    text = 'текст ' * 4000
    with TestClient(create_app(world.s, ['testserver'])) as client:
        headers = {'Authorization':'Bearer '+key}
        response = client.post('/v1/messages_send', headers=headers, json={'to':CHAT,'text':text,'dry_run':True})
        assert response.status_code == 200
        assert ''.join(response.json()['preview']['text']['parts']) == text
        response = client.post('/v1/send_message', headers=headers, json={'account':ACCOUNT,'chat_id':CHAT,
                               'text':text,'request_id':'synthetic-multi-http'})
        assert response.status_code == 200 and response.json()['part_count'] == 6


# spec: ANYM-1014
def test_premium_observed_at_connection_and_replaced_on_downgrade(world):
    state = world.state
    state.phase('connection', 'connected', 'provider_ready', self_provider_id='123', telegram_premium=True)
    args = dict(account=ACCOUNT, chat_id=CHAT, text='ю' * 8192)
    premium = world.s.preview_message(world.key, **args)
    assert premium['provider_text'] == args['text'] and 'parts' not in premium
    preview = world.call(to=CHAT, text=args['text'], dry_run=True)
    longer = world.s.preview_message(world.key, **{**args, 'text':args['text']+'!'})
    assert longer['parts'] == [args['text'], '!']
    state.phase('connection', 'connected', 'provider_ready', self_provider_id='123')
    with pytest.raises(APIError, match='preview_stale'):
        world.call(confirm_token=preview['confirm_token'], wait_s=0)
    assert world.s.preview_message(world.key, **args)['parts'] == ['ю'*4096]*2
    assert world.outbox.claim() is None


# spec: ANYM-1014
def test_dedicated_roles_and_restored_queue(world, tmp_path):
    from copy import copy
    from messaging_service.backup import quarantine_restore
    from test_db_role_isolation import RolePool, install, remove, refused, as_role
    from test_subscription_retention import snapshot_restored
    store = world.s
    gateway = install(store, 'gateway_role.sql', 'messaging_gateway')
    collector = install(store, 'collector_role.sql', 'messaging_collector', ACCOUNT)
    try:
        api = copy(store)
        api.pool = RolePool(store, gateway)
        first = api.send_message(world.key, account=ACCOUNT, chat_id=CHAT, text='a' * 9000,
                                 request_id='synthetic-role')
        refused(store, gateway, "UPDATE outgoing_messages SET status='sent'")
        with as_role(store, collector) as c:
            c.execute("UPDATE outgoing_messages SET status='dispatching' WHERE id=%s", (first['send_id'],))
            c.execute("UPDATE outgoing_messages SET status='sent',provider_message_id='7' WHERE id=%s",
                      (first['send_id'],))
        after = api.get_send_status(world.key, first['send_id'])
        assert [v['status'] for v in after['parts']] == ['sent', 'queued', 'waiting_part']
    finally:
        remove(store, collector)
        remove(store, gateway)
    with snapshot_restored(store, tmp_path) as restored:
        quarantine_restore(restored)
        with restored.pool.connection() as c:
            parts = c.execute('SELECT status FROM outgoing_messages ORDER BY part_number').fetchall()
            assert [row['status'] for row in parts] == ['sent', 'cancelled', 'cancelled']


# spec: ANYM-1014
def test_outgoing_upgrade_from_99(database, tmp_path):
    from test_subscription_retention import restore_database

    with restore_database(database, tmp_path / 'source', through=99) as source:
        with source.pool.connection() as c:
            count = c.execute('SELECT count(*) AS n FROM outgoing_messages').fetchone()['n']
        source.migrate()
        source.migrate()
        with source.pool.connection() as c:
            assert c.execute('SELECT count(*) AS n FROM outgoing_messages').fetchone()['n'] == count
            assert c.execute("SELECT value FROM probe_metadata WHERE name='schema_version'").fetchone()['value'] == '101'
            assert c.execute("""SELECT count(*) AS n FROM pg_trigger WHERE tgrelid='outgoing_messages'::regclass
                AND tgname IN ('outgoing_part_insert','outgoing_part_settle') AND tgenabled='O'""").fetchone()['n'] == 2


# spec: ANYM-1014
def test_trailing_newline_and_contact_binding(world):
    from messaging_service.long_messages import contact_step
    from messaging_service.outgoing import phone_step_id

    text = 'x' * 4095 + '😀\n'
    draft = world.call(to=CHAT, account=ACCOUNT, text=text, dry_run=True)
    assert draft['preview']['text']['parts'] == [text[:4095], '😀\n']
    world.call(confirm_token=draft['confirm_token'], wait_s=0)
    with world.s.pool.connection() as c:
        rows = c.execute('SELECT * FROM outgoing_messages ORDER BY part_number').fetchall()
        assert contact_step(c, rows[1]) == phone_step_id(rows[0]['request_id'])


# spec: ANYM-1014
def test_revocation_stops_after_the_first_piece(world):
    world.s.send_message(world.key, account=ACCOUNT, chat_id=CHAT, text='ж' * 9000, request_id='long-revoked')
    assert asyncio.run(world.outbox.once())
    world.s.set_access('send-agent', chats=[])
    world.work()
    assert len(world.texts) == 1
    with world.s.pool.connection() as c:
        rows = c.execute('SELECT status,error_code FROM outgoing_messages ORDER BY part_number').fetchall()
        assert [r['status'] for r in rows] == ['sent', 'cancelled', 'cancelled']
        assert rows[1]['error_code'] == 'send_access_changed'


# spec: ANYM-1014
def test_digest_covers_tail_and_reply_is_only_on_first_piece(world):
    from messaging_service.long_messages import split
    args = dict(account=ACCOUNT, chat_id=CHAT, text='x' * 5000)
    preview = world.s.preview_message(world.key, **args)
    assert preview['parts'] == split('telegram', args['text'])
    with pytest.raises(APIError, match='preview_mismatch'):
        world.s.send_message(world.key, **{**args, 'text': args['text'][:-1] + 'y'},
                             preview_digest=preview['preview_digest'], request_id='long-changed')
    assert world.outbox.claim() is None
    from test_messages_send import MESSAGE
    result = world.drive(reply_to=MESSAGE, text=args['text'], request_id='synthetic-long-reply')
    assert result['state'] == 'succeeded'
    assert [part['reply_provider_id'] for part in world.texts] == ['1', None]


# spec: ANYM-1014
def test_waiting_piece_direct_status_points_to_read_only_followup(world):
    from platform_contracts.agent import state_of

    send = world.s.send_message(world.key, account=ACCOUNT, chat_id=CHAT, text='x' * 5000,
                                request_id='waiting-part-lookup')
    second = send['parts'][1]['send_id']
    receipt = world.s.get_send_status(world.key, second)
    assert receipt['status'] == 'waiting_part'
    assert receipt['next_action'] == 'get_send_status' and receipt['automatic_retry'] is False
    assert state_of('messaging.send', receipt['status']) == 'pending'
    assert not world.texts
    assert asyncio.run(world.outbox.once())
    assert world.s.get_send_status(world.key, second)['status'] == 'queued'
    assert len(world.texts) == 1
