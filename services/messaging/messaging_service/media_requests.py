"""Bounded explicit scheduling of existing authorized originals.

Only collectors contact providers. Requests never reset attempts, bypass provider
cooldowns or change source references. The shared demand lock precedes job locks;
this path never acquires the collector/capacity lock while holding either one.
"""
import psycopg

from .attachment_metadata import attachment_fields, processing_phases
from .media_inventory import LIKELY_EXPIRED
from .media_policy import ELIGIBILITY_JOIN
from .media_retry import MEDIA_MAX_ATTEMPTS,MEDIA_REQUEST_WAKE_SECONDS
from .policy import scope_filter, targets
from .storage_admission import cold_grant
from .status_details import describe
from .store import APIError, serial

PER_KEY_LIMIT=32
GLOBAL_LIMIT=128
# A cold restore the worker has not finished by then yields to the provider.
COLD_RESTORE_STALL_SECONDS=900
# Failures that say nothing against the stored copy; a later request retries R2.
COLD_RETRY={'cold_unavailable','cold_restore_stalled','disk_reserve','cold_size_limit','cold_restore_failed',
    'private_cold_identity_required','cold_worker_unavailable'}
# Local limits: the provider would hit the same disk, so nothing is queued there;
# a new request retries R2 once this much time has passed.
COLD_LOCAL={'disk_reserve','cold_size_limit'}
COLD_LOCAL_RETRY_SECONDS=300
# The restore worker holds this advisory lock exclusively while it runs.
COLD_WORKER_LOCK='deedkit-cold-restore-worker'


def occurrence(c,p,attachment_id,*,lock=False):
    if not isinstance(attachment_id,str) or not 1<=len(attachment_id)<=256:
        raise APIError('not_found',404)
    where,args=scope_filter(p,'m')
    row=c.execute('''SELECT j.*,j.state AS job_state,
        (j.lease_until>clock_timestamp()) AS transfer_active,m.chat,m.provider_id AS provider_message_id,
        m.revision AS message_revision,ch.provider_chat AS provider_chat_id,
        a.digest,a.filename,a.mime,a.bytes,a.id AS registered_id,
        p.enabled AS collection_enabled,p.include_chats,p.exclude_chats,p.discover_chats,
        el.occurrence AS download_eligibility,el.history_bound,'''+LIKELY_EXPIRED+''' AS likely_expired
        FROM media_jobs j JOIN messages m ON m.id=j.message AND m.account=j.account
        JOIN chats ch ON ch.id=m.chat AND ch.account=m.account
        JOIN account_policies p ON p.account=m.account
        LEFT JOIN attachments a ON a.id=j.id AND a.active AND a.message=m.id
        '''+ELIGIBILITY_JOIN+'''
        WHERE j.id=%s AND NOT m.deleted AND j.state<>'superseded' AND '''+where+
        (' FOR UPDATE OF j' if lock else ''),[attachment_id,*args]).fetchone()
    return row


def cold_copy(c,digest,size):
    """Restore state of the cold copy (ANYM-350), or None without one or without the grant.

    A gateway whose role predates the restore grant keeps the provider path.
    """
    granted=c.execute("""SELECT CASE WHEN to_regclass('public.attachment_cold_copies') IS NULL THEN false
        ELSE has_table_privilege('public.attachment_cold_copies','SELECT')
         AND has_column_privilege('public.attachment_cold_copies','restore_state','UPDATE')
         AND has_column_privilege('public.attachment_cold_copies','restore_attachment','UPDATE')
         AND has_column_privilege('public.attachment_cold_copies','restore_requested_at','UPDATE')
         AND has_column_privilege('public.attachment_cold_copies','restore_finished_at','UPDATE')
         AND has_column_privilege('public.attachment_cold_copies','restore_error','UPDATE') END AS ok""").fetchone()['ok']
    if not granted:return None
    return c.execute('''SELECT (state='verified' AND ciphertext_sha256 IS NOT NULL AND verified_at IS NOT NULL) AS verified,
        restore_state,restore_error,(restore_state='requested' AND restore_requested_at<=
         clock_timestamp()-make_interval(secs=>%s)) AS stalled,
        coalesce(greatest(0,ceil(extract(epoch FROM restore_finished_at+make_interval(secs=>%s)-clock_timestamp()))),0)::bigint AS local_wait,
        NOT pg_try_advisory_xact_lock_shared(hashtextextended(%s,0)) AS worker
        FROM attachment_cold_copies WHERE digest=%s AND bytes=%s''',
        (COLD_RESTORE_STALL_SECONDS,COLD_LOCAL_RETRY_SECONDS,COLD_WORKER_LOCK,digest,size)).fetchone()


