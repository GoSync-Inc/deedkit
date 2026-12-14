"""Telethon read methods backed by a holder request transport, with an in-memory cache."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import inspect

from .requests import CALLBACK_ERRORS, JOIN_ERRORS, MUTATIONS, request_lane
from .wire import RequestRefused, pack, unpack
from telethon import TelegramClient, errors, events, functions, types, utils
from telethon.client.updates import EventBuilderDict
from telethon.sessions import MemorySession


@dataclass(frozen=True)
class RemoteSender:
    dc_id: int


@dataclass
class Job:
    kind: str
    row_id: str
    step: int = 0
    closed: bool = False


class RemoteTelegramClient(TelegramClient):
    def __init__(self, invoke, *, entities=True, me=None, mutation_account=None):
        self.mutation_account = mutation_account
        self.current_job = ContextVar("telegram_job", default=None)
        self.remote_entities = entities
        super().__init__(MemorySession(), 1, 'holder-transport', receive_updates=False,
                         request_retries=0, auto_reconnect=False, flood_sleep_threshold=0)
        self.invoke = invoke
        self.acked = 0
        self.attached_self = me
        if me is not None:
            self.session.process_entities([me])
            self._mb_entity_cache.set_self_user(me.id, me.bot, me.access_hash)

    async def get_input_entity(self, key):
        if not self.remote_entities or not (
                type(key) is int or isinstance(key, (types.PeerUser, types.PeerChannel, types.PeerChat))):
            return await super().get_input_entity(key)
        # MemorySession guesses the peer type for a positive integer. Our IDs are marked:
        # a cached group with the same number must never stand in for a user.
        marked = utils.get_peer_id(key)
        peer = await self.cached_input_peer(marked)
        if peer is not None:
            return peer
        raw, kind = utils.resolve_id(marked)
        peer = await super().get_input_entity(kind(raw))
        if utils.get_peer_id(peer) != marked:
            raise RequestRefused('telegram_holder_wrong_peer')
        return peer

    async def cached_input_peer(self, marked):
        """Read the reader and holder caches without falling back to a Telegram request."""
        raw, kind = utils.resolve_id(marked)
        try:
            return self.session.get_input_entity(kind(raw))
        except ValueError:
            pass
        if not self.remote_entities:
            return None
        result = unpack(await self.invoke('entities', {'ids': [marked]}, None))
        if not result:
            return None
        peer = utils.get_input_peer(result[0], allow_self=False)
        if utils.get_peer_id(peer) != marked:
            raise RequestRefused('telegram_holder_wrong_peer')
        self.session.process_entities(result)
        return peer

    async def dispatch_next(self, captured, *, observer=None):
        """Use Telethon builders and filters but propagate callback failures to prevent premature ACK."""
        async def dispatch(update):
            self.session.process_entities(list(update._entities.values()))
            built = EventBuilderDict(self, update, None)
            for builder, callback in self._event_builders:
                event = built[type(builder)]
                if event is None:
                    continue
                if not builder.resolved:
                    await builder.resolve(self)
                accepted = builder.filter(event)
                if inspect.isawaitable(accepted):
                    accepted = await accepted
                if accepted:
                    try:
                        await callback(event)
                    except events.StopPropagation:
                        break
            return captured()
        return await self.consume_update(dispatch, observer=observer)

    async def consume_update(self, capture, *, observer=None):
        """The caller returns True only after the collector has durably accepted this update."""
        from .journal import Journal
        frame = await self.invoke('updates', {'after_seq': self.acked}, None)
        row = frame['entry']
        if row is None:
            return False
        if self.acked and row['seq'] != self.acked+1:
            raise RequestRefused('telegram_journal_gap')
        if 'observation' in row:
            notice = row['observation']
            if observer is None:
                raise RequestRefused('telegram_observer_required')
            if notice['event'] == 'read_gap':
                await observer.record_read_gap()
                if getattr(observer, 'read_gap_pending', False):
                    raise RequestRefused('telegram_gap_pending')
            elif notice['event'] == 'telegram_channel_difference':
                observer.channel_event(notice)
            else:
                raise RequestRefused('telegram_observation_invalid')
        elif await capture(Journal.decode(row)) is not True:
            raise RequestRefused('telegram_capture_incomplete')
        result = await self.invoke('updates', {'ack': row['seq']}, None)
        if result.get('acked') != row['seq']:
            raise RequestRefused('telegram_journal_ack_out_of_order')
        self.acked = row['seq']
        return True

    async def connect(self):
        raise RequestRefused('telegram_holder_provider_connection_refused')

    async def _get_cdn_client(self, cdn_redirect):
        raise RequestRefused('telegram_holder_cdn_unsupported')

    async def _borrow_exported_sender(self, dc_id):
        return RemoteSender(dc_id)

    async def _return_exported_sender(self, sender):
        # No local pool or connection is retained for a remote DC reference.
        return None

    async def send_receipt(self, row):
        return await self.invoke('receipt', {'send_id': row}, None)

    @contextmanager
    def job(self, kind, row_id):
        if self.current_job.get() is not None or row_id is None:
            raise RequestRefused('step_invalid')
        job = Job(kind, str(row_id))
        token = self.current_job.set(job)
        try:
            yield job
        finally:
            job.closed = True
            self.current_job.reset(token)

    async def _call(self, sender, request, ordered=False, flood_sleep_threshold=None):
        lane = request_lane(request)
        dc_id = sender.dc_id if isinstance(sender, RemoteSender) else None
        if lane is None:
            job = self.current_job.get()
            if (type(request) not in MUTATIONS or dc_id is not None or self.mutation_account is None
                    or job is None or job.closed):
                raise RequestRefused('telegram_holder_request_refused')
            from .steps import envelope
            await request.resolve(self, utils)
            if job.closed:
                raise RequestRefused('step_invalid')
            job.step += 1
            frame = envelope(self.mutation_account, job.kind, job.row_id, job.step, request)
            try:
                receipt = await self.invoke('mutation', frame, None)
            except (OSError, RequestRefused) as error:
                if isinstance(error, RequestRefused) and str(error) != 'telegram_holder_unavailable':
                    raise
                # Lost response. Only an exact journal lookup can finish this RPC.
                receipt = await self.invoke('receipt', frame, None)
            if receipt.get('state') != 'answered':
                raise RequestRefused('telegram_step_unknown')
            reply = receipt['outcome']
        else:
            await request.resolve(self, utils)
            reply = await self.invoke(lane, pack(request), dc_id)
        error = reply.get('rpc_error') if isinstance(reply, dict) else None
        if error == 'flood_wait' and type(reply.get('seconds')) is int and reply['seconds'] >= 0:
            raise errors.FloodWaitError(request, capture=reply['seconds'])
        if error == 'file_migrate' and lane == 'media' and type(reply.get('dc_id')) is int:
            raise errors.FileMigrateError(request, capture=reply['dc_id'])
        if (error == 'join_refused' and type(request) is functions.messages.HideChatJoinRequestRequest
                and reply.get('code') in JOIN_ERRORS):
            raise JOIN_ERRORS[reply['code']](request)
        if error == 'callback' and reply.get('code') in CALLBACK_ERRORS:
            raise CALLBACK_ERRORS[reply['code']](request)
        if error is not None:
            raise RequestRefused('telegram_holder_provider_refused')
        result = unpack(reply)
        self.session.process_entities(result)
        return result
