"""Retention of originals on a server without a cold archive (docs/personal-install.md, owner 2026-12-26).

The same journal, locks and integrity checks as file_lifecycle; only the rule differs. An original leaves the disk
when its processing is finished and it is not the only copy of its content:

- a voice note or other audio with a complete transcript, or
- anything the messenger can send again: Telegram, in a chat that is still collected. WhatsApp cannot be relied on for
  that (PROVIDER_MEDIA_RETENTION_DAYS), so its photos, videos and documents stay.

With enough free disk only Telegram files whose words are kept (transcripts, extracted documents) leave, after a week
without a request; so a WhatsApp voice note can still be played while there is room. Below media_policy.disk_plan's
target everything the rule allows leaves after a day, until the target is met. What an agent marked comes first
(file_keeping.py): a kept original never leaves, a discarded one leaves at the next pass if the rule allows it at all.

A disk that filled up before processing ever ran would wait for itself: processing needs room to start, and unprocessed
files do not leave. So below STUCK_FREE_BYTES a kind of file whose worker finished nothing for a day also leaves
unprocessed, but only what Telegram can send again. A deletion the collector has recorded but not applied yet makes a
Telegram file an only copy.
"""
import shutil

from .enrichment import FINAL_LIMIT_CODES
from .file_keeping import DISCARDED
from .file_lifecycle import LifecycleWorker
from .media_policy import DESCRIPTION_SKIPPED, RECOGNITION_WITHHELD, audio_mime, disk_plan
from .media_retry import MEDIA_MAX_ATTEMPTS

IDLE_DAYS=7
SHORT_IDLE_DAYS=1
STUCK_FREE_BYTES=6*1024**3  # BUILD_FREE_BYTES of deploy/personal_background.py: from here on processing can start

AUDIO=audio_mime('a.mime')
# Work the indexer or the speech worker will still do by itself; a failure they no longer retry does not wait.
PENDING='(CASE WHEN '+AUDIO+""" THEN (coalesce(e.state,'unconfigured') IN ('unconfigured','queued','leased')
        OR e.state='failed' AND (e.attempts<3 OR %(profile)s::text IS NOT NULL AND e.profile_hash IS DISTINCT FROM %(profile)s) AND coalesce(e.error_code,'')<>ALL(%(final)s))
        AND NOT """+DESCRIPTION_SKIPPED+"""
    ELSE coalesce(f.state,'queued') IN ('queued','leased') END AND NOT """+RECOGNITION_WITHHELD+')'
TRANSCRIBED='('+AUDIO+""" AND coalesce(e.state='ready' AND e.kind='audio' AND e.source_digest=a.digest
    AND e.source_revision=m.revision AND e.text_content ~ '\\S' AND NOT e.truncated AND e.error_code IS NULL
    AND NOT e.metadata @> '{"source_truncated":true}' AND NOT e.metadata @> '{"audio_truncated":true}'
    AND NOT e.metadata @> '{"complete":false}',false))"""
EXTRACTED='(NOT '+AUDIO+""" AND left(a.mime,6) NOT IN ('image/','video/') AND coalesce(f.state='ready'
    AND f.source_digest=a.digest AND f.source_revision=m.revision AND f.text_content ~ '\\S' AND NOT f.truncated
    AND f.error_code IS NULL AND NOT f.extraction_metadata @> '{"complete":false}',false))"""
# What media_requests.request accepts for an evicted original of a messenger that keeps its files.
REFETCHABLE="""EXISTS(SELECT FROM media_jobs j JOIN accounts ac ON ac.id=m.account JOIN account_policies p ON p.account=m.account
    JOIN chats ch ON ch.id=m.chat WHERE j.id=a.id AND j.state='ready' AND j.attempts<%(attempts)s
    AND ac.platform='telegram' AND p.enabled AND NOT ch.provider_chat=ANY(p.exclude_chats)
    AND (p.discover_chats OR ch.provider_chat=ANY(p.include_chats))
    AND NOT EXISTS(SELECT FROM provider_tombstones t WHERE t.account=m.account AND t.provider_id=m.provider_id
        AND (t.provider_chat=ch.provider_chat OR t.provider_chat='' AND EXISTS(SELECT FROM collector_chats cc
            WHERE cc.account=t.account AND cc.provider_chat=ch.provider_chat AND cc.peer_kind IN ('user','chat')))))"""


