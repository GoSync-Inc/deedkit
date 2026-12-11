"""Synthetic predicates from the Messaging MCP through the matcher and reference queue."""
import json

import pytest
from psycopg.types.json import Jsonb
from starlette.testclient import TestClient

from messaging_service.app import create_app
from messaging_service.store import APIError
from messaging_service.subscriptions import match_subscriptions
from test_event_delivery import call, identity, receiver
from test_subscriptions import chat_message, dynamic_key


def create_via_mcp(store, token, arguments):
    with TestClient(create_app(store, ['testserver'])) as client:
        response = client.post('/mcp', headers={'Authorization': 'Bearer ' + token,
            'Accept': 'application/json, text/event-stream'}, json={'jsonrpc': '2.0', 'id': 1,
            'method': 'tools/call', 'params': {'name': 'create_subscription', 'arguments': arguments}})
        result = response.json()['result']
        assert not result.get('isError'), result.get('content')
        return result['structuredContent']


def publish(store, message, body, direction, kind='message.created'):
    with store.pool.connection() as c:
        account = c.execute('UPDATE messages SET body=%s,direction=%s WHERE id=%s RETURNING account',
            (body, direction, message)).fetchone()['account']
        return store.append_event(c, account, message, kind, 'live')


# spec: ANYM-1006
def test_predicate_from_mcp_gates_queue_on_exact_revision(seeded, tmp_path):
    store, _, _ = seeded
    token = identity(store)
    predicate = {'words': ['счёт', 'café'], 'substrings': ['50%_ off'], 'regex': r'INV-[0-9]{3}\b',
                 'exclude_prefixes': ['бот:']}
    sub = create_via_mcp(store, token, {'chat_ids': ['telegram-demo-chat'], 'direction': 'both',
        'kinds': ['message.created', 'message.edited'], 'text_predicate': predicate})
    assert sub['text_predicate'] == predicate
    sid = sub['subscription_id']
    rid, _ = receiver(store, token, tmp_path)
    call(store, token, 'configure_subscription_delivery', sid, 1, rid)
    for body in ('пересчёт', 'счётчик', 'счёт_2', 'БоТ: (счёт)', '50xx off', 'INV-1234'):
        publish(store, 'demo-tg-1', body, 'incoming')
    match_subscriptions(store)
    with store.pool.connection() as c:
        assert not c.execute("SELECT FROM subscription_outbox WHERE subscription=%s AND kind='events'", (sid,)).fetchall()
    matches = [publish(store, 'demo-tg-1', body, direction, 'message.edited') for body, direction in (
        ('(СЧЁТ)!', 'outgoing'), ('CAFE\u0301', 'incoming'), ('offer 50%_ OFF now', 'outgoing'), ('INV-123', 'incoming'))]
    last = publish(store, 'demo-tg-1', 'unrelated', 'incoming')
    match_subscriptions(store)
    page = store.get_subscription_events(token, sid)
    assert [item['event_id'] for item in page['items']] == matches
    assert page['subscription']['matched_through'] == last
    assert all('body' not in item for item in page['items'])
    with store.pool.connection() as c:
        hints = c.execute("SELECT * FROM subscription_outbox WHERE subscription=%s AND kind='events'", (sid,)).fetchall()
        assert len(hints) == 1 and 'INV-123' not in json.dumps(hints, default=str)


# spec: ANYM-1006
def test_unavailable_transcript_and_invalid_predicates_refused(seeded):
    store, _, _ = seeded
    token = identity(store)
    from messaging_service.subscriptions import create_subscription
    with store.authorized(token, 'create_subscription') as (c, principal), c.transaction(force_rollback=True):
        c.execute('ALTER FUNCTION public.subscription_transcript_candidate(uuid,bigint) RENAME TO unavailable_reader')
        for kinds in (['file.transcript.ready'], ['message.created', 'file.transcript.ready']):
            with pytest.raises(APIError, match='transcript_predicate_unavailable'):
                create_subscription(store, c, principal, ['telegram-demo-chat'], kinds=kinds,
                                    text_predicate={'words': ['ready']})
    for predicate in ({}, {'words': ['two words']}, {'words': []}, {'typo': True}, {'exclude_own_sends': 1},
                      {'regex': '(?=x)'}, {'regex': r'(abc)\1'}, {'regex': 'x' * 129}, {'regex': 'a*'},
                      {'exclude_prefixes': [' ']}, {'substrings': ['x'] * 17}):
        with pytest.raises(APIError, match='invalid_filter'):
            store.create_subscription(token, ['telegram-demo-chat'], text_predicate=predicate)
    with pytest.raises(APIError, match='invalid_filter'):
        store.create_subscription(token, ['telegram-demo-chat'], text_any=['one'], text_predicate={'words': ['two']})


