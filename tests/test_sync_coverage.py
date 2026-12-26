"""Per-account coverage under the current collection policy (ANYM-812). Synthetic rows only."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from uuid import uuid4

import pytest
from hypothesis import HealthCheck, given, settings, strategies as st

from messaging_service import coverage
from messaging_service.capabilities import CAPABILITY_SECTIONS
from messaging_service.collector_state import CollectorState
from messaging_service.enrichment import EnrichmentWorker
from messaging_service.enrichment_health import NO_WORKER_MAX_AGE_S
from messaging_service.enrichment_providers import profile_hash, validate_profile
from messaging_service.envelope import stable_id
from messaging_service.file_index import FileIndexer
from messaging_service.media_policy import recognition_withheld
from messaging_service.presentation import render
from messaging_service.sync_status import get_sync_status
from test_archive import archive as archive, event


ACCOUNT = 'archive-test'
WA = 'coverage-wa'
_serial = iter(range(10**9))


def publish(ar, account=ACCOUNT, *, days=7, since=None, chats=(('100', 'user'), ('200', 'chat'))):
    """The collector run's lease and window, and each chat's confirmed bound."""
    epoch = ar.acquire(account, 'coverage-owner')
    state = CollectorState(ar, account, ('coverage-owner', epoch))
    state.media_policy(days, since)
    with ar.store.pool.connection() as c:
        for chat, kind in chats:
            c.execute('''INSERT INTO collector_chats(account,provider_chat,peer_kind,history_since)
                VALUES(%s,%s,%s,%s) ON CONFLICT(account,provider_chat) DO UPDATE SET peer_kind=excluded.peer_kind,
                history_since=excluded.history_since''', (account, chat, kind, since))
    return state


def message(ar, *, account=ACCOUNT, chat='100', days=0.0, mime='image/jpeg', platform='telegram'):
    n = next(_serial)
    at = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    provider_id = f'cov-{n}' if platform == 'telegram' else f'true_{chat}_3EB0COV{n}'
    sender = {'sender': '901@lid', 'direction': 'incoming'} if platform == 'whatsapp' else {}
    mid = ar.ingest(event(account=account, platform=platform, chat=chat, provider_id=provider_id, sent_at=at, **sender,
        updated_at=at, media=[{'provider_id': f'media-cov-{n}', 'filename': f'cov-{n}.bin', 'mime': mime,
                               'bytes': 4}]))['message']
    with ar.store.pool.connection() as c:
        return c.execute('SELECT id FROM media_jobs WHERE message=%s', (mid,)).fetchone()['id'], mid


def stored(ar, s, mime, *, chat='100', text='ready', content='', enrichment='unconfigured', attempts=0,
           error=None, waited='1 minute', account=ACCOUNT):
    """A downloaded original; the triggers queue its text and enrichment rows, which are then set as named."""
    job, mid = message(ar, account=account, chat=chat, mime=mime)
    digest = hashlib.sha256(job.encode()).hexdigest()
    with s.pool.connection() as c:
        c.execute('''INSERT INTO attachments(id,message,digest,filename,mime,bytes)
            SELECT %s,%s,%s,descriptor->>'filename',%s,4 FROM media_jobs WHERE id=%s''', (job, mid, digest, mime, job))
        c.execute("UPDATE media_jobs SET state='ready',error_code=NULL WHERE id=%s", (job,))
        if text is not None:
            c.execute('UPDATE attachment_text SET state=%s,text_content=%s WHERE attachment=%s', (text, content, job))
        c.execute('''UPDATE attachment_enrichment SET state=%s,attempts=%s,error_code=%s,
            lease_until=CASE WHEN %s='leased' THEN clock_timestamp()+interval '10 minutes' END,
            updated_at=clock_timestamp()-%s::interval WHERE attachment=%s''',
            (enrichment, attempts, error, enrichment, waited, job))
    return job


def evict(s, job):
    with s.pool.connection() as c:
        digest = c.execute('SELECT digest FROM attachments WHERE id=%s', (job,)).fetchone()['digest']
        eviction = uuid4()
        c.execute('''INSERT INTO attachment_eviction_journal(id,digest,bytes,root_device,root_inode,state,completed_at)
            VALUES(%s,%s,4,1,1,'completed',clock_timestamp())''', (eviction, digest))
        c.execute('''UPDATE attachment_residency SET state='evicted',eviction_id=%s,evicted_at=clock_timestamp()
            WHERE digest=%s''', (eviction, digest))


def profiles(s, kinds=('audio', 'image', 'document'), *, account=ACCOUNT, enabled=True, observed='0 seconds'):
    with s.pool.connection() as c:
        for kind in kinds:
            c.execute('''INSERT INTO processing_profiles(account,kind,provider,model,enabled,observed_at,expires_at)
                VALUES(%s,%s,'openai','synthetic',%s,clock_timestamp()-%s::interval,clock_timestamp()+interval '1 hour')
                ON CONFLICT(account,kind) DO UPDATE SET enabled=excluded.enabled,observed_at=excluded.observed_at''',
                (account, kind, enabled, observed))


def group(s, account=ACCOUNT, chat='200'):
    with s.pool.connection() as c:
        c.execute("UPDATE chats SET chat_type='group' WHERE account=%s AND provider_chat=%s", (account, chat))


def status(s, account=ACCOUNT):
    with s.pool.connection() as c:
        result = get_sync_status(c, {'accounts': [account], 'chat_ids': None})
    return next(row for row in result['sources'] if row['account'] == account), result


@pytest.fixture()
def cov(archive):
    ar, s, key, _ = archive
    ar.register(ACCOUNT, 'telegram', 'Synthetic archive', include_chats=['100', '200'])
    with s.pool.connection() as c:
        c.execute('DELETE FROM processing_profiles')
    return ar, s, key


def mixed(ar, s):
    """Criterion 1's account: one row per bucket."""
    publish(ar)
    ar.ingest(event(chat='200', provider_id='cov-group-seed'))
    group(s)
    rows = {'image': stored(ar, s, 'image/jpeg'),
            'voice': stored(ar, s, 'audio/ogg', waited='3 hours'),
            'document': stored(ar, s, 'application/pdf', content='Договор поставки'),
            'withheld': stored(ar, s, 'image/jpeg', chat='200'),
            'evicted': stored(ar, s, 'image/png'),
            'no_text': stored(ar, s, 'application/pdf', text='unsupported'),
            'to_index': stored(ar, s, 'text/plain', text='queued', enrichment='ready')}
    evict(s, rows['evicted'])
    rows['group_job'] = message(ar, chat='200', days=1)[0]
    rows['old_job'] = message(ar, days=30)[0]
    rows['eligible_job'] = message(ar, days=1)[0]
    return rows


