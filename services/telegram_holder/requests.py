"""Dispatch verified read requests on an already authenticated Telegram connection.

The holder lifecycle supplies the main and exported senders.
"""

import asyncio

from .wire import RequestRefused, pack, unpack
from telethon import errors, functions


READ_REQUESTS = frozenset({
    functions.channels.GetChannelsRequest,
    functions.channels.GetFullChannelRequest,
    functions.channels.GetMessagesRequest,
    functions.channels.GetParticipantsRequest,
    functions.contacts.GetBlockedRequest,
    functions.contacts.GetContactsRequest,
    functions.contacts.ResolveUsernameRequest,
    functions.messages.CheckChatInviteRequest,
    functions.messages.GetChatInviteImportersRequest,
    functions.messages.GetChatsRequest,
    functions.messages.GetDialogsRequest,
    functions.messages.GetForumTopicsRequest,
    functions.messages.GetFullChatRequest,
    functions.messages.GetHistoryRequest,
    functions.messages.GetMessagesReactionsRequest,
    functions.messages.GetMessagesRequest,
    functions.messages.GetRepliesRequest,
    functions.messages.SearchGlobalRequest,
    functions.messages.SearchRequest,
    functions.users.GetFullUserRequest,
    functions.users.GetUsersRequest,
})
MEDIA_REQUESTS = frozenset({functions.upload.GetFileRequest})


# Classified separately and denied on every read socket. Call setup stays with the broker.
MUTATIONS = frozenset({
    functions.account.UpdateNotifySettingsRequest,
    functions.account.UpdateProfileRequest,
    functions.channels.DeleteMessagesRequest,
    functions.channels.EditAdminRequest,
    functions.channels.EditTitleRequest,
    functions.channels.InviteToChannelRequest,
    functions.channels.JoinChannelRequest,
    functions.channels.LeaveChannelRequest,
    functions.channels.ReadHistoryRequest,
    functions.channels.ToggleSlowModeRequest,
    functions.contacts.BlockRequest,
    functions.contacts.DeleteContactsRequest,
    functions.contacts.ImportContactsRequest,
    functions.contacts.UnblockRequest,
    functions.folders.EditPeerFoldersRequest,
    functions.messages.AddChatUserRequest,
    functions.messages.CreateChatRequest,
    functions.messages.DeleteChatUserRequest,
    functions.messages.DeleteMessagesRequest,
    functions.messages.EditChatAboutRequest,
    functions.messages.EditChatAdminRequest,
    functions.messages.EditChatDefaultBannedRightsRequest,
    functions.messages.EditChatTitleRequest,
    functions.messages.EditExportedChatInviteRequest,
    functions.messages.EditMessageRequest,
    functions.messages.ForwardMessagesRequest,
    functions.messages.GetBotCallbackAnswerRequest,
    functions.messages.GetDhConfigRequest,
    functions.messages.HideChatJoinRequestRequest,
    functions.messages.ImportChatInviteRequest,
    functions.messages.MarkDialogUnreadRequest,
    functions.messages.ReadHistoryRequest,
    functions.messages.SendMediaRequest,
    functions.messages.SendMessageRequest,
    functions.messages.SendReactionRequest,
    functions.messages.SendVoteRequest,
    functions.messages.UnpinAllMessagesRequest,
    functions.messages.UpdatePinnedMessageRequest,
    functions.phone.ConfirmCallRequest,
    functions.phone.DiscardCallRequest,
    functions.phone.RequestCallRequest,
    functions.phone.SendSignalingDataRequest,
    functions.upload.SaveBigFilePartRequest,
    functions.upload.SaveFilePartRequest,
})


# Only the fixed errors mapped by the callback executor. Never transmit RPC text.
# Only definitive per-user join decisions can let the collector advance the batch.
JOIN_ERRORS = {code: errors.rpcerrorlist.rpc_errors_dict[code] for code in (
    'HIDE_REQUESTER_MISSING', 'USER_ALREADY_PARTICIPANT', 'INPUT_USER_DEACTIVATED',
    'USER_ID_INVALID', 'USER_CHANNELS_TOO_MUCH', 'CHANNELS_TOO_MUCH',
)}

CALLBACK_ERRORS = {error.__name__: error for error in (
    errors.DataInvalidError, errors.PasswordMissingError, errors.MessageIdInvalidError,
    errors.MsgIdInvalidError, errors.PeerIdInvalidError, errors.ChannelInvalidError,
    errors.ChannelPrivateError, errors.BotResponseTimeoutError, errors.rpcerrorlist.TimeoutError,
)}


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
            # The reader's MemorySession does not know the holder's home DC.
            # Telegram refuses exporting authorization back to that same DC.
            if dc_id is None or dc_id == getattr(getattr(main, 'session', None), 'dc_id', None):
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