def cold_inactive(c):
    """The table exists but this gateway lacks the restore grant (ANYM-350)."""
    return c.execute("""SELECT to_regclass('public.attachment_cold_copies') IS NOT NULL
        AND NOT has_table_privilege('public.attachment_cold_copies','SELECT') AS inactive""").fetchone()['inactive']


def provider_demand(c,key_digest):
    """Outstanding provider demand, including fallbacks reserved by queued cold restores.

    Every provider admission counts them once this role may read cold copies.
    """
    cold=cold_grant(c)
    reserved='''OR (j.state='ready' AND EXISTS(SELECT FROM attachment_cold_copies cc
        WHERE cc.restore_attachment=j.id AND cc.restore_state='requested'))''' if cold else ''
    return c.execute('''SELECT count(*) AS total,count(*) FILTER(WHERE j.request_key_digest=%s) AS own
        FROM media_jobs j WHERE j.requested_until>clock_timestamp() AND (j.state IN ('queued','leased') '''+reserved+')',
        (key_digest,)).fetchone()


def request(store,c,p,attachment_id,retention=None):
    if retention is not None:
        from .file_keeping import CHOICES,choose
        if retention not in CHOICES:raise APIError('invalid_parameters')
        if not isinstance(attachment_id,str) or not 1<=len(attachment_id)<=256:raise APIError('not_found',404)
        chosen=choose(store,c,p,attachment_id,retention)
        # Only a file to keep is fetched again; the other choices ask for no download and refresh no clock.
        if retention!='keep' or chosen['state']=='limit_reached':
            return serial({'attachment_id':attachment_id,'changes_provider_state':False,'request_status':'not_requested','retention':chosen})
        return {**request(store,c,p,attachment_id),'retention':serial(chosen)}
    result=_request(store,c,p,attachment_id)
    # A managed answer that queued nothing must not say the provider is fetching.
    if result.get('rehydration_source')=='provider' and result['request_status'] not in ('queued','coalesced','processing'):
        result['rehydration_source']='none'
    return result