# spec: ANYM-887
def test_a_skipped_image_is_not_due_work_in_sync_status(cov):
    ar, s, _ = cov
    profiles(s)
    publish(ar)
    old = stored(ar, s, 'image/jpeg')
    with s.pool.connection() as c:
        c.execute("UPDATE messages m SET sent_at=clock_timestamp()-interval '30 days' FROM attachments a "
                  "WHERE a.id=%s AND m.id=a.message", (old,))
    block = status(s)[0]['coverage']
    assert block['due']['to_recognize']['total'] == 0 and block['state'] == 'done'
    assert block['available_on_request']['stored_not_recognized'] == 1
    with s.pool.connection() as c:  # an agent asked: due work again
        c.execute("UPDATE media_jobs SET request_key_digest='synthetic-key' WHERE id=%s", (old,))
    block = status(s)[0]['coverage']
    assert block['due']['to_recognize']['image'] == 1 and block['available_on_request']['stored_not_recognized'] == 0


# spec: ANYM-890
def test_sync_status_counts_waiting_audio_as_on_request(cov):
    ar, s, _ = cov
    profiles(s)
    publish(ar)
    music = stored(ar, s, 'audio/mpeg')
    with s.pool.connection() as c:
        mid, chat = c.execute('''UPDATE chats SET chat_type='group' FROM attachments a JOIN messages m ON m.id=a.message
            WHERE a.id=%s AND chats.id=m.chat RETURNING m.id AS mid, chats.id AS chat''', (music,)).fetchone().values()
        c.execute('''INSERT INTO message_metadata(message,revision,metadata)
            SELECT id,revision,'{"media_kind":"audio"}'::jsonb FROM messages WHERE id=%s''', (mid,))
    token = s.issue_key('audio-watcher', [ACCOUNT], permissions=['read', 'subscription-write'],
                        key_permissions=['read', 'subscription-write'])
    s.create_subscription(token, [chat])  # a subscribed group: ANYM-805 does not withhold it
    block = status(s)[0]['coverage']
    assert block['due']['to_recognize']['total'] == 0 and block['state'] == 'done'
    assert block['available_on_request']['stored_not_recognized'] == 1
    with s.pool.connection() as c:  # an agent asked: due work again
        c.execute("UPDATE media_jobs SET request_key_digest='synthetic-key' WHERE id=%s", (music,))
    block = status(s)[0]['coverage']
    assert block['due']['to_recognize']['audio'] == 1 and block['available_on_request']['stored_not_recognized'] == 0


