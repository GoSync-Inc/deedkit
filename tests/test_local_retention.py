"""Originals on a server without a cold archive: what leaves the disk, what stays, and the sizes it starts at."""
from contextlib import contextmanager
from copy import copy
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from test_archive import archive as archive, event

GIB=1024**3
ROLE=Path(__file__).resolve().parents[1]/'services/messaging/messaging_service/file_lifecycle_role.sql'


def disk(monkeypatch,*,free,total=76*GIB):
    monkeypatch.setattr('shutil.disk_usage',lambda _:SimpleNamespace(total=total,free=free,used=total-free))


def original(archive,mime,*,platform='telegram',mid='one',days=8,payload=None,**done):
    """A downloaded file idle for `days`; `transcript`, `text` or `failed` say how its processing ended."""
    from messaging_service.blobs import BlobWriter
    ar,s,_,_=archive;account='retention-'+platform
    ar.register(account,platform,'Synthetic '+platform,include_chats=['100'])
    payload=payload or ('Synthetic '+platform+mid).encode()
    ar.ingest(event(account=account,platform=platform,provider_id=mid,media=[{'provider_id':'asset-'+mid,
        'filename':'synthetic','mime':mime,'bytes':len(payload)}]))
    job=ar.claim_media('fixture',account=account);writer=BlobWriter(s.files,reserve_bytes=0)
    blob=writer.write([payload]);ar.finish_media(job,blob,writer)
    with s.pool.connection() as c:
        if 'transcript' in done:
            c.execute("UPDATE attachment_enrichment SET state='ready',kind='audio',text_content=%s,metadata='{}' WHERE attachment=%s",
                (done['transcript'],job['id']))
        if 'failed' in done:
            c.execute("UPDATE attachment_enrichment SET state='failed',kind='audio',attempts=%s,error_code='model_timeout' WHERE attachment=%s",
                (done['failed'],job['id']))
        if 'text' in done:
            c.execute("UPDATE attachment_text SET state=%s,text_content=%s WHERE attachment=%s",
                ('ready' if done['text'] else 'unsupported',done['text'] or '',job['id']))
        c.execute("UPDATE attachment_residency SET last_accessed_at=clock_timestamp()-%s*interval '1 day' WHERE digest=%s",
            (days,blob.digest))
    return job['id'],blob


def retain(s,**options):
    from messaging_service.local_retention import LocalRetention
    return LocalRetention(s).run_once(apply=True,**options)


# spec: ANYM-1016
@pytest.mark.parametrize('platform',['telegram','whatsapp'])
def test_a_transcribed_voice_note_leaves_after_a_week_and_its_words_stay(archive,monkeypatch,platform):
    # A WhatsApp note may not come back, so it leaves only for space, and then after a day (ANYM-1017).
    telegram=platform=='telegram'
    _,s,_,_=archive;disk(monkeypatch,free=(60 if telegram else 5)*GIB)
    fid,blob=original(archive,'audio/ogg',platform=platform,transcript='Synthetic harbour words')
    recent,kept=original(archive,'audio/ogg',platform=platform,mid='recent',days=6 if telegram else 0,transcript='Synthetic recent words')
    report=retain(s)
    assert report['evicted']==1 and not (s.files/blob.digest).exists() and (s.files/kept.digest).exists()
    key=s.issue_key('retention-reader',['retention-'+platform])
    item=s.get_attachment(key,fid)
    assert item['original_residency']=='evicted'
    with s.pool.connection() as c:
        assert c.execute('SELECT text_content FROM attachment_enrichment WHERE attachment=%s',(fid,)).fetchone()['text_content']=='Synthetic harbour words'


# spec: ANYM-1016
@pytest.mark.parametrize('mime,platform,done,free_reason,short_reason',[
    # Not processed yet: it waits for the worker.
    ('audio/ogg','telegram',{},'processing_pending','processing_pending'),
    ('audio/ogg','telegram',{'failed':1},'processing_pending','processing_pending'),
    ('image/jpeg','telegram',{},'processing_pending','processing_pending'),
    # The messenger can send it again: it leaves only for space.
    ('video/mp4','telegram',{'text':''},'space_available',None),
    ('image/jpeg','telegram',{'text':'Synthetic sign'},'space_available',None),
    ('audio/ogg','telegram',{'failed':3},'space_available',None),
    ('application/pdf','telegram',{'text':'Synthetic contract'},None,None),
    # The only copy: it stays.
    ('video/mp4','whatsapp',{'text':''},'only_copy','only_copy'),
    ('image/jpeg','whatsapp',{'text':'Synthetic sign'},'only_copy','only_copy'),
    ('application/pdf','whatsapp',{'text':'Synthetic contract'},'only_copy','only_copy'),
    ('audio/ogg','whatsapp',{'failed':3},'only_copy','only_copy'),
    ('audio/ogg','whatsapp',{'transcript':' '},'only_copy','only_copy')])
