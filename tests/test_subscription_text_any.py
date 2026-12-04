"""Text selection through the normal subscription matcher and webhook queue."""
import json

import pytest
from starlette.testclient import TestClient

from messaging_service.app import create_app
from messaging_service.event_delivery import dispatch_hints

from messaging_service.store import APIError
from messaging_service.subscriptions import match_subscriptions
from test_event_delivery import call, identity, receiver


# spec: ANYM-1005
def test_outgoing_literals_gate_matches_and_webhooks_on_the_original_event(seeded, tmp_path):
    store, _, _ = seeded
    token = identity(store)
    with TestClient(create_app(store, ['testserver'])) as client:
        result = client.post('/mcp', headers={'Authorization': 'Bearer ' + token,
            'Accept': 'application/json, text/event-stream'}, json={'jsonrpc': '2.0', 'id': 1,
            'method': 'tools/call', 'params': {'name': 'create_subscription', 'arguments': {
                'chat_ids': ['telegram-demo-chat'], 'direction': 'outgoing', 'text_any': ['нужен счёт', '50%_']}}})
        sub = result.json()['result']['structuredContent']
    assert sub['text_any'] == ['нужен счёт', '50%_']
    assert sub['kinds'] == ['message.created']
    sid = sub['subscription_id']
    rid, _ = receiver(store, token, tmp_path)
    call(store, token, 'configure_subscription_delivery', sid, 1, rid)

    def publish(body, direction='outgoing'):
        with store.pool.connection() as c:
            c.execute('UPDATE messages SET body=%s,direction=%s WHERE id=%s', (body, direction, 'demo-tg-1'))
            return store.append_event(c, 'telegram-demo', 'demo-tg-1', 'message.created', 'live')

    def hints():
        with store.pool.connection() as c:
            return c.execute("SELECT count(*) AS n FROM subscription_outbox WHERE subscription=%s AND kind='events'",
                (sid,)).fetchone()['n']

    publish('нужен счёт', 'incoming')
    publish('скидка 50AA')
    match_subscriptions(store)
    assert hints() == 0
    first = publish('Пишу: НУЖЕН СЧЁТ сегодня')
    second = publish('скидка 50%_ на товар')
    last = publish('слова нужен и счёт порознь')
    match_subscriptions(store)
    page = store.get_subscription_events(token, sid)
    assert [item['event_id'] for item in page['items']] == [first, second]
    assert all('body' not in item for item in page['items'])
    assert page['subscription']['matched_through'] == last
    assert hints() == 1
    received = []
    def receive(endpoint, body, headers, **kwargs):
        received.append(json.loads(body))
        return 204
    assert dispatch_hints(store, transport=receive, resolver=lambda *a, **k: ['93.184.216.34'])['delivered'] == 1
    assert [hint['subscription_id'] for hint in received] == [sid]
    assert all('text_any' not in hint and 'body' not in hint for hint in received)


# spec: ANYM-1005
def test_invalid_text_filter_cannot_become_an_unfiltered_subscription(seeded):
    store, _, _ = seeded
    token = identity(store)
    for terms in ([], ['  '], ['a'] * 17, ['x' * 129], 'word', [1]):
        with pytest.raises(APIError, match='invalid_filter'):
            store.create_subscription(token, ['telegram-demo-chat'], text_any=terms)


# spec: ANYM-1005
def test_dynamic_text_filter_checks_chat_access_and_edited_revision(seeded):
    from test_subscriptions import emit
    store, _, _ = seeded
    token = identity(store)
    store.set_dynamic_subscriptions(True)
    try:
        sub = store.create_subscription(token, sources={'all_visible_chats': True},
            kinds=['message.edited'], text_any=['Straße'])
        def update(message):
            with store.pool.connection() as c:
                c.execute("UPDATE messages SET body='STRASSE' WHERE id=%s", (message,))
            return emit(store, message, kind='message.edited')
        with store.pool.connection() as c:
            other = c.execute("SELECT id FROM messages WHERE account='whatsapp-demo-1' LIMIT 1").fetchone()['id']
        update(other)
        target = update('demo-tg-1')
        emit(store, 'demo-tg-1')
        match_subscriptions(store)
        events = store.get_subscription_events(token, sub['subscription_id'])
        assert [item['event_id'] for item in events['items']] == [target]
    finally:
        store.set_dynamic_subscriptions(False)
