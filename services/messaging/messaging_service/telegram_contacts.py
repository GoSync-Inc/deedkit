"""The account's contact list: one Telegram answer serves a burst of agent reads.

Telegram limits the whole-list request hard: 13 reads within 75 seconds earned a wait of 2 h 45 min."""
from telethon import functions

KEEP_SECONDS = 600


async def contact_list(op):
    from .commands import CommandRejected
    from .telegram_governor import ProviderRateLimited

    async def read():
        until, kept = getattr(op.client, '_contact_list', (0, None))
        if kept is not None and op.clock() < until:
            return kept
        found = await op.client(functions.contacts.GetContactsRequest(0))
        op.client._contact_list = (op.clock() + KEEP_SECONDS, found)
        return found
    try:
        # Access, expiry and pacing are checked for a kept answer too.
        return await op.rpc(read, scope='contacts')
    except ProviderRateLimited as exc:
        raise CommandRejected('rate_limited', retry_after=exc.seconds) from None


def forget_contacts(client):
    client._contact_list = (0, None)
