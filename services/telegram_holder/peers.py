"""Bounded TL entity handoff. Only the holder can consult the on-disk session."""
from collections import OrderedDict

from telethon import types, utils

from .wire import RequestRefused, pack


class Peers:
    def __init__(self):
        self.recent = OrderedDict()

    def observe(self, result):
        entities = result if isinstance(result, list) else [
            *(getattr(result, 'users', None) or ()), *(getattr(result, 'chats', None) or ())]
        for item in entities:
            if not isinstance(item, (types.User, types.Chat, types.Channel)):
                continue
            try:
                key = utils.get_peer_id(utils.get_input_peer(item, allow_self=False))
            except TypeError:  # a min entity cannot replace a usable hash
                continue
            self.recent[key] = item
            self.recent.move_to_end(key)
            if len(self.recent) > 1024:
                self.recent.popitem(last=False)

    def lookup(self, client, payload, dc):
        if dc is not None or not isinstance(payload, dict) or set(payload) != {'ids'}:
            raise RequestRefused('telegram_holder_request_refused')
        ids = payload['ids']
        if (not isinstance(ids, list) or not 1 <= len(ids) <= 64
                or any(type(i) is not int or not 0 < abs(i) < 2**63 for i in ids)):
            raise RequestRefused('telegram_holder_request_refused')
        result = []
        for key in dict.fromkeys(ids):
            if key in self.recent:
                result.append(self.recent[key])
                continue
            # A Telethon SQLite session keeps only the typed input peer and access hash.
            raw, kind = utils.resolve_id(key)
            try:
                peer = client.session.get_input_entity(kind(raw))
            except ValueError:
                continue
            if isinstance(peer, (types.InputPeerChat, types.InputPeerUser, types.InputPeerChannel)):
                result.append(peer)
        return pack(result)