# spec: ANYM-812
def test_each_file_lands_in_one_coverage_bucket_and_the_verdict_follows_the_due_work(cov):
    ar, s, _ = cov
    profiles(s)
    rows = mixed(ar, s)
    row, _ = status(s)
    block = row['coverage']
    assert block['state'] == 'behind'
    assert block['due']['to_download'] == 1 and block['due']['to_index'] == 1
    assert block['due']['to_recognize'] == {'audio': 1, 'image': 1, 'document': 1, 'total': 3}
    assert block['available_on_request']['stored_not_recognized'] == 2
    assert block['available_on_request']['not_downloaded'] == {'group_chat_on_request': 1,
                                                               'outside_prefetch_window': 1}
    assert block['available_on_request']['total'] == 4
    assert block['available_on_request']['next_action'] == 'request_file_download'
    assert block['available_on_request']['likely_expired'] is None  # Telegram publishes no media expiry
    assert block['not_recognizable'] == {'no_text': 1, 'unsupported': 0, 'recognition_off': 0}
    assert block['done']['described'] == 1 and block['done']['stored'] == row['files']['stored_files'] == 7
    assert block['health'] == [] and block['as_of'] is not None
    with s.pool.connection() as c:
        oldest = c.execute('SELECT updated_at FROM attachment_enrichment WHERE attachment=%s',
                           (rows['voice'],)).fetchone()['updated_at']
    assert block['since'] == oldest
    policy = block['policy']
    assert policy['files_auto_days'] == 7 and policy['messages_since'] is None
    assert policy['messages_source'] == 'provider_history' and policy['files_other'] == 'on_request'
    assert policy['recognition'] == ['audio', 'document', 'image']
    assert policy['provider_media_retention_days'] is None
    # Everything due is done: the verdict turns, the on-request files stay listed apart.
    with s.pool.connection() as c:
        c.execute("UPDATE attachment_enrichment SET state='ready' WHERE attachment=ANY(%s)",
                  ([rows['image'], rows['voice'], rows['document']],))
        c.execute("UPDATE attachment_text SET state='ready' WHERE attachment=%s", (rows['to_index'],))
        c.execute("UPDATE media_jobs SET state='superseded' WHERE id=%s", (rows['eligible_job'],))
    block = status(s)[0]['coverage']
    assert block['state'] == 'done' and block['since'] is None
    assert block['available_on_request']['total'] == 4


# spec: ANYM-812
def test_an_unpublished_window_or_an_expired_lease_reads_unknown(cov):
    ar, s, _ = cov
    profiles(s)
    stored(ar, s, 'image/jpeg')
    assert status(s)[0]['coverage']['state'] == 'unknown'
    publish(ar)
    assert status(s)[0]['coverage']['state'] == 'behind'
    with s.pool.connection() as c:
        c.execute("UPDATE collector_leases SET expires_at=clock_timestamp()-interval '1 second' WHERE account=%s",
                  (ACCOUNT,))
    assert status(s)[0]['coverage']['state'] == 'unknown'


# spec: ANYM-812
def test_a_kind_without_a_configured_profile_is_recognition_off_and_a_stopped_worker_still_owes_its_files(cov):
    ar, s, _ = cov
    publish(ar)
    profiles(s, ('image',))
    stored(ar, s, 'audio/ogg')
    stored(ar, s, 'image/jpeg')
    block = status(s)[0]['coverage']
    assert block['not_recognizable']['recognition_off'] == 1
    assert block['due']['to_recognize']['total'] == 1 and block['policy']['recognition'] == ['image']
    # A clean stop (enabled=false) is not recognition switched off: the image stays due.
    profiles(s, ('image',), enabled=False)
    block = status(s)[0]['coverage']
    assert block['state'] == 'behind' and block['due']['to_recognize']['image'] == 1
    # A profile row older than the no-worker bound is a decommissioned kind.
    days = coverage.CONFIGURED_DAYS
    assert days * 86400 == NO_WORKER_MAX_AGE_S
    profiles(s, ('image',), enabled=False, observed=f'{days + 1} days')
    block = status(s)[0]['coverage']
    assert block['not_recognizable']['recognition_off'] == 2 and block['state'] == 'done'


# spec: ANYM-812
def test_the_files_histogram_keeps_each_row_once_while_due_work_is_a_separate_backlog(cov):
    ar, s, _ = cov
    profiles(s)
    publish(ar)
    stored(ar, s, 'image/jpeg', enrichment='leased')
    stored(ar, s, 'image/jpeg', enrichment='failed', attempts=3, error='model_timeout')
    stored(ar, s, 'image/jpeg', enrichment='failed', attempts=1, error='model_timeout')
    stored(ar, s, 'image/jpeg', enrichment='failed', attempts=1, error='original_size_limit')
    stored(ar, s, 'image/jpeg', enrichment='unsupported')
    stored(ar, s, 'image/jpeg')
    with s.pool.connection() as c:
        # A reached daily cap delays the claim; the row is still due.
        c.execute('INSERT INTO enrichment_budget(day,attempts) VALUES(current_date,0) ON CONFLICT DO NOTHING')
        c.execute('UPDATE enrichment_budget SET attempts=100000 WHERE day=current_date')
    row, _ = status(s)
    files, block = row['files'], row['coverage']
    assert sum(files['enrichment'].values()) == files['stored_files'] == 6
    assert sum(files['extraction'].values()) == 6
    assert {k: v for k, v in files['enrichment'].items() if v} == {'queued': 1, 'leased': 1, 'failed': 3,
                                                                  'unsupported': 1}
    # Due: the queued row, the active lease and the retryable failure; two failures are final.
    assert block['due']['to_recognize']['image'] == 3 and block['due']['failed']['recognize'] == 2
    assert block['not_recognizable']['unsupported'] == 1
    with s.pool.connection() as c:
        c.execute('DELETE FROM enrichment_budget WHERE day=current_date')


