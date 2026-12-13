"""Dispatch verified read requests on an already authenticated Telegram connection.

The holder lifecycle supplies the main and exported senders.
"""

import asyncio

from .wire import RequestRefused, pack, unpack
from telethon import errors, functions


READ_REQUESTS =frozenset({
    functions.channels.GetChannelsRequest,
    functions.channels.GetFullChannelRequest,
    functions.channels.GetMessagesRequest,
    functions.contacts.ResolveUsernameRequest,
    functions.messages.GetChatsRequest,
    functions.messages.GetDialogsRequest,
    functions.messages.GetFullChatRequest,
    functions.messages.GetHistoryRequest,
    functions.messages.GetMessagesRequest,
    functions.messages.GetRepliesRequest,
    functions.messages.SearchRequest,
    functions.messages.SearchGlobalRequest,
    functions.users.GetFullUserRequest,
    functions.users.GetUsersRequest,
})
MEDIA_REQUESTS = frozenset({functions.upload.GetFileRequest})


def request_lane(request):
    if type(request) in READ_REQUESTS:
        return 'read'
    if type(request) in MEDIA_REQUESTS:
        return 'media'
    return None


async def invoke(main, exported, lane, frame, *, dc_id=None, timeout=20, waits=None, peers=None):
    request = unpack(frame)
    allowed_lane = request_lane(request)
    if (allowed_lane is None or lane != allowed_lane
            or (dc_id is not None and (lane != 'media' or type(dc_id) is not int or not 1 <= dc_id <= 255))):
        raise RequestRefused('telegram_holder_request_refused')
    if type(timeout) not in (int, float) or not 0 < timeout <= 30:
        raise RequestRefused('telegram_holder_timeout_invalid')
    if waits is not None:
        key = waits.key(main, request, dc_id)
        if remaining := waits.remaining(key):
            return {'rpc_error': 'flood_wait', 'seconds': remaining}
    try:
        async with asyncio.timeout(timeout):
            if dc_id is None:
                result = await main(request)
            else:
                async with exported(dc_id) as sender:
                    result = await sender(request)
    except errors.FloodWaitError as error:
        if waits is not None and error.seconds > 0:
            waits.record(key, error.seconds)
        return {'rpc_error': 'flood_wait', 'seconds': error.seconds}
    except errors.FileMigrateError as error:
        return {'rpc_error': 'file_migrate', 'dc_id': error.new_dc}
    except errors.RPCError:
        return {'rpc_error': 'provider_refused'}
    if peers is not None:
        peers.observe(result)
    return pack(result)
