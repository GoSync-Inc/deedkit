"""History reconcile of WhatsApp chats whose newest page did not change since it was last committed.

Re-applying a known page is harmless and costly: every message is a spool file and several transactions, and a
pass visits every chat. A chat at rest is therefore only read and compared; its proof of reading is written in
batches. The memory is this process's own, so the first pass after a start applies everything once."""
import asyncio
import hashlib
import time

from .envelope import canonical

UNCHANGED_BATCH=100


def page_digest(page,title):return hashlib.sha256(canonical({'page':page,'title':title})).digest()


class UnchangedState:
    def confirm_unchanged(self,chats,age):
        """The scan evidence of chats read unchanged up to `age` seconds ago: never later than the read itself."""
        with self.archive.store.pool.connection() as c:
            self.archive.fence(c,self.account,self.lease)
            c.execute("""UPDATE whatsapp_checkpoints SET last_scan_at=greatest(last_scan_at,s.at),
                progress=jsonb_set(progress,'{last_attempt_at}',to_jsonb(extract(epoch FROM s.at)))
                FROM (SELECT clock_timestamp()-make_interval(secs=>%s) AS at) s
                WHERE account=%s AND provider_chat=ANY(%s)""",(age,self.account,chats))
            c.execute("""UPDATE collector_chats SET last_error_code=NULL,last_head_scan_at=greatest(last_head_scan_at,s.at)
                FROM (SELECT clock_timestamp()-make_interval(secs=>%s) AS at) s
                WHERE account=%s AND provider_chat=ANY(%s)""",(age,self.account,chats))


class UnchangedChats:
    _rest_policy=None

    def rest_under(self,policy):
        """Forget every chat when the collection policy changed: a message may have been refused under the old one."""
        policy={k:policy[k] for k in ('discover_chats','include_chats','exclude_chats')}
        if policy!=self._rest_policy:self._rest={};self._rest_policy=policy
        self._unchanged=[];self._unchanged_since=None

    async def read_unchanged(self,chat,title):
        """(True, page) for a chat at rest whose pages are as last committed; the page read, if any, is reused."""
        known=getattr(self,'_rest',{}).pop(chat,None)  # a failed read leaves the chat to the full path
        if known is None:return False,None
        digest,before=known;since=time.monotonic()
        page=await self.provider.page(chat,limit=self.batch_size)
        if page_digest(page,title)!=digest:return False,page
        # Older history can still arrive (a phone answer) below the oldest stored message.
        if before is not None and (await self.provider.page(chat,limit=self.batch_size,before=before))['messages']:return False,page
        self._rest[chat]=known
        if self._unchanged_since is None:self._unchanged_since=since
        self._unchanged.append(chat)
        if len(self._unchanged)>=UNCHANGED_BATCH:await self.flush_unchanged()
        return True,page

    def remember(self,chat,title,page,progress):
        """Called after the checkpoint: only a chat with nothing left to catch up, traverse or repair is at rest."""
        if progress.get('gap') or progress.get('catchup_before'):return
        before=None if progress.get('history_exhausted') else progress.get('history_before')
        if hasattr(self,'_rest'):self._rest[chat]=(page_digest(page,title),before)

    async def flush_unchanged(self):
        chats,since=self._unchanged,self._unchanged_since
        self._unchanged=[];self._unchanged_since=None
        if chats:await asyncio.to_thread(self.state.confirm_unchanged,chats,time.monotonic()-since)