# spec: ANYM-812
def test_a_policy_exclusion_never_hides_a_failure_lease_or_ready_row_in_the_histogram(cov):
    ar, s, _ = cov
    profiles(s)
    publish(ar)
    ar.ingest(event(chat='200', provider_id='cov-group-seed'))
    group(s)
    failed = stored(ar, s, 'image/jpeg', chat='200', enrichment='failed', attempts=1, error='model_timeout')
    leased = stored(ar, s, 'image/jpeg', enrichment='leased')
    evict(s, leased)
    stored(ar, s, 'image/jpeg', chat='200')
    row = status(s)[0]
    files, block = row['files'], row['coverage']
    assert {k: v for k, v in files['enrichment'].items() if v} == {'failed': 1, 'leased': 1, 'available_on_request': 1}
    # Coverage still files the retryable failure of the group chat under on request, and the lease under due.
    assert block['available_on_request']['stored_not_recognized'] == 2
    assert block['due']['to_recognize']['image'] == 1
    assert failed


# spec: ANYM-812
def test_a_leased_download_keeps_the_account_behind_with_its_waiting_time(cov):
    ar, s, _ = cov
    profiles(s)
    publish(ar)
    job = message(ar, days=1)[0]
    with s.pool.connection() as c:
        c.execute('''UPDATE media_jobs SET state='leased',lease_owner='coverage-owner',
            lease_until=clock_timestamp()+interval '5 minutes' WHERE id=%s''', (job,))
        created = c.execute('SELECT created_at FROM media_jobs WHERE id=%s', (job,)).fetchone()['created_at']
    block = status(s)[0]['coverage']
    assert block['state'] == 'behind' and block['due']['to_download'] == 1 and block['since'] == created


# ANYM-917: the three statements the job pass replaced, verbatim from 2f993334 (account key, scope on m), as the oracle.
OLD_DOWNLOADS = '''SELECT account,state,error_code,count(*) AS count FROM (SELECT m.account AS account,
        CASE WHEN a.id IS NOT NULL THEN 'ready' WHEN j.state='ready' THEN 'unavailable' ELSE j.state END AS state,
        CASE WHEN a.id IS NULL AND j.state IN ('queued','leased','failed') THEN j.error_code END AS error_code
    FROM media_jobs j JOIN messages m ON m.id=j.message AND m.account=j.account
    LEFT JOIN attachments a ON a.id=j.id AND a.message=j.message AND a.active
    WHERE NOT m.deleted AND m.account=%(account)s UNION ALL SELECT m.account,'ready',NULL
    FROM attachments a JOIN messages m ON m.id=a.message WHERE a.active AND NOT m.deleted
    AND NOT EXISTS(SELECT FROM media_jobs j WHERE j.id=a.id) AND m.account=%(account)s) occurrence
    GROUP BY account,state,error_code'''
OLD_ELIGIBILITY = '''SELECT m.account,el.claim AS eligibility,j.error_code,j.state,count(*) AS count,
        count(*) FILTER (WHERE m.sent_at<clock_timestamp()-make_interval(days=>30)) AS old,
        min(j.created_at) AS since
    FROM media_jobs j JOIN messages m ON m.id=j.message AND m.account=j.account
    JOIN chats ch ON ch.id=m.chat AND ch.account=m.account {join}
    LEFT JOIN attachments a ON a.id=j.id AND a.message=j.message AND a.active
    WHERE j.state IN ('queued','leased') AND a.id IS NULL AND NOT m.deleted AND m.account=%(account)s
    GROUP BY 1,2,3,4'''
# One generated job: state, its original (none, active, inactive, or active under another message), the message
# deleted, the chat, the error code and the age in days; plus jobless originals.
PB_JOB = st.tuples(st.sampled_from(('queued', 'leased', 'ready', 'failed', 'superseded')),
                   st.sampled_from(('none', 'active', 'inactive', 'elsewhere')), st.booleans(),
                   st.sampled_from(('100', '200')), st.sampled_from((None, 'media_timeout', 'provider_refused')),
                   st.sampled_from((0, 3, 40)))


