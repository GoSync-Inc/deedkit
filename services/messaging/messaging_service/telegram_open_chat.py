"""Resolve an opted-in first Telegram DM through the existing collector session."""
import re

from telethon import errors, functions, types, utils

from .telegram_operations import number_id, reject, safe_text

USERNAME = re.compile(r'[a-z][a-z0-9_]{3,31}', re.ASCII)


async def cached_user(client, uid):
    try:
        peer = await utils.maybe_async(client.session.get_input_entity(types.PeerUser(uid)))
    except ValueError:
        return None
    if isinstance(peer, types.InputPeerUser) and peer.user_id == uid and peer.access_hash:
        return peer
    return None


async def send_peer(client, job):
    """Pass the exact verified user to Telethon, including after a collector restart."""
    provider_id = int(job['provider_chat'])
    peer = await cached_user(client, provider_id)
    if peer is None or str(peer.user_id) != job['contact_user_id']:
        from .outgoing import SendRejected
        raise SendRejected('send_target_invalid')
    return peer


async def contact_input_user(client, source):
    """Use a full session peer, or ask Telegram in the context of this card's source message."""
    uid = number_id(source['user'])
    peer = await cached_user(client, uid)
    if peer is not None:
        return utils.get_input_user(peer)
    source_id, kind = utils.resolve_id(number_id(source['chat'], marked=True))
    try:
        peer = await utils.maybe_async(client.session.get_input_entity(kind(source_id)))
    except ValueError:
        reject('identity_unresolved')
    msg_id = number_id(source['message'])
    if msg_id > 2**31-1:
        reject('identity_unresolved')
    return types.InputUserFromMessage(peer, msg_id, uid)


async def open_by_username(client, job, parameters, rpc, collection_policy, allowed_provider_id):
    """ANYM-643: one contacts.ResolveUsername, a person or a bot user (never a channel or group; owner 11-09: a bot
    answers with `is_bot: true`). The resolve is a read
    in its own governor scope, so its flood wait pauses no send; the chat row is the worker's, after it rechecks
    authority (commands.finish_open_username). Telethon keeps the user's access hash in its session."""
    from .commands import CommandRejected
    from .telegram_governor import ProviderRateLimited
    username = parameters.get('username')
    card = job.get('contact_source') if 'contact_message_id' in parameters else None
    if ((card is None and (not isinstance(username, str) or not USERNAME.fullmatch(username)))
            or (card is not None and username is not None) or type(parameters.get('create', False)) is not bool):
        reject('invalid_parameters')
    if not collection_policy()['discover_chats']:
        reject('chat_not_collected')
    if job.get('lookup_allowed') is not True:
        reject('rate_limited')
    asked = []

    async def resolve():
        if card:
            if not allowed_provider_id(card['user']) or not allowed_provider_id(card['chat']):
                reject('chat_not_collected')
            input_user = await contact_input_user(client, card)
            asked.append(True)
            return await client(functions.users.GetUsersRequest([input_user]))
        asked.append(True)
        return await client(functions.contacts.ResolveUsernameRequest(username))
    try:
        resolved = await rpc(resolve, scope='resolve_username')
    except ProviderRateLimited as exc:
        refusal = CommandRejected('rate_limited', retry_after=exc.seconds)
        # A pause the governor already held refuses before Telegram is asked: no lookup is spent.
        refusal.provider_lookup = bool(asked)
        raise refusal from None
    except (errors.UsernameNotOccupiedError, errors.UsernameInvalidError):
        reject('username_not_found')
    except (errors.PeerIdInvalidError, errors.UserIdInvalidError, errors.MsgIdInvalidError,
            errors.MessageIdInvalidError, errors.ChannelPrivateError, errors.UserNotMutualContactError):
        reject('identity_unresolved' if card else 'username_not_found')
    if card:
        user = resolved[0] if isinstance(resolved, list) and len(resolved) == 1 else None
        if (not isinstance(user, types.User) or str(user.id) != card['user'] or user.deleted or user.min
                or not user.access_hash):
            reject('identity_unresolved')
    else:
        peer = getattr(resolved, 'peer', None)
        if not isinstance(peer, types.PeerUser):
            reject('recipient_not_user')
        user = next((u for u in (getattr(resolved, 'users', None) or [])[:100]
                     if isinstance(u, types.User) and u.id == peer.user_id), None)
    if user is None or type(user.id) is not int or user.id <= 0:
        return {'outcome': 'unknown', 'error': 'provider_result_unverified'}
    if user.deleted:
        reject('username_not_found')
    if not allowed_provider_id(user.id):
        reject('chat_not_collected')
    name = safe_text(' '.join(n for n in (user.first_name, user.last_name) if isinstance(n, str) and n.strip()), 255)
    return {'outcome': 'confirmed', 'found': True, 'user_id': str(user.id), **({} if card else {'username': username}),
            'name': name if name and name.strip() else None, 'is_bot': bool(user.bot), 'provider_lookup': True}