def _request(store,c,p,attachment_id):
    from .file_lifecycle import lifecycle_lock,original_residency,touch_original
    # Lifecycle precedes demand/job locks and protects presence/touch/requeue.
    lifecycle_lock(c)
    # Quota and idempotency must serialize across HTTP workers and credentials.
    c.execute("SELECT pg_advisory_xact_lock(hashtextextended('media-demand-admission',0))")
    row=occurrence(c,p,attachment_id,lock=True)
    if row is None:
        # Fixture/legacy attachments can exist without a media job; no fetch is
        # possible, but a present original needs no request at all.
        where,args=scope_filter(p,'m')
        row=c.execute('''SELECT a.*,m.account,m.chat,m.provider_id AS provider_message_id,
            m.revision AS message_revision,ch.provider_chat AS provider_chat_id
            FROM attachments a JOIN messages m ON m.id=a.message
            JOIN chats ch ON ch.id=m.chat AND ch.account=m.account
            WHERE a.id=%s AND a.active AND NOT m.deleted AND '''+where,[attachment_id,*args]).fetchone()
        if row is None:raise APIError('not_found',404)
    targets(p,[attachment_id])
    present=None
    managed=False
    if row.get('digest'):
        state = original_residency(store.files, {'sha256': row['digest'], 'bytes': row['bytes']}, c)
        present, managed = state == 'resident', state == 'evicted'
    row.update(processing_phases(c,row))
    if present is False and not managed:
        row['original_residency']='missing'
    result=attachment_fields(row,original_present=present)
    result.update(attachment_id=attachment_id,changes_provider_state=False,
        poll_operation='get_attachment',poll_after_seconds=3)
    if row.get('digest'):
        touch_original(c,row['digest'],row['bytes'])
    if row.get('digest') and not managed:
        result.update(request_status='ready' if present else 'unavailable',
            reason='original_downloaded' if present else 'original_missing',requested_until=None)
        if present and recognition_request(c,p,row):
            # ANYM-805: the stored original of an on-request chat is recognized now that an agent asked.
            recognition_requested(result)
            result.update(recognition_request='requested',next_action='get_attachment',poll_after_seconds=60)
        return serial(result)
    if managed and 'job_state' not in row:
        result.update(request_status='unavailable',reason='provider_source_unavailable',requested_until=None)
        return serial(result)
    if row['job_state']=='ready' and not managed:
        result.update(request_status='unavailable',reason='original_not_registered',requested_until=None)
        return serial(result)
    fallback=False;cold=None
    if managed:
        cold=cold_copy(c,row['digest'],row['bytes'])
        result['rehydration_source']='provider'
        if cold is None and cold_inactive(c):result['cold_failure']='cold_first_inactive'
        if cold and cold['restore_state']=='requested' and (cold['stalled'] or not cold['worker']):
            # The worker missed its window or is not running: record it and ask the provider now.
            error='cold_restore_stalled' if cold['stalled'] else 'cold_worker_unavailable'
            # A live capacity lease stays: the worker may still be writing (ANYM-350).
            c.execute("""UPDATE attachment_cold_copies SET restore_state='failed',restore_error=%s,
                restore_finished_at=greatest(restore_finished_at,clock_timestamp()) WHERE digest=%s""",(error,row['digest']))
            cold.update(restore_state='failed',restore_error=error);fallback=True
        if cold and cold['restore_state']=='failed' and cold['restore_error']:result['cold_failure']=cold['restore_error']
        # A provider job that is not running (ready, failed or exhausted) never blocks the owner's own copy.
        idle_job=row['job_state'] in ('ready','failed') or (row['job_state']=='queued' and row['attempts']>=MEDIA_MAX_ATTEMPTS)
        if cold and cold['verified'] and idle_job:
            if cold['restore_state']=='requested':
                # Another occurrence of the digest may have asked first; this one's recognition follows too (ANYM-805).
                recognition_request(c,p,row)
                result.update(request_status='coalesced',reason='managed_original_evicted',rehydration_source='cold_archive',
                    requested_until=row['requested_until'],next_action='get_attachment',poll_after_seconds=10)
                return serial(result)
            if cold['restore_state']=='failed' and cold['restore_error'] in COLD_LOCAL and cold['local_wait']>0:
                result.update(request_status='unavailable',reason=cold['restore_error'],rehydration_source='cold_archive',
                    requested_until=None,retry_after_seconds=cold['local_wait'],next_action='request_file_download_after_retry')
                return serial(result)
            active=row['job_state']=='ready' and c.execute('SELECT %s::timestamptz>clock_timestamp() AS active',
                (row['requested_until'],)).fetchone()['active']
            if not fallback and cold['restore_state']=='idle' and not cold['worker']:
                result['cold_failure']='cold_worker_unavailable'
            elif not fallback and (cold['restore_state']=='idle' or
                    ((not active or cold['restore_error'] in COLD_LOCAL) and cold['restore_error'] in COLD_RETRY)):
                return cold_request(c,p,attachment_id,row,result)
    if (not row['collection_enabled'] or row['provider_chat_id'] in row['exclude_chats'] or
            not (row['discover_chats'] or row['provider_chat_id'] in row['include_chats'])):
        result.update(request_status='blocked',reason='collection_disabled',requested_until=None,
            next_action='check_collection_policy')
        return serial(result)
    if row['job_state']=='leased' and row['transfer_active']:
        # A download that started before the request (a subscription since paused, an older collector):
        # its recognition follows the request once it is stored (ANYM-805).
        recognition_request(c,p,row)
        result.update(request_status='processing',requested_until=row['requested_until'],
            next_action='get_attachment')
        return serial(result)
    if row['job_state']=='failed' or row['attempts']>=MEDIA_MAX_ATTEMPTS:
        result.update(request_status='failed',reason=row['error_code'] or 'retry_exhausted',
            requested_until=None)
        if row.get('likely_expired'):
            # ANYM-815: read-time wording; the recorded code stays as evidence and nothing is queued.
            detail=describe('provider_media_likely_expired',job_state='failed')
            result.update(reason='provider_media_likely_expired',recorded_error_code=result['reason'],
                explanation=detail['explanation'],next_action=detail['next_action'])
        return serial(result)
    active=c.execute('SELECT %s::timestamptz>clock_timestamp() AS active',
        (row['requested_until'],)).fetchone()['active']
    deferred=c.execute('''SELECT %s::timestamptz>=clock_timestamp()+%s*interval '1 second' AS deferred,
        greatest(0,ceil(extract(epoch FROM %s::timestamptz-clock_timestamp())))::bigint AS retry_after_seconds''',
        (row['next_due'],MEDIA_REQUEST_WAKE_SECONDS,row['next_due'])).fetchone()
    # A long transient backoff (hours) does not defer an explicit request; a provider wait still running does.
    long_backoff=deferred['deferred'] and row['job_state']=='queued' and row['error_code']!='rate_limited'
    # A ready managed job in its window is only a cold restore's reserved fallback;
    # nobody serves it without the restore grant (undo), so the provider is asked now.
    if active and not fallback and not (managed and row['job_state']=='ready'):
        # The window of an earlier request is open: no new quota is taken, but the backoff that began after it still yields.
        if long_backoff:wake_backoff(c,row,result,attachment_id)
        result.update(request_status='coalesced',requested_until=row['requested_until'])
        return serial(result)
    if deferred['deferred'] and row['error_code']=='rate_limited':
        # A provider-requested wait still running holds the job.
        result.update(request_status='deferred',reason='retry_after_request_window',
            requested_until=None,retry_after_seconds=deferred['retry_after_seconds'],
            next_action='request_file_download_after_retry')
        return serial(result)
    count=provider_demand(c,p['key_digest'])
    if count['total']>=GLOBAL_LIMIT or count['own']>=PER_KEY_LIMIT:
        raise APIError('media_request_limit',429)
    until=c.execute('''UPDATE media_jobs SET requested_until=clock_timestamp()+interval '1 hour',
        request_key_digest=%s WHERE id=%s RETURNING requested_until''',
        (p['key_digest'],attachment_id)).fetchone()['requested_until']
    if long_backoff:wake_backoff(c,row,result,attachment_id)
    if managed and row['job_state']=='ready':
        changed=c.execute('SELECT public.queue_managed_original(%s) AS queued',(attachment_id,)).fetchone()['queued']
        if not changed:raise APIError('original_requeue_conflict',409)
    # Without a confirmed bound the request is recorded but promises no download.
    row.update(requested_until=until,download_eligibility='eligible' if row['history_bound']=='confirmed' else 'unknown')
    result.update(attachment_fields(row,original_present=present))
    result.update(request_status='queued',requested_until=until,
        download_request={'state':'requested','until':until},next_action='get_attachment')
    if managed:result['reason']='managed_original_evicted'
    return serial(result)