def pb_seed(s, jobs, jobless):
    with s.pool.connection() as c:
        for provider_chat in ('100', '200'):
            c.execute('''INSERT INTO chats(id,account,title,provider_chat) VALUES(%s,%s,'Fixture room',%s)
                ON CONFLICT DO NOTHING''', (stable_id('chat', ACCOUNT, provider_chat), ACCOUNT, provider_chat))
        c.execute("DELETE FROM attachments WHERE id LIKE 'pb-%'")
        c.execute("DELETE FROM media_jobs WHERE id LIKE 'pb-%'")
        c.execute("DELETE FROM messages WHERE id LIKE 'pb-%'")
        rows = [(f'pb-m{n}', chat, deleted, days) for n, (_, _, deleted, chat, _, days) in enumerate(jobs)]
        rows += [(f'pb-o{n}', '100', False, 0) for n in range(jobless)]
        for mid, chat, deleted, days in rows:
            c.execute('''INSERT INTO messages(id,account,chat,provider_id,sender,body,sent_at,deleted)
                VALUES(%s,%s,%s,%s,'42','',clock_timestamp()-make_interval(days=>%s),%s)''',
                (mid, ACCOUNT, stable_id('chat', ACCOUNT, chat), mid, days, deleted))
        for n, (state, original, _, _, code, _) in enumerate(jobs):
            c.execute('''INSERT INTO media_jobs(id,account,message,descriptor,state,error_code,lease_owner,lease_until)
                VALUES(%s,%s,%s,'{}',%s,%s,%s,%s)''', (f'pb-j{n}', ACCOUNT, f'pb-m{n}', state, code,
                'pb' if state == 'leased' else None,
                datetime.now(timezone.utc) + timedelta(minutes=5) if state == 'leased' else None))
            if original != 'none':
                message_id = 'pb-o0' if original == 'elsewhere' and jobless else f'pb-m{n}'
                c.execute('''INSERT INTO attachments(id,message,digest,filename,mime,bytes,active)
                    VALUES(%s,%s,%s,'pb.bin','image/jpeg',4,%s)''',
                    (f'pb-j{n}', message_id, hashlib.sha256(f'pb-j{n}'.encode()).hexdigest(), original != 'inactive'))
        for n in range(jobless):
            c.execute('''INSERT INTO attachments(id,message,digest,filename,mime,bytes)
                VALUES(%s,%s,%s,'pb.bin','image/jpeg',4)''',
                (f'pb-a{n}', f'pb-o{n}', hashlib.sha256(f'pb-a{n}'.encode()).hexdigest()))


def pb_oracle(c):
    """What 2f993334's statements gave: download counts, error codes and states, and the queued claims."""
    from messaging_service.media_policy import ELIGIBILITY_JOIN
    downloads, errors, states = {}, {}, {}
    for row in c.execute(OLD_DOWNLOADS, {'account': ACCOUNT}):
        downloads[row['state']] = downloads.get(row['state'], 0) + row['count']
        if row['error_code'] is not None:
            errors[row['error_code']] = errors.get(row['error_code'], 0) + row['count']
            states.setdefault(row['error_code'], {})[row['state']] = row['count']
    claims = sorted((r['eligibility'], r['error_code'] or '', r['state'], r['count'], r['old'], r['since'])
                    for r in c.execute(OLD_ELIGIBILITY.replace('{join}', ELIGIBILITY_JOIN), {'account': ACCOUNT}))
    return downloads, errors, states, claims


# spec: ANYM-917
@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow])
@given(st.lists(PB_JOB, max_size=12), st.integers(0, 3))
def test_the_one_job_pass_gives_the_download_counts_errors_and_claims_of_the_three_statements_it_replaced(
        cov, jobs, jobless):
    from messaging_service import sync_status
    ar, s, _ = cov
    if not getattr(s, 'pb_ready', False):
        publish(ar)
        pb_seed(s, [], 0)
        group(s)
        s.pb_ready = True
    pb_seed(s, jobs, jobless)
    with s.pool.connection() as c:
        downloads, errors, states, claims = pb_oracle(c)
        found = {}
        new_downloads, files = sync_status._files(c, {'accounts': [ACCOUNT], 'chat_ids': None}, claims=found)
    item = files.get(ACCOUNT) or sync_status.empty_files()
    assert new_downloads.get(ACCOUNT, {}) == downloads
    assert item.get('download_errors', {}) == errors and item.get('download_error_states', {}) == states
    assert sorted((r['eligibility'], r['error_code'] or '', r['state'], r['count'], r['old'], r['since'])
                  for r in found.get(ACCOUNT, [])) == claims


def model_profile(tmp_path, kind):
    key = tmp_path / 'model-key'
    key.write_text('synthetic-key')
    key.chmod(0o600)
    return validate_profile({'provider': 'openai', 'model': 'fixture-model', 'allow_cloud': True,
                             'api_key_file': str(key)}, kind)


def due_ids(s, stage):
    """The rows the coverage expression calls due, read the way sync status reads them."""
    with s.pool.connection() as c:
        withheld = recognition_withheld(c)
        bucket = coverage.recognition_bucket() if stage == 'recognition' else coverage.extraction_bucket()
        due = coverage.RECOGNITION_DUE if stage == 'recognition' else coverage.EXTRACTION_DUE
        return {r['id'] for r in c.execute('WITH ' + coverage.policy_sets(withheld) + ''' SELECT a.id,''' + bucket + ''' AS bucket
            FROM attachments a JOIN messages m ON m.id=a.message
            LEFT JOIN attachment_text f ON f.attachment=a.id AND f.source_digest=a.digest
                AND f.source_revision=m.revision AND f.source_filename=a.filename
            LEFT JOIN attachment_enrichment e ON e.attachment=a.id AND e.source_digest=a.digest
                AND e.source_revision=m.revision AND e.state<>'superseded' ''' + coverage.POLICY_JOINS + '''
            WHERE a.active AND NOT m.deleted AND m.account=%s''', (ACCOUNT,)) if r['bucket'] in due}


