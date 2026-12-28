"""A short grace period for a chat send arriving while its collector connects."""
import asyncio
from contextvars import ContextVar
from time import monotonic


STARTUP_WAIT_S = 2.0
POLL_S = 0.25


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
    return c.execute('''SELECT l.expires_at>clock_timestamp() AS active,h.operations
        FROM collector_leases l JOIN collector_health h USING(account) WHERE l.account=%s''',
        (account,)).fetchone()


def starting(row):
    phase = row['operations'].get('connection', {}) if row and row['active'] else {}
    return phase.get('state') == 'connecting' and phase.get('reason_code') == 'collector_starting'


def comes_back(c, account):
    """Whether a disconnected account reconnects by itself, so a new send can wait for it in the queue (ANYM-159).

    Not one that never ran, nor one blocked until the owner acts (a lost login, another account's identity)."""
    row = c.execute('SELECT operations FROM collector_health WHERE account=%s', (account,)).fetchone()
    state = row['operations'].get('connection', {}).get('state') if row else None
    return state not in (None, 'blocked')


def require_ready(c, account):
    from .outgoing import connection_blocks
    from .store import APIError

    row = connection(c, account)
    grace = _grace.get()
    if not connection_blocks(row):
        if not grace or not grace.deferred or monotonic() < grace.deadline:
            return
    elif grace and not grace.deferred and starting(row):
        grace.deferred = True
        raise CollectorStarting
    if comes_back(c, account): return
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