@pytest.mark.parametrize('short',[False,True])
def test_what_leaves_depends_on_processing_the_messenger_and_free_disk(archive,monkeypatch,mime,platform,done,free_reason,short_reason,short):
    _,s,_,_=archive;disk(monkeypatch,free=(10 if short else 60)*GIB)
    _,blob=original(archive,mime,platform=platform,**done)
    reason=short_reason if short else free_reason
    report=retain(s)
    assert report['reasons']==({reason:1} if reason else {}) and report['evicted']==(0 if reason else 1)
    assert (s.files/blob.digest).exists() is bool(reason)


# spec: ANYM-1016
@pytest.mark.parametrize('mime',['audio/ogg','image/jpeg','video/mp4'])
def test_a_disk_that_filled_up_before_processing_started_frees_room_for_it(archive,monkeypatch,mime):
    _,s,_,_=archive;disk(monkeypatch,free=5*GIB)
    _,again=original(archive,mime);_,only=original(archive,mime,platform='whatsapp')
    # A worker of this kind that finished something within a day needs no such help: the file waits for its words.
    done,_=original(archive,mime,mid='done',days=0,**({'transcript':'Synthetic words'} if mime=='audio/ogg' else {'text':'Synthetic words'}))
    table='attachment_enrichment' if mime=='audio/ogg' else 'attachment_text'
    with s.pool.connection() as c:c.execute(f'UPDATE {table} SET indexed_at=clock_timestamp() WHERE attachment=%s',(done,))
    assert retain(s)['evicted']==0
    with s.pool.connection() as c:c.execute(f"UPDATE {table} SET indexed_at=clock_timestamp()-interval '2 days'")
    disk(monkeypatch,free=8*GIB);assert retain(s)['evicted']==0
    disk(monkeypatch,free=5*GIB);assert retain(s)['evicted']==1
    assert not (s.files/again.digest).exists() and (s.files/only.digest).exists()


# spec: ANYM-1016
def test_a_full_disk_keeps_todays_files_and_stops_at_the_target(archive,monkeypatch):
    _,s,_,_=archive;free={'now':5*GIB}
    monkeypatch.setattr('shutil.disk_usage',lambda _:SimpleNamespace(total=76*GIB,free=free['now'],used=0))
    _,today=original(archive,'video/mp4',mid='today',days=0,text='')
    _,first=original(archive,'video/mp4',mid='first',days=5,text='')
    _,second=original(archive,'video/mp4',mid='second',days=3,text='')
    from messaging_service.local_retention import LocalRetention
    mark=LocalRetention._mark_evicted
    def freed(c,row):
        mark(c,row);free['now']=30*GIB
    monkeypatch.setattr(LocalRetention,'_mark_evicted',staticmethod(freed))
    report=retain(s)
    assert report['evicted']==1 and not (s.files/first.digest).exists()
    assert (s.files/second.digest).exists() and (s.files/today.digest).exists()


# spec: ANYM-1016
@pytest.mark.parametrize('change',["UPDATE account_policies SET exclude_chats='{100}'","UPDATE account_policies SET enabled=false",
    'UPDATE media_jobs SET attempts=8','DELETE FROM media_jobs'])
def test_a_telegram_file_that_can_no_longer_be_requested_is_an_only_copy(archive,monkeypatch,change):
    _,s,_,_=archive;disk(monkeypatch,free=5*GIB)
    _,blob=original(archive,'video/mp4',text='')
    with s.pool.connection() as c:c.execute(change)
    assert retain(s)['reasons']=={'only_copy':1} and (s.files/blob.digest).exists()


# spec: ANYM-1016
@pytest.mark.parametrize('chat,kind,kept',[('100','channel',True),('','user',True),('','channel',False),('200','user',False)])
def test_a_deletion_recorded_but_not_applied_makes_a_telegram_file_an_only_copy(archive,monkeypatch,chat,kind,kept):
    _,s,_,_=archive;disk(monkeypatch,free=5*GIB)
    _,blob=original(archive,'video/mp4',text='')
    with s.pool.connection() as c:
        c.execute("INSERT INTO collector_chats(account,provider_chat,peer_kind) VALUES('retention-telegram','100',%s)",(kind,))
        c.execute("INSERT INTO provider_tombstones VALUES('retention-telegram',%s,'one',now())",(chat,))
    assert retain(s)['reasons']==({'only_copy':1} if kept else {}) and (s.files/blob.digest).exists() is kept


# spec: ANYM-1016
def test_a_voice_note_that_failed_under_an_older_speech_profile_waits_for_the_new_one(archive,monkeypatch):
    _,s,_,_=archive;disk(monkeypatch,free=10*GIB)
    old,_=original(archive,'audio/ogg',failed=3)
    new,_=original(archive,'audio/ogg',mid='done',days=0,transcript='Synthetic words')
    with s.pool.connection() as c:
        c.execute("UPDATE attachment_enrichment SET profile_hash=repeat('a',64) WHERE attachment=%s",(old,))
        c.execute("UPDATE attachment_enrichment SET profile_hash=repeat('b',64),indexed_at=now() WHERE attachment=%s",(new,))
    assert retain(s)['reasons']=={'processing_pending':1}
    with s.pool.connection() as c:c.execute("UPDATE attachment_enrichment SET profile_hash=repeat('b',64)")
    assert retain(s)['evicted']==1


