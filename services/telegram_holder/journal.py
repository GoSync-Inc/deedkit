"""Single-writer Telegram update journal. The session lock covers recovery, appends and contiguous trims."""
import asyncio
import hashlib
import json
import time
import shutil

from telethon import types, utils

from messaging_service.spool import DurableSpool
from messaging_service.telegram_differences import DifferenceObserver
from .storage import private_write
from .wire import MAX_BASE64_BYTES, RequestRefused, pack, unpack


CALLS = (types.UpdatePhoneCall, types.UpdatePhoneCallSignalingData)
CHATLESS = (*CALLS, types.UpdateDialogFilter, types.UpdateDialogFilters, types.UpdateDialogFilterOrder,
            types.UpdateReadMessagesContents, types.UpdateReadHistoryInbox, types.UpdateReadHistoryOutbox)


def chat_id(update):
    """Use the same marked IDs as Telegram's event.chat_id and the archive policies."""
    for item in (getattr(update, 'message', None), update):
        peer = getattr(item, 'peer_id', None) or getattr(item, 'peer', None)
        if isinstance(peer, (types.PeerUser, types.PeerChat, types.PeerChannel)):
            return str(utils.get_peer_id(peer))
    if isinstance(update, types.UpdateShortMessage):
        return str(update.user_id)
    for key, kind in [('channel_id', types.PeerChannel), ('chat_id', types.PeerChat)]:
        value = getattr(update, key, None)
        if type(value) is int and value > 0:
            return str(utils.get_peer_id(kind(value)))
    return None


def allowed(policy, chat):
    return chat not in policy['exclude'] and (policy['discover'] or chat in policy['include'])


class Journal:
    def __init__(self, directory, **limits):
        self.queue = DurableSpool(directory / 'updates', validator=lambda row: row, **limits)
        self.calls = DurableSpool(directory / 'signaling', validator=lambda row: row, max_entries=256,
                                  max_bytes=8*1024**2, reserve_bytes=self.queue.reserve_bytes)
        self.available = asyncio.Event()
        self.space = asyncio.Event()
        self.blocked = directory / '.updates-full'
        self.cursor = directory / '.updates-ack'
        self.unidentified = 0
        try:
            self.acked = int(self.cursor.read_text())
        except FileNotFoundError:
            self.acked = 0
        self.pending = {}
        for path in (*self.queue.path.glob('*.json'), *self.calls.path.glob('*.json')):
            seq = self._load(path)['seq']
            if seq <= self.acked:
                self._discard(path)
            elif seq in self.pending:
                raise RequestRefused('duplicate_journal_sequence')
            else:
                self.pending[seq] = path
        self.tail = self.acked + len(self.pending)
        if self.acked < 0 or any(seq > self.tail for seq in self.pending):
            raise RequestRefused('telegram_journal_gap')

    def _discard(self, path):
        (self.calls if path.parent == self.calls.path else self.queue).discard(path.name)

    @property
    def full(self):
        if not self.blocked.exists():
            return False
        items = [f for f in self.pending.values() if f.parent == self.queue.path]
        if (2*len(items) >= self.queue.max_entries or 2*sum(f.stat().st_size for f in items) >= self.queue.max_bytes
                or shutil.disk_usage(self.queue.path).free <= self.queue.reserve_bytes):
            return True
        self.blocked.unlink()
        return False

    @staticmethod
    def _load(path):
        if path.is_symlink() or path.stat().st_size > MAX_BASE64_BYTES:
            raise RequestRefused('telegram_journal_corrupt')
        raw = path.read_bytes()
        if not path.name.endswith('-' + hashlib.sha256(raw).hexdigest() + '.json'):
            raise RequestRefused('telegram_journal_corrupt')
        row = json.loads(raw)
        if type(row.get('seq')) is not int or row['seq'] < 1:
            raise RequestRefused('telegram_journal_corrupt')
        return row

    def append(self, update, users, chats, policy):
        now = time.time()
        if not policy['enabled'] or now >= policy['expires_at']:
            raise RequestRefused('policy_expired')
        chat = chat_id(update)
        if chat is None:
            if not isinstance(update, CHATLESS):
                self.unidentified += 1
                return
        elif not allowed(policy, chat):
            return

        def entities(items):
            return pack([item for item in items if allowed(policy, str(utils.get_peer_id(item)))])
        row = {'seq': self.tail+1, 'received_at': now, 'version': policy['version'], 'update': pack(update),
               'users': entities(users), 'chats': entities(chats)}
        if len(json.dumps(row)) > MAX_BASE64_BYTES:
            raise RequestRefused('telegram_journal_record_too_large')
        queue = self.calls if isinstance(update, CALLS) else self.queue
        self._store(queue, row)

    def _store(self, queue, row):
        name = queue.put(row)
        self.tail += 1
        self.pending[self.tail] = queue.path / name
        self.available.set()

    def _try_append(self, update, users, chats, policy):
        try:
            self.append(update, users, chats, policy())
            return True
        except RuntimeError as exc:
            if str(exc) not in ('spool_full', 'disk_reserve'):
                raise
            if isinstance(update, CALLS):
                raise RequestRefused('telegram_signaling_full') from None
            return False

    async def capture(self, update, users, chats, policy, *, timeout=45):
        await self.capture_batch([update], users, chats, policy, timeout=timeout)

    async def capture_batch(self, updates, users, chats, policy, *, timeout=45):
        # Telethon awaits a whole batch on one task. Use the signaling queue
        # ahead of blocked messages only when the ordinary queue actually fills.
        bypassed = False
        for index, update in enumerate(updates):
            if bypassed and isinstance(update, CALLS):
                continue
            deadline = time.monotonic() + timeout
            while not self._try_append(update, users, chats, policy):
                if not bypassed:
                    for later in updates[index + 1:]:
                        if isinstance(later, CALLS):
                            self._try_append(later, users, chats, policy)
                    bypassed = True
                left = deadline - time.monotonic()
                if left <= 0:
                    private_write(self.blocked, 'journal_full')
                    raise RequestRefused('journal_full')
                self.space.clear()
                try:
                    await asyncio.wait_for(self.space.wait(), min(left, 1))
                except TimeoutError:
                    pass

    def read(self):
        if self.acked < self.tail:
            return self._load(self.pending[self.acked+1])

    def ack(self, seq):
        if type(seq) is not int or seq > self.tail or seq not in (self.acked, self.acked+1):
            raise RequestRefused('telegram_journal_ack_out_of_order')
        if seq == self.acked:
            return
        private_write(self.cursor, str(seq))
        self.acked = seq
        self._discard(self.pending.pop(seq))
        self.space.set()

    @staticmethod
    def decode(row):
        update = unpack(row['update'])
        update._entities = {utils.get_peer_id(item): item for key in ('users', 'chats') for item in unpack(row[key])}
        return update


