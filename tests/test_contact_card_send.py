"""A synthetic Telegram session resolves the peer from an archived contact at the public send boundary."""
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient
from telethon import functions, types
from telethon.sessions import MemorySession

from messaging_service import username_send
from messaging_service.app import create_app
from messaging_service.commands import CommandWorker
from messaging_service.telegram_operations import execute
from test_archive import event
from test_username_send import ACCOUNT, CHAT, TEXT, USER, count, telegram as telegram


def source(archive, provider_id='81', user=USER):
    contact = {'name': 'Synthetic Contact', 'phones': [{'number': '+12025550177', 'normalized': True}]}
    if user:
        contact['telegram_user_id'] = user
    return archive.ingest(event(account=ACCOUNT, chat='-42', provider_id=provider_id, metadata={
        'chat_type': 'group', 'message_kind': 'contact', 'contact': {'status': 'parsed', 'contacts': [contact]}}))['message']


class Provider:
    def __init__(self):
        self.session = MemorySession()
        self.calls = []

    async def __call__(self, request):
        assert isinstance(request, functions.users.GetUsersRequest)
        self.calls.append(request.id[0])
        user = types.User(id=int(USER), access_hash=87321, first_name='Verified Person')
        self.session.process_entities([user])
        return [user]


# spec: ANYM-1004
def test_first_dm_by_contact_card_previews_confirms_and_replays_once(telegram, monkeypatch):
    store, archive, state, key = telegram
    message = source(archive)
    provider = Provider()

    async def dispatch(*args):
        assert await CommandWorker(state, lambda job: execute(provider, job)).once()

    monkeypatch.setattr(username_send, '_wait', dispatch)
    with TestClient(create_app(store, ['testserver'])) as client:
        def post(method, **args):
            return client.post('/v1/'+method, headers={'Authorization': 'Bearer '+key}, json=args)

        args = dict(account=ACCOUNT, contact_message_id=message, text=TEXT)
        preview = post('preview_message', **args)
        assert preview.status_code == 200, preview.text
        shown = preview.json()
        assert shown['user_id'] == USER and shown['name'] == 'Verified Person' and shown['chat_id'] is None
        assert isinstance(provider.calls[0], types.InputUserFromMessage)
        assert provider.calls[0].msg_id == 81 and provider.calls[0].peer == types.InputPeerChat(42)
        assert count(store, 'outgoing_messages') == 0
        approved = dict(**args, preview_digest=shown['preview_digest'], request_id='contact-card-send')
        assert post('send_message', **{**approved, 'text': 'Different draft'}).json()['error'] == 'preview_mismatch'
        sent = post('send_message', **approved)
        assert sent.status_code == 200, sent.text
        assert sent.json()['chat_id'] == CHAT
        assert post('send_message', **approved).json()['send_id'] == sent.json()['send_id']
        assert len(provider.calls) == 2 and count(store, 'outgoing_messages') == 1


# spec: ANYM-1004
def test_messages_send_card_confirmation_delivers_the_same_peer_under_gateway_grant(telegram):
    import asyncio
    from messaging_service.outgoing import OutgoingWorker
    from messaging_service.send_intent import send
    from messaging_service.store import APIError

    store, archive, state, key = telegram
    message = source(archive)
    provider = Provider()
    sent = []

    from messaging_service.telegram_collector import TelethonProvider
    native = object.__new__(TelethonProvider)
    native.client = provider

    async def send_message(peer, text, **options):
        assert isinstance(peer, types.InputPeerUser) and peer.access_hash == 87321
        sent.append((str(peer.user_id), text))
        return SimpleNamespace(chat_id=peer.user_id, id=901)

    provider.send_message = send_message

    async def call(args):
        task = asyncio.create_task(send(store, key, args))
        while not task.done():
            await CommandWorker(state, lambda job: execute(provider, job)).once()
            await OutgoingWorker(state, native.send_text).once()
            await asyncio.sleep(0.01)
        return await task

    target = store.resolve_target(key, message)['target']
    assert target['contact_message_id'] == message and target['chat_id'] is None
    args = {'to': message, 'text': TEXT, 'dry_run': True}
    with pytest.raises(APIError, match='forbidden'):
        asyncio.run(call({**args, 'allow_open_username': False}))
    shown = asyncio.run(call(args))
    assert shown['preview']['recipient']['user_id'] == USER and sent == []
    confirm = {'confirm_token': shown['confirm_token'], 'wait_s': 5}
    with pytest.raises(APIError, match='forbidden'):
        asyncio.run(call({**confirm, 'allow_open_username': False}))
    assert asyncio.run(call(confirm))['state'] == 'succeeded'
    assert asyncio.run(call(confirm))['state'] == 'succeeded'
    assert sent == [(USER, TEXT)]


# spec: ANYM-1004
def test_unavailable_source_or_peer_refuses_without_opening_a_chat(telegram, monkeypatch):
    store, archive, state, key = telegram
    message = source(archive)
    phone_only = source(archive, '82', user=None)
    provider = Provider()

    class Unknown(Provider):
        async def __call__(self, request):
            self.calls.append(request)
            return [types.UserEmpty(int(USER))]

    unknown = Unknown()

    async def dispatch(*args):
        assert await CommandWorker(state, lambda job: execute(unknown, job)).once()

    monkeypatch.setattr(username_send, '_wait', dispatch)
    with TestClient(create_app(store, ['testserver'])) as client:
        def preview(token, msg=message, **changes):
            return client.post('/v1/preview_message', headers={'Authorization': 'Bearer '+token},
                               json={'account': ACCOUNT, 'contact_message_id': msg, 'text': TEXT, **changes})
        reader = store.issue_key('card-reader', [ACCOUNT], permissions=['read'])
        assert preview(reader).status_code == 403
        assert preview(key, account='telegram-demo').status_code == 404
        assert preview(key, msg=phone_only).json()['error'] == 'identity_unresolved'
        assert preview(key, username='@another').json()['error'] == 'invalid_arguments'
        assert unknown.calls == []
        refused = preview(key).json()
        assert refused['error'] == 'identity_unresolved' and 'Telegram' in refused['hint']
        assert USER not in str(refused) and len(unknown.calls) == 1
        assert count(store, 'outgoing_messages') == 0 and count(store, 'chats', f"id='{CHAT}'") == 0

        async def resolve(*args):
            assert await CommandWorker(state, lambda job: execute(provider, job)).once()
        monkeypatch.setattr(username_send, '_wait', resolve)
        digest = preview(key).json()['preview_digest']
        approved = {'account': ACCOUNT, 'text': TEXT, 'request_id': 'changed-card-send', 'preview_digest': digest}
        other = source(archive, '83')
        preview(key, msg=other)
        def send(msg):
            return client.post('/v1/send_message', headers={'Authorization': 'Bearer '+key},
                               json={**approved, 'contact_message_id': msg})
        assert send(other).json()['error'] == 'preview_mismatch'
        with store.pool.connection() as c:
            c.execute("UPDATE messages SET deleted=true WHERE id=%s", (message,))
        assert send(message).status_code == 404 and preview(key).status_code == 404
        assert count(store, 'outgoing_messages') == 0