def recognition_request(c,p,row):
    """Record an agent's request on a job whose recognition is withheld (ANYM-805); True when it was withheld.

    The request key digest is the evidence the enricher and the indexer read; it opens no request window, so it
    takes no request quota (provider_demand counts open windows only) and moves no download.
    """
    if row.get('request_key_digest') is not None:return False
    from .media_policy import DESCRIPTION_SKIPPED, JOB_DESCRIPTION_SHAPE, ON_REQUEST_CHAT
    # Also an image whose description waits for a request in any chat (owner 11-09: old images and stickers), and
    # one still downloading, by its job's descriptor (no attachment row yet).
    return c.execute('''UPDATE media_jobs j SET request_key_digest=%s FROM messages m
        WHERE j.id=%s AND m.id=j.message AND j.request_key_digest IS NULL
        AND ('''+ON_REQUEST_CHAT+''' OR EXISTS(SELECT FROM attachments a WHERE a.id=j.id AND '''+DESCRIPTION_SKIPPED+''')
            OR NOT EXISTS(SELECT FROM attachments a WHERE a.id=j.id) AND '''+JOB_DESCRIPTION_SHAPE+''')
        RETURNING j.id''',
        (p['key_digest'],row['id'])).fetchone() is not None


def recognition_requested(result):
    """The answer to a recorded recognition request reads as queued work, not as waiting for one (ANYM-805)."""
    for key in ('extraction_status','enrichment_status'):
        if result.get(key)=='available_on_request':result[key]='queued'
    result.pop('recognition_reason',None);result.pop('recognition_next_action',None)