# spec: ANYM-812
def test_with_runtime_filters_lifted_the_claims_take_exactly_the_due_rows(cov, tmp_path):
    ar, s, _ = cov
    publish(ar)
    ar.ingest(event(chat='200', provider_id='cov-group-seed'))
    group(s)
    stored(ar, s, 'image/jpeg')
    stored(ar, s, 'audio/ogg', text='unsupported')
    stored(ar, s, 'application/pdf', content='Счёт на оплату')
    stored(ar, s, 'application/pdf', text='unsupported')
    stored(ar, s, 'image/jpeg', chat='200')
    requested = stored(ar, s, 'image/jpeg', chat='200')
    with s.pool.connection() as c:
        # An agent asked for this group file (ANYM-805): it is due, not withheld.
        c.execute("UPDATE media_jobs SET request_key_digest='synthetic-request' WHERE id=%s", (requested,))
    evict(s, stored(ar, s, 'image/png'))
    tried = [stored(ar, s, 'image/jpeg', enrichment='failed', attempts=1, error='model_timeout'),
             stored(ar, s, 'image/jpeg', enrichment='failed', attempts=3, error='model_timeout'),
             stored(ar, s, 'image/jpeg', enrichment='failed', attempts=1, error='original_size_limit'),
             stored(ar, s, 'image/jpeg', enrichment='unsupported')]
    configured = {kind: model_profile(tmp_path, kind) for kind in ('audio', 'image', 'document')}
    with s.pool.connection() as c:
        # Tried under the worker's current profile: a changed profile retries them, which the card leaves to the
        # worker (no bucket depends on the profile's identity).
        c.execute("UPDATE attachment_enrichment SET kind='image',profile_hash=%s WHERE attachment=ANY(%s)",
                  (profile_hash(configured['image']), tried))
    stored(ar, s, 'text/plain', text='queued', enrichment='ready')
    stored(ar, s, 'text/plain', text='queued', enrichment='ready', chat='200')
    evict(s, stored(ar, s, 'text/plain', text='queued', enrichment='ready'))
    stored(ar, s, 'text/plain', text='failed', enrichment='ready')
    worker = EnrichmentWorker(s.pool.conninfo, s.files, {'accounts': [ACCOUNT], 'max_jobs_per_day': 1000,
        'profiles': configured},
        lock_directory=str(tmp_path))
    worker.publish_profiles()
    with s.pool.connection() as c:
        # Runtime filters lifted: no daily cap reached (budgets are per day, not per test database).
        c.execute('DELETE FROM enrichment_budget WHERE day=current_date')
        c.execute('DELETE FROM processing_budget WHERE day=current_date')
    expected = due_ids(s, 'recognition')
    assert len(expected) == 5 and requested in expected
    claimed = set()
    for _ in range(20):
        item = worker.claim()
        if item is None:
            break
        claimed.add(item[0]['attachment'])
    assert claimed == expected
    indexer = FileIndexer(s.pool.conninfo, s.files, lock_directory=str(tmp_path))
    expected = due_ids(s, 'extraction')
    assert len(expected) == 1
    claimed = set()
    for _ in range(20):
        item = indexer.claim()
        if item is None:
            break
        if item['account'] == ACCOUNT:  # the indexer serves every account; the seeded demo rows are not ours
            claimed.add(item['attachment'])
        if item.get('_resource_lease'):
            item['_resource_lease'].close()
    assert claimed == expected


# spec: ANYM-812
def test_an_old_whatsapp_file_not_downloaded_is_likely_expired_not_requestable(cov):
    ar, s, _ = cov
    ar.register(WA, 'whatsapp', 'Synthetic WhatsApp', include_chats=['900@lid'])
    publish(ar, WA, days=7, chats=(('900@lid', 'user'),))
    message(ar, account=WA, chat='900@lid', platform='whatsapp', days=40)
    message(ar, account=WA, chat='900@lid', platform='whatsapp', days=10)
    block = status(s, WA)[0]['coverage']
    assert block['policy']['provider_media_retention_days'] == 30
    assert block['policy']['messages_source'] == 'phone_pairing_batch_and_live'
    assert block['available_on_request']['not_downloaded'] == {'outside_prefetch_window': 2}
    assert block['available_on_request']['likely_expired'] == 1
    assert block['available_on_request']['total'] == 1


# spec: ANYM-812
def test_compact_status_shows_the_verdict_and_one_on_request_total(cov):
    ar, s, _ = cov
    profiles(s)
    mixed(ar, s)
    _, result = status(s)
    compact = render('get_sync_status', result, 'compact')
    block = next(row for row in compact['sources'] if row['account'] == ACCOUNT)['coverage']
    full = status(s)[0]['coverage']
    assert block == {'state': 'behind', 'since': full['since'], 'available_on_request': 4,
                     'due': {'to_download': 1, 'to_index': 1, 'to_recognize': 3}}
    # A done account names its on-request total; an unknown one stays out of the compact budget.
    assert coverage.compact({**full, 'state': 'done'}) == {'state': 'done', 'available_on_request': 4}
    assert coverage.compact({**full, 'state': 'unknown'}) is None
    json.dumps(compact, default=str)


