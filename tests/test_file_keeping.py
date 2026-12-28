"""An agent keeps an important original for good, takes that off, or gives a file up; the rest leaves by itself."""
from copy import copy

import pytest

from messaging_service.store import APIError
from test_archive import archive as archive
from test_db_role_isolation import RolePool, install, remove
from test_local_retention import GIB, disk, original, retain


@pytest.fixture()
def agent(archive, monkeypatch):
    _, s, _, _ = archive
    disk(monkeypatch, free=10*GIB)

    def key(platform='telegram', **options):
        return s.issue_key('keeping-'+platform, ['retention-'+platform], permissions=['read', 'download'], key_permissions=['read', 'download'], **options)
    return s, key


def residency(s, digest):
    with s.pool.connection() as c:
        return c.execute('SELECT state,pinned FROM attachment_residency WHERE digest=%s', (digest,)).fetchone()


# spec: ANYM-1017
def test_a_kept_file_never_leaves_until_the_mark_is_taken_off(archive, agent):
    s, key = agent
    fid, blob = original(archive, 'application/pdf', text='Synthetic passport')
    token = key()
    answer = s.request_file_download(token, fid, 'keep')
    assert answer['request_status'] == 'ready' and answer['retention']['state'] == 'keep'
    assert [f['attachment_id'] for f in answer['retention']['kept_files']] == [fid]
    assert (answer['retention']['kept_bytes'], answer['retention']['limit_bytes']) == (blob.bytes, 76*GIB//10)
    assert s.get_attachment(token, fid)['kept'] is True
    with s.pool.connection() as c:
        c.execute("UPDATE attachment_residency SET last_accessed_at=clock_timestamp()-interval '400 days'")
        c.execute('DELETE FROM download_grants')  # the link of the read above would hold the file for two minutes
    assert retain(s)['evicted'] == 0 and (s.files/blob.digest).exists()

    answer = s.request_file_download(token, fid, 'normal')
    assert (answer['request_status'], answer['retention']['state'], answer['retention']['kept_files']) == ('not_requested', 'normal', [])
    assert retain(s)['evicted'] == 1
    assert 'kept' not in s.get_attachment(token, fid)


# spec: ANYM-1017
def test_an_evicted_file_is_marked_and_fetched_in_one_call(archive, agent):
    ar, s, _, _ = archive
    _, key = agent
    fid, blob = original(archive, 'audio/ogg', transcript='Synthetic words')
    assert retain(s)['evicted'] == 1
    answer = s.request_file_download(key(), fid, 'keep')
    assert answer['request_status'] == 'queued' and answer['retention']['state'] == 'keep'
    from messaging_service.blobs import BlobWriter
    job = ar.claim_media('again', account='retention-telegram')
    assert job['id'] == fid
    writer = BlobWriter(s.files, reserve_bytes=0)
    ar.finish_media(job, writer.write([b'Synthetic telegramone']), writer)
    assert dict(residency(s, blob.digest)) == {'state': 'resident', 'pinned': True}


# spec: ANYM-1017
def test_kept_files_share_a_tenth_of_the_disk_and_a_full_share_names_what_to_free(archive, agent, monkeypatch):
    s, key = agent
    first, _ = original(archive, 'application/pdf', payload=b'a'*60, text='Synthetic passport')
    second, blob = original(archive, 'application/pdf', mid='two', payload=b'b'*50, text='Synthetic contract')
    token = key()
    disk(monkeypatch, total=1000, free=500)  # room for 100 bytes
    assert s.request_file_download(token, first, 'keep')['retention']['state'] == 'keep'
    refused = s.request_file_download(token, second, 'keep')
    assert refused['request_status'] == 'not_requested' and refused['retention']['state'] == 'limit_reached'
    assert [f['attachment_id'] for f in refused['retention']['kept_files']] == [first] and refused['retention']['file_bytes'] == 50
    assert residency(s, blob.digest)['pinned'] is False
    # Marking the same file again takes no more room; freeing one makes room.
    assert s.request_file_download(token, first, 'keep')['retention']['state'] == 'keep'
    s.request_file_download(token, first, 'normal')
    assert s.request_file_download(token, second, 'keep')['retention']['state'] == 'keep'


# spec: ANYM-1017
def test_a_discarded_file_leaves_at_the_next_pass_even_with_room(archive, agent, monkeypatch):
    s, key = agent
    disk(monkeypatch, free=60*GIB)
    fid, blob = original(archive, 'image/jpeg', days=0, text='Synthetic menu')
    untouched, other = original(archive, 'image/jpeg', mid='two', days=0, text='Synthetic sign')
    assert s.request_file_download(key(), fid, 'discard')['retention']['state'] == 'discard'
    assert retain(s)['evicted'] == 1
    assert not (s.files/blob.digest).exists() and (s.files/other.digest).exists()


# spec: ANYM-1017
def test_discarding_never_loses_the_only_copy_or_an_unprocessed_file(archive, agent):
    s, key = agent
    photo, _ = original(archive, 'image/jpeg', platform='whatsapp', text='Synthetic sign')
    voice, _ = original(archive, 'audio/ogg', mid='two')
    s.request_file_download(key('whatsapp'), photo, 'discard')
    s.request_file_download(key(), voice, 'discard')
    report = retain(s)
    assert report['evicted'] == 0 and report['reasons'] == {'only_copy': 1, 'processing_pending': 1}


# spec: ANYM-1017
def test_a_key_cannot_undo_a_keep_for_a_chat_it_cannot_read(archive, agent):
    s, key = agent
    mine, blob = original(archive, 'audio/ogg', transcript='Synthetic words', payload=b'Synthetic shared')
    theirs, _ = original(archive, 'audio/ogg', platform='whatsapp', transcript='Synthetic words', payload=b'Synthetic shared')
    assert s.request_file_download(key(), mine, 'keep')['retention']['state'] == 'keep'
    for choice in ('discard', 'normal'):
        assert s.request_file_download(key('whatsapp'), theirs, choice)['retention']['state'] == 'shared'
    assert residency(s, blob.digest)['pinned'] is True and retain(s)['evicted'] == 0
    both = s.issue_key('keeping-both', ['retention-telegram', 'retention-whatsapp'], permissions=['read', 'download'], key_permissions=['read', 'download'])
    assert s.request_file_download(both, theirs, 'normal')['retention']['state'] == 'normal'
    assert residency(s, blob.digest)['pinned'] is False


# spec: ANYM-1017
def test_normal_after_discard_gives_the_file_its_full_time_again(archive, agent, monkeypatch):
    s, key = agent
    disk(monkeypatch, free=60*GIB)
    photo, blob = original(archive, 'image/jpeg', days=0, text='Synthetic sign')
    s.request_file_download(key(), photo, 'discard')
    s.request_file_download(key(), photo, 'normal')
    assert retain(s)['evicted'] == 0 and (s.files/blob.digest).exists()


# spec: ANYM-1017
def test_reading_a_discarded_file_cancels_the_discard(archive, agent):
    s, key = agent
    fid, blob = original(archive, 'application/pdf', text='Synthetic contract')
    token = key()
    s.request_file_download(token, fid, 'discard')
    assert s.get_attachment(token, fid)['status'] == 'ready'
    assert retain(s)['evicted'] == 0 and (s.files/blob.digest).exists()


# spec: ANYM-1017
def test_another_keys_file_cannot_be_marked_and_its_name_is_not_listed(archive, agent):
    s, key = agent
    fid, _ = original(archive, 'application/pdf', text='Synthetic passport')
    mine, _ = original(archive, 'application/pdf', platform='whatsapp', text='Synthetic contract')
    s.request_file_download(key(), fid, 'keep')
    stranger = key('whatsapp')
    for choice in ('keep', 'normal', 'discard'):
        with pytest.raises(APIError, match='^not_found$'):
            s.request_file_download(stranger, fid, choice)
    seen = s.request_file_download(stranger, mine, 'keep')['retention']
    assert [f['attachment_id'] for f in seen['kept_files']] == [mine] and seen['kept_count'] == 2
    with pytest.raises(APIError, match='^invalid_parameters$'):
        s.request_file_download(stranger, mine, 'forever')


# spec: ANYM-1017
def test_the_gateway_role_can_mark_and_an_older_role_file_is_named(archive, agent):
    s, key = agent
    fid, _ = original(archive, 'application/pdf', text='Synthetic passport')
    token = key()
    role = install(s, 'gateway_role.sql', 'messaging_gateway')
    try:
        gateway = copy(s)
        gateway.pool = RolePool(s, role)
        assert gateway.request_file_download(token, fid, 'keep')['retention']['state'] == 'keep'
        with s.pool.connection() as c:
            c.execute('REVOKE UPDATE(pinned) ON attachment_residency FROM '+role)
        answer = gateway.request_file_download(token, fid, 'normal')
        assert answer['retention'] == {'state': 'unavailable'}
        assert gateway.request_file_download(token, fid)['request_status'] == 'ready'
    finally:
        remove(s, role)


# spec: ANYM-1017
def test_a_file_not_downloaded_yet_says_to_repeat_the_mark(archive, agent):
    ar, s, _, _ = archive
    _, key = agent
    from test_archive import event
    ar.register('retention-telegram', 'telegram', 'Synthetic telegram', include_chats=['100'])
    ar.ingest(event(account='retention-telegram', provider_id='new', media=[{'provider_id': 'asset-new', 'filename': 'synthetic', 'mime': 'application/pdf', 'bytes': 9}]))
    with s.pool.connection() as c:
        fid = c.execute("SELECT id FROM media_jobs WHERE account='retention-telegram'").fetchone()['id']
    answer = s.request_file_download(key(), fid, 'keep')
    assert answer['request_status'] == 'queued' and answer['retention'] == {'state': 'after_download'}


# spec: ANYM-1017
def test_a_whatsapp_voice_note_stays_playable_while_there_is_room(archive, agent, monkeypatch):
    s, _ = agent
    disk(monkeypatch, free=60*GIB)
    _, blob = original(archive, 'audio/ogg', platform='whatsapp', days=90, transcript='Synthetic words')
    assert retain(s)['reasons'] == {'space_available': 1} and (s.files/blob.digest).exists()
    disk(monkeypatch, free=5*GIB)
    assert retain(s)['evicted'] == 1


# spec: ANYM-1017
def test_the_python_client_and_both_transports_carry_the_choice():
    import httpx
    from anymsg import Client
    from starlette.testclient import TestClient
    from messaging_service.app import create_app
    from test_media_request_surface import Store, rpc

    class Keeping(Store):
        def request_file_download(self, token, attachment_id, retention=None):
            self.calls.append(retention)
            return {'attachment_id': attachment_id}
    store = Keeping()
    with TestClient(create_app(store, ['testserver'])) as client:
        args = {'attachment_id': 'file_synthetic', 'retention': 'keep'}
        assert client.post('/v1/request_file_download', json=args, headers={'Authorization': 'Bearer synthetic-token'}).status_code == 200
        assert 'result' in rpc(client, 'request_file_download', args).json()
        assert client.post('/v1/request_file_download', json={**args, 'retention': 'forever'},
            headers={'Authorization': 'Bearer synthetic-token'}).status_code == 400
    assert store.calls == ['keep', 'keep']
    seen = []
    with Client('https://archive.example', 'synthetic-token', transport=httpx.MockTransport(
            lambda request: seen.append(request.content) or httpx.Response(200, json={}))) as client:
        client.request_file_download(attachment_id='file_synthetic', retention='discard')
        with pytest.raises(ValueError):
            client.request_file_download(attachment_id='file_synthetic', retention='forever')
    assert seen == [b'{"attachment_id":"file_synthetic","retention":"discard"}']


# spec: ANYM-1017
def test_the_role_grants_for_keeping_files_are_appended_so_a_deploy_applies_them_itself():
    # A grant put in the middle of a role file reads `manual` and stops autodeploy (2026-12-28).
    from pathlib import Path
    import messaging_service
    from messaging_service.migration_rollout import role_class
    source = Path(messaging_service.__file__).parent
    for name, marker in [('gateway_role.sql', '-- ANYM-1017:'), ('file_lifecycle_role.sql', '-- Local retention (local_retention.py)')]:
        text = (source/name).read_text()
        base, grant = text[:text.index(marker)], text[text.index(marker):]
        assert 'GRANT ' in grant and role_class(base, base+grant, {}) == 'additive', name
