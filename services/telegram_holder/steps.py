"""One durable reservation per job step under the holder's exclusive session lock."""
import asyncio
from hashlib import sha256
import json

from telethon import errors, functions, types, utils

from messaging_service.telegram_replay import without_transport_replay
from .requests import CALLBACK_ERRORS, JOIN_ERRORS, MUTATIONS
from .storage import private_write
from .wire import RequestRefused, pack, unpack


def envelope(account, kind, row_id, step, request):
    payload = pack(request)
    return dict(account=account, kind=kind, row_id=row_id, step=step,
                payload_digest=sha256(payload['tl'].encode('ascii')).hexdigest(), payload=payload)


def send_proof(frame, request, outcome):
    if (frame['kind'] != 'outgoing' or frame['step'] != 1 or 'tl' not in outcome
            or type(request) is not functions.messages.SendMessageRequest or request.schedule_date):
        return None
    result = unpack(outcome)
    if isinstance(result, types.UpdateShortSentMessage) and result.out:
        message_id = result.id
    else:
        matches = [u.id for u in getattr(result, 'updates', ())
                   if isinstance(u, types.UpdateMessageID) and u.random_id == request.random_id]
        if len(matches) != 1:
            return None
        message_id, = matches
    if isinstance(request.peer, types.InputPeerSelf):
        return None
    return {'account': frame['account'], 'row_id': frame['row_id'],
            'provider_chat': str(utils.get_peer_id(request.peer)), 'provider_message_id': message_id}


class Steps:
    def __init__(self, directory, account):
        self.directory = directory
        self.account = account
        self.active = set()

    def identify(self, frame):
        if not isinstance(frame, dict) or set(frame) != {
                'account', 'kind', 'row_id', 'step', 'payload_digest', 'payload'}:
            raise RequestRefused('step_invalid')
        account, kind, row, step = (frame[k] for k in ('account', 'kind', 'row_id', 'step'))
        if (account != self.account or kind not in ('outgoing', 'operation', 'press', 'call')
                or not isinstance(row, str) or not 1 <= len(row) <= 128
                or type(step) is not int or not 1 <= step < 2**63):
            raise RequestRefused('step_invalid')
        request = unpack(frame['payload'])
        if type(request) not in MUTATIONS:
            raise RequestRefused('step_invalid')
        digest = sha256(frame['payload']['tl'].encode('ascii')).hexdigest()
        if digest != frame['payload_digest']:
            raise RequestRefused('step_payload_mismatch')
        return self._path(kind, row, step), digest, request

    def _path(self, kind, row, step):
        name = sha256(json.dumps([self.account, kind, row, step]).encode()).hexdigest()
        return self.directory / ('.holder-step-' + name)

    def send_receipt(self, row):
        if not isinstance(row, str) or not 1 <= len(row) <= 128:
            raise RequestRefused('step_invalid')
        try:
            data = json.loads(self._path('outgoing', row, 1).read_text())
        except FileNotFoundError:
            return {}
        return (data.get('sent') or {}) if data.get('state') == 'answered' else {}

    def receipt(self, frame):
        path, digest, _ = self.identify(frame)
        return self._lookup(path, digest)

    def _lookup(self, path, digest):
        try:
            stored = json.loads(path.read_text())
        except FileNotFoundError:
            return {'state': 'not_attempted'}
        if not isinstance(stored, dict) or stored.get('digest') != digest:
            raise RequestRefused('step_payload_mismatch')
        # Only this process can hold the session lock. An orphaned reservation
        # (crash, cancelled task, failed outcome write) stays unknown forever.
        if stored.get('state') == 'pending':
            return {'state': 'pending' if path in self.active else 'unknown'}
        if stored.get('state') != 'answered' or not isinstance(stored.get('outcome'), dict):
            raise RequestRefused('step_invalid')
        return {'state': 'answered', 'outcome': stored['outcome']}

    async def run(self, client, frame, *, timeout=20, waits=None):
        path, digest, request = self.identify(frame)
        receipt = self._lookup(path, digest)
        if receipt['state'] != 'not_attempted':
            return receipt
        # No await between lookup and reservation on the holder's sole event loop.
        private_write(path, json.dumps({'digest': digest, 'state': 'pending'}))
        self.active.add(path)
        try:
            outcome = await dispatch(client, request, timeout, waits)
            answered = {'state': 'answered', 'outcome': outcome}
            proof = send_proof(frame, request, outcome)
            private_write(path, json.dumps({'digest': digest, 'sent': proof, **answered}))
            return answered
        except Exception:
            return {'state': 'unknown'}
        finally:
            self.active.remove(path)


async def dispatch(client, request, timeout, waits):
    if waits is not None:
        key = waits.key(client, request)
        if seconds := waits.remaining(key):
            return {'rpc_error': 'flood_wait', 'seconds': seconds}
    try:
        async with asyncio.timeout(timeout):
            with without_transport_replay(client, request):
                result = await client(request)
        return pack(result)
    except errors.FloodWaitError as error:
        if waits is not None and error.seconds > 0:
            waits.record(key, error.seconds)
        return {'rpc_error': 'flood_wait', 'seconds': error.seconds}
    except errors.RPCError as error:
        if type(request) is functions.messages.HideChatJoinRequestRequest:
            for code, refusal in JOIN_ERRORS.items():
                if type(error) is refusal:
                    return {'rpc_error': 'join_refused', 'code': code}
        name = type(error).__name__
        if type(request) is functions.messages.GetBotCallbackAnswerRequest and name in CALLBACK_ERRORS:
            return {'rpc_error': 'callback', 'code': name}
        if isinstance(error, (errors.ServerError, errors.TimedOutError)):
            raise
        return {'rpc_error': 'provider_refused'}