# spec: ANYM-812
def test_a_chat_scoped_key_gets_no_coverage_block_and_no_file_policy(cov):
    ar, s, key = cov
    profiles(s)
    publish(ar)
    stored(ar, s, 'image/jpeg')
    assert s.capabilities(key, sections=['coverage'])['file_policy'][ACCOUNT]['status_call'] == 'get_sync_status'
    chat = stable_id('chat', ACCOUNT, '100')
    scoped = s.issue_key('coverage-chat-812', [ACCOUNT])
    s.set_access('coverage-chat-812', accounts=[ACCOUNT], chats=[chat])
    row = next(r for r in s.get_sync_status(scoped, refresh=True)['sources'] if r['account'] == ACCOUNT)
    assert 'coverage' not in row
    assert 'file_policy' not in s.capabilities(scoped, sections=['coverage'])


# spec: ANYM-812
def test_capabilities_name_each_accounts_file_policy_from_the_published_window_only(cov):
    ar, s, key = cov
    profiles(s, ('audio',))
    since = datetime(2026, 7, 12, tzinfo=timezone.utc)
    publish(ar, days=7, since=since)
    result = s.capabilities(key, sections=['coverage'])
    policy = result['file_policy'][ACCOUNT]
    assert policy['published'] is True and policy['files_auto_days'] == 7
    assert datetime.fromisoformat(policy['messages_since']) == since and policy['recognition'] == ['audio']
    assert policy['files_request_call'] == 'request_file_download'
    assert policy['older_messages_call'] == 'request_chat_history'
    assert 'coverage' in s.capabilities(key, detail='summary')['sections']
    assert 'file_policy' in CAPABILITY_SECTIONS['coverage']


# spec: ANYM-812
def test_the_tool_description_says_on_request_files_are_not_waiting_work_in_every_copy():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    catalog = json.loads((root / 'services/gateway/src/agent_gateway/catalog.json').read_text())
    contracts = json.loads((root / 'tests/platform/fixtures/messaging-contracts.json').read_text())
    for tool in (next(t for t in catalog if t.get('operation') == 'get_sync_status'),
                 next(t for t in contracts['tools'] if t['name'] == 'get_sync_status')):
        second = tool['description'].splitlines()[1]
        assert second.startswith('Files: available_on_request is not work waiting')


BULK = 70000


def grow(s):
    """BULK stored originals, half in the group chat, each with its media job; triggers queue their rows."""
    with s.pool.connection() as c:
        c.execute("SET LOCAL statement_timeout='600s'")
        # Migration 068 indexes (digest, bytes). Prefer index access only during setup.
        c.execute("SET LOCAL enable_seqscan=off")
        for provider_chat in ('100', '200'):
            c.execute('''INSERT INTO chats(id,account,title,provider_chat) VALUES(%s,%s,'Fixture room',%s)
                ON CONFLICT DO NOTHING''', (stable_id('chat', ACCOUNT, provider_chat), ACCOUNT, provider_chat))
        c.execute('''INSERT INTO messages(id,account,chat,provider_id,sender,body,sent_at)
            SELECT 'bulk-msg-'||n,%s,CASE WHEN n%%2=0 THEN %s ELSE %s END,'bulk-'||n,'42','',
                clock_timestamp()-(n%%400)*interval '1 day'
            FROM generate_series(1,%s) n''',
            (ACCOUNT, stable_id('chat', ACCOUNT, '100'), stable_id('chat', ACCOUNT, '200'), BULK))
        c.execute('''INSERT INTO media_jobs(id,account,message,descriptor,state)
            SELECT 'bulk-att-'||n,%s,'bulk-msg-'||n,jsonb_build_object('provider_id','bulk-'||n),'ready'
            FROM generate_series(1,%s) n''', (ACCOUNT, BULK))
        # With a one-row estimate, invalidate_understanding_detail can scan attachment_message
        # and filter all 70k rows by id on every call. Give the trigger a populated sample
        # before planning the remaining inserts. Both batches run all the usual triggers.
        sample = 512
        for first, last in ((1, sample), (sample + 1, BULK)):
            if first > 1:
                c.execute('ANALYZE attachments')
            c.execute('''INSERT INTO attachments(id,message,digest,filename,mime,bytes)
                SELECT 'bulk-att-'||n,'bulk-msg-'||n,md5(n::text)||md5('x'||n),'bulk-'||n||'.bin',
                    (ARRAY['image/jpeg','audio/ogg','application/pdf'])[1+n%%3],4
                FROM generate_series(%s::integer,%s::integer) n''', (first, last))
        for table in ('messages', 'media_jobs', 'attachments', 'attachment_text', 'attachment_enrichment',
                      'attachment_residency', 'processing_profiles', 'chats', 'collector_chats'):
            c.execute('ANALYZE ' + table)


def scans(plan, relation):
    """(node type, actual rows x loops) of every node on `relation` in the plan."""
    found = []

    def visit(node):
        if node.get('Relation Name') == relation:
            found.append((node['Node Type'], node.get('Actual Rows', 0) * node.get('Actual Loops', 1)))
        for child in node.get('Plans', []):
            visit(child)
    visit(plan)
    return found


