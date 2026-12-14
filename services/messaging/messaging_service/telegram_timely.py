"""ANYM-840: one low-priority history page for groups arriving via late channel differences."""
import asyncio
from datetime import datetime, timezone
import time

from .adapters import telegram_message
from .telegram_governor import ProviderRateLimited


POLL_SECONDS=45
LIVE_SECONDS=60
# Bridge short gaps in this reader only. Leave longer outages to normal reconciliation.
MAX_GAP_SECONDS=4*POLL_SECONDS


def delayed_groups(worker):
    # Use the creation receipt, not the latest revision. A late edit, reconcile or backfill
    # must not nominate a group. Do not hold the lease row while aggregating the day's events.
    with worker.archive.store.pool.connection() as c:
        c.execute("SET LOCAL statement_timeout='2s'")
        c.execute("SET LOCAL jit=off")
        rows=c.execute("""
            SELECT ch.provider_chat,extract(epoch FROM max(e.created_at)+interval '24h'-now()) AS remaining
            FROM events e JOIN messages m ON m.id=e.message AND m.account=e.account
            JOIN chats ch ON ch.id=m.chat AND ch.account=m.account
            JOIN collector_chats cc ON cc.account=m.account AND cc.provider_chat=ch.provider_chat
            JOIN account_policies p ON p.account=m.account AND p.enabled
              AND NOT (ch.provider_chat=ANY(p.exclude_chats))
              AND (p.discover_chats OR ch.provider_chat=ANY(p.include_chats))
            JOIN ingest_receipts r ON r.digest=e.event_key
            WHERE e.account=%s AND e.origin='live' AND e.kind='message.created'
              AND e.created_at>=now()-interval '24h' AND e.created_at>m.sent_at+interval '60s'
              AND NOT m.purged AND NOT m.deleted AND ch.chat_type='group' AND cc.peer_kind='channel'
              AND (r.envelope->>'updated_at')::timestamptz<=m.sent_at
            GROUP BY ch.provider_chat ORDER BY count(*) DESC,ch.provider_chat LIMIT 5
        """,(worker.account,)).fetchall()
    return {r['provider_chat']:float(r['remaining']) for r in rows}


class GroupPoll:
    def __init__(self,worker,clock=time.monotonic):
        self.worker,self.clock=worker,clock
        self.groups={};self.due={};self.latest={};self.covered={}
        self.refresh=self.pause=self.errors=0

    async def run(self):
        # Even a fast reader restart must leave a full interval since the previous request.
        await asyncio.sleep(POLL_SECONDS)
        while True:
            await asyncio.sleep(1)
            await self.step()

    async def step(self):
        self.slot=None
        try:
            await self.poll()
        except ProviderRateLimited as exc:
            # The governor already persisted the account pause. Let normal work resume first.
            self.pause=self.clock()+exc.seconds+POLL_SECONDS
            self.covered.clear()
            self.report('flood')
        except Exception as exc:
            self.errors+=1
            self.report(type(exc).__name__)

    def report(self,result,count=0):
        self.worker.provider.channel_event({'event':'telegram_group_poll','result':result,'slot':self.slot,
                                            'captured':count,'errors':self.errors})

    def busy(self):
        w=self.worker
        return w.capture_count or w.capture_waiters or w.stopping.is_set() or w.failed.is_set()

    async def ready(self,chat):
        w=self.worker
        backlog=await asyncio.to_thread(w.spool.backlog)
        if not backlog or backlog['pending']:return False
        policy=await asyncio.to_thread(w.state.policy)
        if not w.state.allows(policy,chat):
            self.covered.pop(chat,None)
            return False
        return not self.busy() and self.clock()<self.groups[chat]

    async def poll(self):
        now=self.clock()
        if self.busy() or now<self.pause:return
        w=self.worker
        if now>=self.refresh:
            self.refresh=now+300
            groups=await asyncio.to_thread(delayed_groups,w)
            self.groups={chat:now+ttl for chat,ttl in groups.items()}
            self.due={chat:self.due.get(chat,0) for chat in groups}
            self.latest={chat:self.latest.get(chat,0) for chat in groups}
            self.covered={c:t for c,t in self.covered.items() if c in groups}
        chat=min((c for c in self.groups if self.due[c]<=now<self.groups[c]),key=self.due.get,default=None)
        if chat is None:return
        if await w.provider.governor.account_remaining()>0:
            self.covered.clear()
            return
        self.due[chat]=self.clock()+1
        self.slot=list(self.groups).index(chat)+1
        if not await self.ready(chat):return
        self.due[chat]=self.clock()+POLL_SECONDS
        await self.page(chat)

    async def page(self,chat):
        from telethon import functions,types,utils
        w=self.worker
        client=w.provider.client
        # Resolve locally only. A cold holder cache must not cause another network request.
        lookup=getattr(client,'cached_input_peer',None)
        if lookup:
            peer=await lookup(int(chat))
        else:
            try:peer=client.session.get_input_entity(int(chat))
            except ValueError:peer=None
        if not isinstance(peer,types.InputPeerChannel) or str(utils.get_peer_id(peer))!=chat:
            self.report('uncached')
            return

        async def read():
            # Pacing can yield to push capture. Charge the interval only at dispatch.
            if not await self.ready(chat):
                self.due[chat]=self.clock()+1
                return None
            started=self.clock()
            self.due[chat]=started+POLL_SECONDS
            return started,await client(functions.messages.GetHistoryRequest(peer=peer,offset_id=0,offset_date=None,
                add_offset=0,limit=100,max_id=0,min_id=self.latest[chat],hash=0))

        result=await w.provider.rpc(read,'telegram_history')
        if result is None or not await self.ready(chat):return
        started,page=result
        entities={utils.get_peer_id(e):e for e in [*page.users,*page.chats]}
        count=0
        now=datetime.now(timezone.utc)
        # A successful empty page also covers the interval up to its request start.
        # A failed or interrupted page cannot move that boundary.
        received=self.clock()
        elapsed=received-self.covered.get(chat,received)
        window=max(LIVE_SECONDS,elapsed+1) if elapsed<=MAX_GAP_SECONDS else LIVE_SECONDS
        for m in reversed(page.messages):
            if self.busy():break
            if isinstance(m,types.MessageEmpty) or m.id<=self.latest[chat] or str(m.chat_id)!=chat:continue
            # Never turn old history into live notifications on first poll or after a pause.
            if (now-m.date).total_seconds()>window:continue
            m._finish_init(client,entities,peer)
            envelope=telegram_message(w.account,m,verified_self=getattr(w.provider,'verified_self',None))
            await asyncio.to_thread(w.spool.put,{'kind':'message','peer_kind':'channel','envelope':envelope,
                'captured_at':datetime.now(timezone.utc).isoformat()})
            self.latest[chat]=m.id
            count+=1
        else:
            self.covered[chat]=started
        self.report('ok',count)
