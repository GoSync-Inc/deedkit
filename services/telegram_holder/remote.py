"""Telethon read methods backed by a holder request transport, with an in-memory cache."""

from dataclasses import dataclass

from .requests import request_lane
from .wire import RequestRefused, pack, unpack
from telethon import TelegramClient, errors, types, utils
from telethon.sessions import MemorySession


@dataclass(frozen=True)
class RemoteSender:
    dc_id: int


class RemoteSession(MemorySession):
    def __init__(self, invoke):
        super().__init__()
        self.invoke = invoke

    async def get_input_entity(self, key):
        try:
            return super().get_input_entity(key)
        except ValueError:
            if not (type(key) is int or isinstance(key, (types.PeerUser, types.PeerChannel, types.PeerChat))):
                raise
        marked = utils.get_peer_id(key)
        result = unpack(await self.invoke('entities', {'ids': [marked]}, None))
        if not result:
            raise ValueError('holder_entity_unknown')
        entity = result[0]
        peer = utils.get_input_peer(entity, allow_self=False)
        if utils.get_peer_id(peer) != marked:
            raise RequestRefused('telegram_holder_wrong_peer')
        self.process_entities(result)
        return peer


class RemoteTelegramClient(TelegramClient):
    def __init__(self, invoke, *, entities=True, me=None):
        session = RemoteSession(invoke) if entities else MemorySession()
        super().__init__(session, 1, 'holder-transport', receive_updates=False,
                         request_retries=0, auto_reconnect=False, flood_sleep_threshold=0)
        self.invoke = invoke
        if me is not None:
            self.session.process_entities([me])
            self._mb_entity_cache.set_self_user(me.id, me.bot, me.access_hash)

    async def connect(self):
        raise RequestRefused('telegram_holder_provider_connection_refused')

    async def _get_cdn_client(self, cdn_redirect):
        raise RequestRefused('telegram_holder_cdn_unsupported')

    async def _borrow_exported_sender(self, dc_id):
        return RemoteSender(dc_id)

    async def _return_exported_sender(self, sender):
        # No local pool or connection is retained for a remote DC reference.
        return None

    async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
        lane = request_lane(request)
        if lane is None:
            raise RequestRefused('telegram_holder_request_refused')
        await request.resolve(self, utils)
        dc_id = sender.dc_id if isinstance(sender, RemoteSender) else None
        reply = await self.invoke(lane, pack(request), dc_id)
        error = reply.get('rpc_error') if isinstance(reply, dict) else None
        if error == 'flood_wait' and type(reply.get('seconds')) is int and reply['seconds'] >= 0:
            raise errors.FloodWaitError(request, capture=reply['seconds'])
        if error == 'file_migrate' and lane == 'media' and type(reply.get('dc_id')) is int:
            raise errors.FileMigrateError(request, capture=reply['dc_id'])
        if error is not None:
            raise RequestRefused('telegram_holder_provider_refused')
        result = unpack(reply)
        self.session.process_entities(result)
        return result
