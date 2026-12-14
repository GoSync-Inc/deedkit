"""Observe differences at Telethon's message box, wherever the session runs."""
import asyncio
from datetime import datetime, timezone
from functools import cached_property

from .envelope import stable_id


class DifferenceObserver:
    def watch_differences(self):
        box=self.client._message_box;base=type(box);provider=self
        class WatchedBox(base):
            # MessageBox has __slots__: an empty-slot subclass keeps its layout.
            __slots__=()
            def get_difference(self):
                request=base.get_difference(self)
                if request is not None:provider.read_gap_soon()
                return request
            def get_channel_difference(self,*args):
                # Also covers the early end when the channel's access hash is missing.
                if any(isinstance(entry,int) for entry in self.getting_diff_for):provider.read_gap_soon()
                entry=next((entry for entry in self.getting_diff_for if isinstance(entry,int)),None)
                request=base.get_channel_difference(self,*args)
                provider.channel_fetch_request(self,entry,request)
                return request
            def check_deadlines(self):
                # Entries whose no-updates deadline expired (Telethon NO_UPDATES_TIMEOUT, 15 min) or whose
                # possible gap expired start a difference fetch here.
                before=set(self.getting_diff_for);gaps={entry:gap.deadline for entry,gap in self.possible_gaps.items()}
                deadline=base.check_deadlines(self)
                provider.channel_fetch_begun(self,before,gaps)
                return deadline
            def try_begin_get_diff(self,entry,reason):
                before=entry in self.getting_diff_for
                result=base.try_begin_get_diff(self,entry,reason)
                if not before:provider.channel_fetch_begun(self,{*self.getting_diff_for}-{entry},{},'channel_too_long')
                return result
            def apply_channel_difference(self,request,diff,*args):
                result=base.apply_channel_difference(self,request,diff,*args)
                provider.channel_fetch_page(self,request.channel.channel_id,diff)
                return result
            def end_channel_difference(self,request,*args):
                result=base.end_channel_difference(self,request,*args)
                provider.channel_fetch_page(self,request.channel.channel_id,None,'ended_early')
                return result
        box.__class__=WatchedBox

    # ANYM-840 gate: one log line per channel difference request Telethon makes, with the stored chat id, why the
    # fetch began (timeout: the channel's no-updates deadline expired; gap: a pts gap expired; channel_too_long:
    # Telegram said so; unknown: begun before the hooks), the page, the message count and timings only: never a
    # title, text or provider id. Every hook runs inside Telethon's update loop and never raises.
    CHANNEL_FETCHES_MAX=1000

    @cached_property
    def channel_fetches(self):
        # channel id -> [trigger, began, page, page started or None]; an entry leaves when its fetch ends.
        return {}

    def channel_fetch_begun(self,box,before,gaps,trigger=None):
        try:
            now=asyncio.get_running_loop().time();fetches=self.channel_fetches
            for entry in box.getting_diff_for:
                if not isinstance(entry,int) or entry in before or entry in fetches:continue
                if len(fetches)>=self.CHANNEL_FETCHES_MAX:fetches.clear()
                fetches[entry]=[trigger or ('gap' if entry in gaps and gaps[entry]<=now else 'timeout'),now,0,None]
        except Exception:return

    def channel_fetch_request(self,box,entry,request):
        try:
            now=asyncio.get_running_loop().time();fetches=self.channel_fetches
            if request is None:
                # Telethon dropped the channel (no access hash) without a request.
                if entry is not None and entry not in box.getting_diff_for and entry in fetches:
                    self.channel_fetch_log(entry,fetches.pop(entry),'no_access_hash',None,now)
                return
            entry=request.channel.channel_id
            if entry not in fetches:
                if len(fetches)>=self.CHANNEL_FETCHES_MAX:fetches.clear()
                fetches[entry]=['unknown',now,0,None]
            fetch=fetches[entry]
            # A request that never got a response (Telethon sleeps on OSError and asks again).
            if fetch[3] is not None:self.channel_fetch_log(entry,fetch,'no_response',None,now)
            fetch[2]+=1;fetch[3]=now
        except Exception:return

    def channel_fetch_page(self,box,entry,diff,result=None):
        try:
            from telethon import types
            now=asyncio.get_running_loop().time();fetch=self.channel_fetches.get(entry)
            if fetch is None:return
            if result is None:
                result=('empty' if isinstance(diff,types.updates.ChannelDifferenceEmpty) else 'too_long'
                    if isinstance(diff,types.updates.ChannelDifferenceTooLong) else 'difference')
            self.channel_fetch_log(entry,fetch,result,diff,now);fetch[3]=None
            if entry not in box.getting_diff_for:self.channel_fetches.pop(entry,None)
        except Exception:return

    def channel_fetch_log(self,entry,fetch,result,diff,now):
        from telethon import types
        trigger,began,page,page_started=fetch
        # ChannelDifferenceTooLong carries the latest messages in `messages`, a difference in `new_messages`.
        field='messages' if isinstance(diff,types.updates.ChannelDifferenceTooLong) else 'new_messages'
        messages=list(getattr(diff,field,None) or ())
        dates=[m.date for m in messages if isinstance(getattr(m,'date',None),datetime)]
        oldest=round((datetime.now(timezone.utc)-min(dates)).total_seconds()) if dates else None
        elapsed=round((now-page_started)*1000) if page_started is not None else None
        chat=stable_id('chat',getattr(getattr(self,'read_gap_state',None),'account',None),str(-1000000000000-entry))
        # A JSON event like the collector's others (the service configures no INFO logging), written off the loop.
        self.channel_event({'event':'telegram_channel_difference','chat':chat,'trigger':trigger,'result':result,
            'page':page,'messages':len(messages),'final':getattr(diff,'final',None),'elapsed_ms':elapsed,
            'fetch_ms':round((now-began)*1000),'oldest_age_s':oldest})
