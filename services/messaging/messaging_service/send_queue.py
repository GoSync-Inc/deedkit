"""How long a send waits in the queue, how fast the queue leaves, and when an attempt goes back to it (ANYM-159).

A send that certainly never left goes out later by itself, under its own ID: the agent never sends it again.
An attempt the provider may have received is never repeated (it ends unknown, as before)."""
import asyncio

HOLD_S = 24*3600
# A send tied to the chat's state at that moment (a last-message guard, a bot menu) is stale after this.
GUARDED_HOLD_S = 600
HELD_OPERATIONS = ('send_file', 'forward_message', 'send_poll', 'send_contact', 'send_location')
# One attempt waits this long for the shared rate gate, then its row goes back to the queue.
GATE_WAIT_S = 60
# Local failures before the request left, with no account pause to explain them, before the send is failed.
LOCAL_ATTEMPTS = 5
# WhatsApp publishes no numbers; it restricts accounts for many messages to people who never answered.
WHATSAPP_INTERVAL_S = 1
FIRST_CONTACT_INTERVAL_S = 30
# A WhatsApp private chat where the other person has never written.
FIRST_CONTACT = """(EXISTS(SELECT 1 FROM accounts a JOIN chats h ON h.account=a.id
    WHERE a.id=o.account AND a.platform='whatsapp' AND h.id=o.chat AND h.chat_type='private')
    AND NOT EXISTS(SELECT 1 FROM messages m WHERE m.account=o.account AND m.chat=o.chat AND m.direction='incoming'))"""


def next_send(c, account, first_contact_allowed):
    """The oldest queued send that may leave now; replies in open conversations pass a paced first message."""
    return c.execute(f"""SELECT o.*,{FIRST_CONTACT} AS first_contact FROM outgoing_messages o
        WHERE o.account=%s AND o.status='queued' AND (%s OR o.expires_at<=clock_timestamp() OR NOT {FIRST_CONTACT})
        ORDER BY o.created_at,o.id LIMIT 1 FOR UPDATE OF o SKIP LOCKED""", (account, first_contact_allowed)).fetchone()


def attempt_id(row_id, started_at):
    """The session holder's journal name of a repeated attempt; the first one uses the row ID itself."""
    return f'{row_id}:{round(started_at.timestamp()*1e6)}'


def requeue(state, table, job):
    """Put a claimed row whose request certainly never took effect back; started_at stays and marks the next attempt."""
    with state.archive.store.pool.connection() as c:
        state.archive.fence(c, state.account, state.lease)
        c.execute(f"UPDATE {table} SET status='queued',lease_epoch=NULL WHERE id=%s AND status='dispatching' "
                  'AND lease_epoch=%s', (job['id'], state.lease[1]))


async def may_wait(worker, job, phase):
    """Whether an unsent text returns to the queue: during an account pause always, else after a few local failures."""
    if phase == 'waiting':
        worker.local_failures[job['id']] = failures = worker.local_failures.get(job['id'], 0)+1
        if failures <= LOCAL_ATTEMPTS: return True
    return await asyncio.to_thread(worker.state.cooldown_remaining) > 0