# spec: ANYM-1016
def test_a_worker_that_starts_during_a_pass_ends_the_emergency(archive,monkeypatch):
    from messaging_service.local_retention import LocalRetention
    _,s,_,_=archive;disk(monkeypatch,free=5*GIB)
    first,_=original(archive,'image/jpeg');original(archive,'image/jpeg',mid='two')
    waiting=lambda:LocalRetention(s).status()['work']['text']['waiting']
    before=waiting();mark=LocalRetention._mark_evicted
    def started(c,row):
        mark(c,row);c.execute('UPDATE attachment_text SET indexed_at=clock_timestamp() WHERE attachment=%s',(first,))
    monkeypatch.setattr(LocalRetention,'_mark_evicted',staticmethod(started))
    report=retain(s)
    assert report['evicted']==1 and report['reasons']=={'processing_pending':1}
    assert waiting()==before-1  # the evicted one is not work a worker can do


# spec: ANYM-1016
def test_the_same_bytes_in_whatsapp_and_telegram_are_kept(archive,monkeypatch):
    _,s,_,_=archive;disk(monkeypatch,free=5*GIB)
    original(archive,'video/mp4',text='',payload=b'Synthetic shared')
    _,blob=original(archive,'video/mp4',platform='whatsapp',text='',payload=b'Synthetic shared')
    assert retain(s)['evicted']==0 and (s.files/blob.digest).exists()


# spec: ANYM-1016
def test_a_group_file_nobody_asked_to_recognize_does_not_wait_for_a_worker(archive,monkeypatch):
    _,s,_,_=archive;disk(monkeypatch,free=5*GIB)
    original(archive,'audio/ogg')
    with s.pool.connection() as c:c.execute("UPDATE chats SET chat_type='group'")
    assert retain(s)['evicted']==1


# spec: ANYM-1016
def test_an_evicted_telegram_file_is_requested_again(archive,monkeypatch):
    ar,s,_,_=archive;disk(monkeypatch,free=5*GIB)
    fid,blob=original(archive,'video/mp4',text='')
    assert retain(s)['evicted']==1
    key=s.issue_key('retention-reader',['retention-telegram'],permissions=['read','download'],key_permissions=['read','download'])
    asked=s.request_file_download(key,fid)
    assert asked['request_status']=='queued' and asked['reason']=='managed_original_evicted'
    assert ar.claim_media('fixture',account='retention-telegram')['id']==fid


# spec: ANYM-1016
def test_the_restricted_role_can_run_it_and_status_counts_the_work(archive,monkeypatch):
    from psycopg import sql
    _,s,_,_=archive;disk(monkeypatch,free=10*GIB)
    original(archive,'video/mp4',text='');original(archive,'audio/ogg',mid='waiting')
    role='lifecycle_'+uuid4().hex
    class RestrictedPool:
        @contextmanager
        def connection(self):
            with s.pool.connection() as c:
                c.execute(sql.SQL('SET LOCAL ROLE {}').format(sql.Identifier(role)))
                yield c
    restricted=copy(s);restricted.pool=RestrictedPool()
    with s.pool.connection() as c:c.execute(ROLE.read_text().replace('messaging_file_lifecycle',role))
    try:
        assert retain(restricted)['evicted']==1
        from messaging_service.local_retention import LocalRetention
        status=LocalRetention(restricted).status()
    finally:
        with s.pool.connection() as c:
            c.execute(sql.SQL('DROP OWNED BY {}').format(sql.Identifier(role)))
            c.execute(sql.SQL('DROP ROLE {}').format(sql.Identifier(role)))
    assert status['originals']['evicted']['files']==1 and status['originals']['resident']['files']>=1
    assert status['work']['speech']=={'waiting':1,'ready':0,'ready_last_day':0}
    json.dumps(status)


# spec: ANYM-1016
@pytest.mark.parametrize('total,reserve,days',[(37*GIB,37*GIB//10,3),(71*GIB,71*GIB//10,7),(150*GIB,10*GIB,15),(2000*GIB,10*GIB,30)])
def test_auto_limits_follow_the_disk(monkeypatch,total,reserve,days):
    from messaging_service.media_policy import configure_media_policy,disk_plan
    disk(monkeypatch,free=0,total=total)
    base={'disk_reserve_bytes':GIB,'max_media_bytes':512*1024**2}
    auto=configure_media_policy({**base,'media_disk_reserve_bytes':'auto','media_live_disk_reserve_bytes':'auto','media_prefetch_days':'auto'})
    assert (auto['media_disk_reserve_bytes'],auto['media_live_disk_reserve_bytes'],auto['media_prefetch_days'])==(reserve,reserve//2,days)
    assert disk_plan(total)['target_free']==2*reserve
    # Numbers an operator wrote, and the defaults of a config without the keys, stay as they were.
    kept=configure_media_policy({**base,'media_prefetch_days':1})
    assert (kept['media_disk_reserve_bytes'],kept['media_live_disk_reserve_bytes'],kept['media_prefetch_days'])==(10*GIB,None,1)