def wake_backoff(c,row,result,attachment_id):
    """Make a queued job due now for an open request window; no attempt is spent (ANYM-699).

    The gateway role cannot write next_due: schema 66 offers wake_media_job. Before that migration (or without the
    grant) the call is skipped and the job keeps waiting, which is the behaviour of the previous release.
    """
    try:
        with c.transaction():
            due=c.execute('SELECT public.wake_media_job(%s) AS due',(attachment_id,)).fetchone()['due']
    except (psycopg.errors.UndefinedFunction,psycopg.errors.InsufficientPrivilege):
        return
    if due is not None:
        row['next_due']=due
        if 'next_due' in result:result['next_due']=due


def cold_request(c,p,attachment_id,row,result):
    """Queue a restore from the verified R2 copy; no collector job is queued.

    The demand window opens only when the provider path would accept this
    request, so the worker's fallback never bypasses collection policy, the
    attempt cap or cooldown. An explicit request also reaches below the history
    bound (owner 2026-10-23, ANYM-477).
    """
    outstanding=c.execute("""SELECT count(*) AS total FROM attachment_cold_copies WHERE restore_state='requested'
        AND restore_requested_at>clock_timestamp()-make_interval(secs=>%s)""",(COLD_RESTORE_STALL_SECONDS,)).fetchone()['total']
    if outstanding>=GLOBAL_LIMIT:raise APIError('media_request_limit',429)
    provider=(row['job_state']=='ready' and row['collection_enabled'] and row['provider_chat_id'] not in row['exclude_chats'] and
        (row['discover_chats'] or row['provider_chat_id'] in row['include_chats']) and row['attempts']<MEDIA_MAX_ATTEMPTS and not c.execute(
        "SELECT %s::timestamptz>=clock_timestamp()+interval '1 hour' AS deferred",(row['next_due'],)).fetchone()['deferred'])
    if provider:
        # The fallback is provider demand: it is admitted against the same quotas now.
        count=provider_demand(c,p['key_digest'])
        if count['total']>=GLOBAL_LIMIT or count['own']>=PER_KEY_LIMIT:raise APIError('media_request_limit',429)
    until=None
    if provider:
        until=c.execute('''UPDATE media_jobs SET requested_until=clock_timestamp()+interval '1 hour',
            request_key_digest=%s WHERE id=%s RETURNING requested_until''',(p['key_digest'],attachment_id)).fetchone()['requested_until']
    else:
        # The restored original's recognition follows the request too (ANYM-805).
        recognition_request(c,p,row)
    c.execute('''UPDATE attachment_cold_copies SET restore_state='requested',restore_attachment=%s,
        restore_requested_at=clock_timestamp(),restore_error=NULL,
        restore_finished_at=CASE WHEN restore_finished_at>clock_timestamp() THEN restore_finished_at END WHERE digest=%s''',
        (attachment_id if provider else None,row['digest']))
    result.pop('cold_failure',None)
    result.update(request_status='queued',reason='managed_original_evicted',rehydration_source='cold_archive',
        requested_until=until,download_request={'state':'requested','until':until},next_action='get_attachment',
        poll_after_seconds=10)
    return serial(result)
