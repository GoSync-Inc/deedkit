"""Collector-side adapter. Only the current collector lease can open the owner's socket."""
import asyncio
from contextlib import suppress
import time

from services.telegram_holder.attachment import attach
from services.telegram_holder.remote import RemoteTelegramClient
from services.telegram_holder.wire import RequestRefused

from .holder_status import planned_stop


def socket_lost(error):
    # An attachment's TaskGroup can report both the read and the keepalive.
    # A capture failure must not become a planned stop just because a marker exists.
    if isinstance(error, ExceptionGroup):
        return all(socket_lost(item) for item in error.exceptions)
    return (
        isinstance(error, RequestRefused) and error.args in (
            ('telegram_holder_unavailable',), ('telegram_holder_frame_invalid',)))


class Reader:
    def __init__(self, directory):
        self.directory = directory
        self.task = None
        self.captured = lambda: False
        # Event builders are registered before the collector acquires its attachment.
        self.client = RemoteTelegramClient(self.offline)

    async def offline(self, *args):
        raise RequestRefused('telegram_holder_unavailable')

    async def connect(self, provider):
        ready = asyncio.get_running_loop().create_future()
        self.task = asyncio.create_task(self.receive(provider, ready))
        try:
            done, _ = await asyncio.wait((ready, self.task), return_when=asyncio.FIRST_COMPLETED)
            if self.task in done:
                await self.task
                raise RuntimeError('provider_disconnected')
        except BaseException:
            await self.disconnect()
            raise

    async def receive(self, provider, ready):
        state = provider.read_gap_state
        state.telegram_holder = None
        attached_at = None
        try:
            async with attach(self.directory, state.account, *state.lease, read_policy=state.policy) as link:
                if not link.updates:
                    raise RequestRefused('holder_updates_required')
                client = link.client
                client._event_builders = self.client._event_builders
                provider.client = client
                if not link.draining:
                    if client.mutation_account != state.account:
                        raise RequestRefused('holder_mutations_required')
                    me = client.attached_self
                    if me is None or me.id != provider.expected_user_id:
                        raise RequestRefused('telegram_identity_mismatch')
                    if type(link.generation) is not int or link.generation < 1:
                        raise RequestRefused('telegram_holder_frame_invalid')
                    attached_at = time.time()
                    state.telegram_holder = {'state': 'attached', 'generation': link.generation}
                    provider.verified_self = me
                    self.link = link
                    ready.set_result(None)
                while True:
                    await client.dispatch_next(self.captured, observer=provider)
        except Exception as error:
            stop = RuntimeError('provider_disconnected')
            if attached_at is not None:
                status = {'state': 'disconnected', 'generation': link.generation, 'code': 'provider_disconnected'}
                if socket_lost(error):
                    reason, end = planned_stop(self.directory, attached_at)
                    status['reason'] = stop.detail = reason
                    if end is not None:
                        status['planned_end'] = end
                state.telegram_holder = status
            raise stop from error
        finally:
            provider.client = self.client
            provider.verified_self = None

    async def confirm(self):
        link = self.link
        result = await link.client.invoke('ready', link.generation, None)
        if result.get('generation') != link.generation:
            raise RuntimeError('provider_disconnected')

    async def wait_disconnected(self):
        await asyncio.shield(self.task)

    async def disconnect(self):
        if self.task:
            self.task.cancel()
            with suppress(asyncio.CancelledError, RuntimeError):
                await self.task
            self.task = None