# spec: ANYM-812
def test_the_coverage_counts_add_no_scan_and_no_per_row_sequential_subquery(cov):
    from test_media_claim_performance import explained, outline
    ar, s, _ = cov
    profiles(s)
    publish(ar)
    group(s)
    grow(s)
    plans = []
    with explained(ar, plans):
        with s.pool.connection() as c:
            # This test measures plan shape, not speed: a loaded CI runner may need more than the serving timeout.
            c.execute("SET LOCAL statement_timeout='120s'")
            result = get_sync_status(c, {'accounts': [ACCOUNT], 'chat_ids': None})
        row = next(r for r in result['sources'] if r['account'] == ACCOUNT)
    assert row['coverage']['done']['stored'] == BULK
    # The group's files wait for a request (ANYM-805); so do the other chat's images older than 7 days (ANYM-887).
    old_images = sum(1 for n in range(1, BULK + 1) if n % 2 == 0 and n % 3 == 0 and n % 400 >= 7)
    assert row['coverage']['available_on_request']['stored_not_recognized'] == BULK // 2 + old_images
    full = 0
    for query, plan in plans:
        def visit(node, inside=False):
            # A correlated predicate may probe an index per row; it must never scan a table per row.
            # A set computed once may scan per chat (ON_REQUEST_CHATS's subscription check); never per file row.
            assert not (inside and 'Seq Scan' in node['Node Type'] and node.get('Actual Loops', 1) > BULK // 100), \
                outline(plan)
            for child in node.get('Plans', []):
                visit(child, inside or child.get('Parent Relationship') == 'SubPlan')
        visit(plan)
        if any(rows >= BULK for _, rows in scans(plan, 'attachments')):
            full += 1
    # _files reads attachments in its download pass and its grouped file pass; coverage adds no third.
    assert full <= 2, [query[:120] for query, _ in plans]


# spec: ANYM-917
def test_the_job_pass_joins_messages_only_to_the_jobs_still_without_their_original(cov):
    from test_media_claim_performance import explained, outline
    ar, s, _ = cov
    profiles(s)
    publish(ar)
    group(s)
    grow(s)
    with s.pool.connection() as c:  # a third more jobs, none stored yet: about 23k unstored jobs to classify
        c.execute("SET LOCAL statement_timeout='600s'")
        c.execute('''INSERT INTO media_jobs(id,account,message,descriptor,state)
            SELECT 'bulk-wait-'||n,%s,'bulk-msg-'||n,'{}',CASE WHEN n%%2=0 THEN 'queued' ELSE 'failed' END
            FROM generate_series(1,%s,3) n''', (ACCOUNT, BULK))
        c.execute('ANALYZE media_jobs')
    plans = []
    with explained(ar, plans):
        with s.pool.connection() as c:
            c.execute("SET LOCAL statement_timeout='120s'")
            # Plan shape, not speed: a CI database's small /dev/shm cannot hold parallel hash joins of this size
            # (DiskFull on 11-09); the materialized set keeps the join order with or without workers.
            c.execute('SET LOCAL max_parallel_workers_per_gather=0')
            get_sync_status(c, {'accounts': [ACCOUNT], 'chat_ids': None})
    passes = [plan for query, plan in plans if 'unstored AS MATERIALIZED' in query]
    assert len(passes) == 1
    unstored = len(range(1, BULK + 1, 3))

    def reads_messages(node):
        return node.get('Relation Name') == 'messages' or any(reads_messages(n) for n in node.get('Plans', []))

    def visit(node):
        # The stored jobs are dropped before any join with their messages: no join above the messages read carries
        # more rows than the jobs still waiting for their original (before: every job, then the anti join).
        if 'Relation Name' not in node and reads_messages(node):
            assert node.get('Actual Rows', 0) * node.get('Actual Loops', 1) <= unstored, outline(passes[0])
        for child in node.get('Plans', []):
            visit(child)
    visit(passes[0])


# spec: ANYM-917
def test_status_checks_large_collection_lists_per_chat_before_grouping_jobs(cov):
    from messaging_service.sync_status import _files
    from test_media_claim_performance import explained
    ar, s, _ = cov
    publish(ar)
    pb_seed(s, [('queued', 'none', False, chat, None, 0) for chat in ('100', '200')] * 50, 0)
    with s.pool.connection() as c:
        c.execute("""UPDATE account_policies SET discover_chats=false,
            include_chats=ARRAY(SELECT md5(n::text) FROM generate_series(1,450) n)||ARRAY['100','200'],
            exclude_chats=ARRAY['200'] WHERE account=%s""", (ACCOUNT,))
    claims, plans = {}, []
    with explained(ar, plans), s.pool.connection() as c:
        _files(c, {'accounts': [ACCOUNT, 'telegram-demo'], 'chat_ids': None}, claims=claims)
    assert {r['eligibility']: r['count'] for r in claims[ACCOUNT]} == {'eligible': 50, 'collection_excluded': 50}
    # The group key must not unpack and scan the account's arrays once per job.
    plan, = [plan for query, plan in plans if 'unstored AS MATERIALIZED' in query]
    for column in ('include_chats', 'exclude_chats'):
        assert column not in str(plan['Group Key'])