class LocalRetention(LifecycleWorker):
    @staticmethod
    def _chat_policy(c,digest):
        return False  # the rule of a cold archive; skipping it saves a scan of the chats for every file

    profile=None

    @staticmethod
    def _profile(c):
        """The speech profile now in use: the worker tries a file again that failed under another one."""
        row=c.execute('''SELECT profile_hash FROM attachment_enrichment WHERE kind='audio' AND state='ready' AND profile_hash IS NOT NULL
            ORDER BY indexed_at DESC NULLS LAST LIMIT 1''').fetchone()
        return row and row['profile_hash']

    @staticmethod
    def _idle(c):
        """Which workers finished nothing for a day; asked again for every file, one may have started meanwhile."""
        return dict(c.execute('''SELECT
            NOT EXISTS(SELECT FROM attachment_enrichment WHERE indexed_at>now()-interval '1 day') AS audio_idle,
            NOT EXISTS(SELECT FROM attachment_text WHERE indexed_at>now()-interval '1 day') AS text_idle''').fetchone())

    def _disk(self):
        usage=shutil.disk_usage(self.store.files)
        return {'total':usage.total,'free':usage.free,'target_free':disk_plan(usage.total)['target_free']}

    def _short(self):
        disk=self._disk()
        return disk['free']<disk['target_free']

    def _candidates(self,c,limit):
        return c.execute('''SELECT * FROM attachment_residency WHERE state='resident' AND NOT pinned
            AND last_accessed_at<=clock_timestamp()-%s*interval '1 day' ORDER BY updated_at,last_accessed_at,digest LIMIT %s''',
            (SHORT_IDLE_DAYS if self._short() else IDLE_DAYS,limit)).fetchall()

    def _not_due(self,c,row,chat):
        old=c.execute("SELECT %s::timestamptz<=clock_timestamp()-%s*interval '1 day' AS old",
            (row['last_accessed_at'],SHORT_IDLE_DAYS if self._short() else IDLE_DAYS)).fetchone()['old']
        return None if old else 'recently_requested'

    def _retained(self,c,row,rows,chat):
        idle=self._idle(c) if self._disk()['free']<STUCK_FREE_BYTES else {'audio_idle':False,'text_idle':False}
        state=c.execute('SELECT bool_or('+PENDING+' AND NOT CASE WHEN '+AUDIO+' THEN %(audio_idle)s ELSE %(text_idle)s END) AS pending,bool_and(('+TRANSCRIBED+' OR '+EXTRACTED+') AND '+REFETCHABLE+') AS worded,'
            +'bool_and('+TRANSCRIBED+' OR '+REFETCHABLE+''') AS spare
            FROM attachments a JOIN messages m ON m.id=a.message
            LEFT JOIN attachment_text f ON f.attachment=a.id LEFT JOIN attachment_enrichment e ON e.attachment=a.id
            WHERE a.digest=%(digest)s AND a.active AND NOT m.deleted''',
            {'digest':row['digest'],'final':list(FINAL_LIMIT_CODES),'attempts':MEDIA_MAX_ATTEMPTS,
             'profile':self.profile,**idle}).fetchone()
        if state['pending']:return 'processing_pending'
        if not state['spare']:return 'only_copy'
        if state['worded'] or self._short():return None
        discarded=c.execute('SELECT %s::timestamptz='+DISCARDED+' AS yes',(row['last_accessed_at'],)).fetchone()['yes']
        return None if discarded else 'space_available'

    def run_once(self,**options):
        with self.store.pool.connection() as c:self.profile=self._profile(c)
        return {**super().run_once(**options),'cold_copy_required':False,'disk':self._disk()}

    def status(self):
        """What the owner's agent needs to see: disk, originals and how far the background work is."""
        with self.store.pool.connection() as c:
            c.execute("SET LOCAL statement_timeout='60s'")
            originals={r['state']:{'files':r['files'],'bytes':int(r['bytes'])} for r in c.execute(
                'SELECT state,count(*) AS files,sum(bytes) AS bytes FROM attachment_residency GROUP BY state').fetchall()}
            work=c.execute('SELECT CASE WHEN '+AUDIO+''' THEN 'speech' ELSE 'text' END AS kind,
                count(*) FILTER(WHERE '''+PENDING+''' AND coalesce(r.state,'resident')<>'evicted') AS waiting,
                count(*) FILTER(WHERE CASE WHEN '''+AUDIO+''' THEN e.state='ready' ELSE f.state='ready' END) AS ready,
                count(*) FILTER(WHERE CASE WHEN '''+AUDIO+''' THEN e.state='ready' AND e.indexed_at>now()-interval '1 day'
                    ELSE f.state='ready' AND f.indexed_at>now()-interval '1 day' END) AS ready_last_day
                FROM attachments a JOIN messages m ON m.id=a.message
                LEFT JOIN attachment_text f ON f.attachment=a.id LEFT JOIN attachment_enrichment e ON e.attachment=a.id
                LEFT JOIN attachment_residency r ON r.digest=a.digest
                WHERE a.active AND NOT m.deleted GROUP BY 1''',{'final':list(FINAL_LIMIT_CODES),'profile':self._profile(c)}).fetchall()
        return {'disk':self._disk(),'originals':originals,'work':{r.pop('kind'):r for r in map(dict,work)}}
