"""Read confirmed sends from the session holder once on attachment, never dispatch from here."""
import asyncio

from .send_queue import attempt_id


def interrupted(state, after):
    with state.archive.store.pool.connection() as c:
        return c.execute("""SELECT id,provider_chat,started_at FROM outgoing_messages
            WHERE account=%s AND id>%s AND ((status='dispatching' AND lease_epoch IS DISTINCT FROM %s)
            OR (status='unknown' AND error_code IN ('sender_interrupted','send_result_unknown')))
            AND render_policy->>'schedule_at' IS NULL ORDER BY id LIMIT 32""",
            (state.account, after, state.lease[1])).fetchall()


def settle(state, row, provider_id):
    with state.archive.store.pool.connection() as c:
        state.archive.fence(c, state.account, state.lease)
        return c.execute("""UPDATE outgoing_messages o SET status='sent',provider_message_id=%s,
            error_code=NULL,finished_at=clock_timestamp() FROM accounts a
            WHERE o.account=a.id AND a.platform='telegram' AND o.account=%s AND o.id=%s
            AND o.provider_chat=%s AND o.render_policy->>'schedule_at' IS NULL
            AND ((o.status='dispatching' AND o.lease_epoch IS DISTINCT FROM %s)
            OR (o.status='unknown' AND o.error_code IN ('sender_interrupted','send_result_unknown')))""",
            (provider_id, state.account, row['id'], row['provider_chat'], state.lease[1])).rowcount


async def reconcile(state, lookup):
    count, after = 0, ''
    while rows := await asyncio.to_thread(interrupted, state, after):
        for row in rows:
            after = row['id']
            # A send that went back to the queue (ANYM-159) was journaled again under its last attempt.
            for key in (after, *([attempt_id(after, row['started_at'])] if row['started_at'] else [])):
                proof = await lookup(key)
                if proof: break
            provider_id = proof.get('provider_message_id')
            if (proof.get('account') == state.account and proof.get('row_id') == key
                    and proof.get('provider_chat') == row['provider_chat']
                    and type(provider_id) is int and 0 < provider_id < 2**31):
                count += await asyncio.to_thread(settle, state, row, str(provider_id))
        if len(rows) < 32:
            break
    return count