class Observations(DifferenceObserver):
    def __init__(self, client, account, journal, policy):
        self.client = client
        self.account = account
        self.read_gap_state = self
        self.journal = journal
        self.policy = policy

    def record(self, event):
        policy = self.policy()
        now = time.time()
        if not policy['enabled'] or now >= policy['expires_at']:
            raise RequestRefused('policy_expired')
        self.journal._store(self.journal.queue, {
            'seq': self.journal.tail+1, 'received_at': now, 'version': policy['version'], 'observation': event})

    def read_gap_soon(self):
        self.record({'event': 'read_gap'})

    def channel_event(self, event):
        self.record(event)


def install_capture(client, journal, policy, *, verified=None, account=None):
    """Hold the save watermark from MessageBox advancement through fsync, including disconnect saves."""
    if account is not None:
        Observations(client, account, journal, policy).watch_differences()
    box = client._message_box
    base = type(box)
    checkpoint = None
    preprocess = client._preprocess_updates

    def begin():
        nonlocal checkpoint
        if checkpoint is None:
            checkpoint = base.session_state(box)

    class JournalBox(base):
        __slots__ = ()

        def session_state(self):
            return checkpoint if checkpoint is not None else base.session_state(self)

        def process_updates(self, *args, **kwargs):
            begin()
            return base.process_updates(self, *args, **kwargs)

        def apply_difference(self, *args, **kwargs):
            begin()
            return base.apply_difference(self, *args, **kwargs)

        def apply_channel_difference(self, *args, **kwargs):
            begin()
            return base.apply_channel_difference(self, *args, **kwargs)

    async def capture(updates, users, chats):
        nonlocal checkpoint
        if verified is not None:
            await verified.wait()
        await journal.capture_batch(updates, users, chats, policy)
        checkpoint = None
        await preprocess(updates, users, chats)
        # Only the leased collector dispatches these updates.
        return []

    box.__class__ = JournalBox
    client._preprocess_updates = capture


class Delivery:
    """One leased attachment can acknowledge only its own outstanding record."""

    def __init__(self, journal):
        self.journal = journal
        self.delivered = None

    async def request(self, payload, authorize):
        if not isinstance(payload, dict):
            raise RequestRefused('telegram_holder_request_refused')
        if set(payload) == {'ack'}:
            seq = payload['ack']
            if type(seq) is not int or seq != self.delivered:
                raise RequestRefused('telegram_journal_ack_out_of_order')
            self.journal.ack(seq)
            return {'acked': seq}
        if set(payload) != {'after_seq'} or type(payload['after_seq']) is not int:
            raise RequestRefused('telegram_holder_request_refused')
        if payload['after_seq'] not in (0, self.journal.acked):
            raise RequestRefused('telegram_journal_gap')
        if self.journal.acked == self.journal.tail:
            self.journal.available.clear()
            try:
                await asyncio.wait_for(self.journal.available.wait(), 10)
            except TimeoutError:
                pass
        if await authorize() is not True:
            raise RequestRefused('telegram_holder_attach_refused')
        row = self.journal.read()
        self.delivered = row['seq'] if row else None
        return {'entry': row, 'full': self.journal.full}
