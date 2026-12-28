"""Admission before a new chat send, including startup and persisted account waits."""
import asyncio
from contextvars import ContextVar
from math import ceil
from time import monotonic


STARTUP_WAIT_S = 2.0
POLL_S = 0.25
WHATSAPP_SENDS_PER_MINUTE = 60
OUTBOX_TTL_S = 600  # outgoing_messages.expires_at in 022_outgoing.sql


class CollectorStarting(Exception):
    """Roll back a pre-insert check, releasing the principal lock before waiting."""


class StartupGrace:
    def __init__(self):
        self.deadline = monotonic() + STARTUP_WAIT_S
        self.deferred = False


# Private to the async chat_id call and its worker thread. Phone lookups,
# composite steps and direct Store calls keep immediate admission.
_grace = ContextVar('chat_startup_grace', default=None)


def connection(c, account):
    return c.execute('''SELECT l.expires_at>clock_timestamp() AS active,h.operations,a.platform,
        extract(epoch FROM h.cooldown_until-clock_timestamp()) AS cooldown_s
        FROM collector_leases l JOIN collector_health h USING(account) JOIN accounts a ON a.id=l.account WHERE l.account=%s''',
        (account,)).fetchone()


def starting(row):
    phase = row['operations'].get('connection', {}) if row and row['active'] else {}
    return phase.get('state') == 'connecting' and phase.get('reason_code') == 'collector_starting'


def require_ready(c, account):
    from .outgoing import connection_blocks
    from .store import APIError

    row = connection(c, account)
    grace = _grace.get()
    if not connection_blocks(row):
        if not grace or not grace.deferred or monotonic() < grace.deadline:
            # This is a new outbox row. Receipt lookups have already returned.
            wait = row['cooldown_s']
            if row['platform'] == 'telegram' and wait is not None and wait >= OUTBOX_TTL_S:
                error = APIError('rate_limited', 429)
                error.state = 'not_queued'
                error.reason = 'account_cooldown'
                error.retry_after_s = ceil(wait)
                error.next_action = 'check_sender_readiness'
                error.hint = ('The Telegram account pause outlasts the ten-minute send window. '
                              'No message was queued. Check sender readiness after the wait. Do not resend automatically.')
                raise error
            return
    elif grace and not grace.deferred and starting(row):
        grace.deferred = True
        raise CollectorStarting
    error = APIError('sender_not_ready', 409)
    if grace:
        error.state = 'not_queued'
        error.next_action = 'check_sender_readiness'
    raise error


def still_starting(store, token, arguments):
    from .outgoing import permitted
    from .store import APIError

    try:
        with store.authorized(token) as (c, p):
            account = arguments['account']
            return ('send' in p['permissions'] and permitted(p, account, arguments['chat_id'])
                    and starting(connection(c, account)))
    except APIError as error:
        if error.status != 401:
            raise
        return False  # The authoritative admission below records the denial.


async def enqueue_chat(store, token, arguments):
    from starlette.concurrency import run_in_threadpool

    grace = StartupGrace()
    mark = _grace.set(grace)
    try:
        try:
            return await run_in_threadpool(store.send_message, token, duplicate_guard=True, **arguments)
        except CollectorStarting:
            pass

        while (left := grace.deadline - monotonic()) > 0:
            await asyncio.sleep(min(POLL_S, left))
            if monotonic() >= grace.deadline or not await run_in_threadpool(still_starting, store, token, arguments):
                break

        # Only a rolled-back pre-insert check reaches here. Recheck authorization,
        # original request ID, guard and lease under the usual locks and audit once.
        return await run_in_threadpool(store.send_message, token, duplicate_guard=True, **arguments)
    finally:
        _grace.reset(mark)