# spec: ANYM-1006
def test_dynamic_own_sends_require_unique_confirmed_wire_receipt(seeded):
    store, _, _ = seeded
    store.set_dynamic_subscriptions(True)
    try:
        with store.pool.connection() as c:
            c.execute("UPDATE chats SET provider_chat=id WHERE id IN ('telegram-demo-chat','whatsapp-demo-1-chat')")
        token = dynamic_key(store)
        with store.authorized(token) as (_, owner):
            actor = owner.copy()
        # A second credential of the very same principal must retain its own wakes.
        other = dynamic_key(store)
        with store.authorized(other) as (_, second):
            other_key = second['key_id']
        sub = create_via_mcp(store, token, {'sources': {'all_visible_chats': True},
            'direction': 'outgoing', 'text_predicate': {'exclude_own_sends': True}})
        def event(name, *, key=None, status='sent', wire=False, ambiguous=False, account='whatsapp-demo-1'):
            chat = account + '-chat'
            mid = chat_message(store, chat, name, account=account)
            if key:
                with store.pool.connection() as c:
                    provider_chat = c.execute('SELECT provider_chat FROM chats WHERE id=%s', (chat,)).fetchone()['provider_chat']
                    for index, receipt_key in enumerate([key, other_key] if ambiguous else [key]):
                        ref = {'provider_message_id': name, 'provider_chat_id': provider_chat}
                        send_id = 'send-' + name + str(index)
                        c.execute('''INSERT INTO outgoing_messages(id,principal,key_id,scope_version,key_permission_version,
                            request_id,request_hash,account,chat,provider_chat,body,status,provider_message_id,archive_reference)
                            VALUES(%s,%s,%s,1,1,%s,%s,%s,%s,%s,'Synthetic',%s,%s,%s)''',
                            (send_id, actor['id'], receipt_key, send_id, 'a' * 64, account, chat, provider_chat, status,
                             'requested-' + name if wire else name, Jsonb(ref) if wire else None))
            return publish(store, mid, 'Synthetic text', 'outgoing')
        event('own-tg', key=actor['key_id'], account='telegram-demo')
        event('own-wire', key=actor['key_id'], wire=True)
        expected = [event('manual'), event('other-key', key=other_key), event('uncertain', key=actor['key_id'], status='unknown'),
                    event('ambiguous', key=actor['key_id'], ambiguous=True)]
        match_subscriptions(store)
        page = store.get_subscription_events(token, sub['subscription_id'])
        assert [item['event_id'] for item in page['items']] == expected
    finally:
        store.set_dynamic_subscriptions(False)


# spec: ANYM-1006
def test_regex_body_budget_and_static_whatsapp_scope(seeded):
    store, _, _ = seeded
    token = dynamic_key(store)
    sub = store.create_subscription(token, ['whatsapp-demo-1-chat'], text_predicate={'regex': 'Z$'})
    wa = chat_message(store, 'whatsapp-demo-1-chat', 'synthetic-wa', account='whatsapp-demo-1')
    publish(store, 'demo-tg-1', 'Z', 'incoming')
    publish(store, wa, 'Z', 'outgoing')
    first = publish(store, wa, 'a' * 65535 + 'Z', 'incoming')
    last = publish(store, wa, 'a' * 65536 + 'Z', 'incoming')
    match_subscriptions(store)
    page = store.get_subscription_events(token, sub['subscription_id'])
    assert [item['event_id'] for item in page['items']] == [first]
    assert page['subscription']['matched_through'] == last


# spec: ANYM-1006
def test_python_client_forwards_legacy_and_new_predicates():
    import httpx
    from anymsg.client import Client
    seen = []
    def backend(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={'subscription_id': 'fixture'})
    with Client('https://synthetic.test', 'synthetic', transport=httpx.MockTransport(backend)) as client:
        client.create_subscription(chat_ids=['fixture'], text_any=['50%_'])
        client.create_subscription(chat_ids=['fixture'], direction='both', text_predicate={'exclude_prefixes': ['BOT']})
    assert seen[0]['text_any'] == ['50%_'] and 'text_predicate' not in seen[0]
    assert seen[1]['text_predicate'] == {'exclude_prefixes': ['BOT']} and seen[1]['direction'] == 'both'
