"""Synthetic voice-note publication and exact transcript subscription evidence."""
import json

from messaging_service import processing_events
from test_enrichment import add_audio
from test_processing_events import processing_rows, worker


# spec: ANYM-1007
def test_retained_audio_proves_only_its_own_published_version(seeded, tmp_path):
    store, _, _ = seeded
    add_audio(store)
    enricher = worker(store, tmp_path)
    assert enricher.once()
    [event] = processing_rows(store, 'enrich-audio')
    assert event['kind'] == 'file.transcript.ready'
    expected = event['snapshot']['processing']['artifact_version']
    with store.pool.connection() as c:
        result = c.execute("""SELECT attachment,source_revision,profile_hash,title,summary,
            text_content,metadata,truncated FROM attachment_enrichment WHERE attachment='enrich-audio'""").fetchone()
    transcript = result['text_content']
    assert transcript and transcript not in json.dumps(event, default=str, ensure_ascii=False)
    assert processing_events.verified_transcript(result, expected) == transcript
    for changed in ({'attachment': 'another-occurrence'}, {'source_revision': 2 + result['source_revision']},
                    {'profile_hash': 'different-profile'}, {'text_content': 'replacement'},
                    {'metadata': {}}, {'truncated': not result['truncated']}, {'title': 'other title'}):
        assert processing_events.verified_transcript({**result, **changed}, expected) is None


# spec: ANYM-1007
def test_scoped_reader_requires_a_current_readable_subscription_and_attachment(seeded, tmp_path):
    from messaging_service import subscription_transcripts
    from test_event_delivery import identity
    store, _, _ = seeded
    sub = store.create_subscription(identity(store), ['telegram-demo-chat'], kinds=['file.transcript.ready'],
                                    text_predicate={'words': ['synthetic']})
    add_audio(store)
    assert worker(store, tmp_path).once()
    [event] = processing_rows(store, 'enrich-audio')
    with store.pool.connection() as c:
        def read():
            return c.execute('SELECT * FROM public.subscription_transcript_candidate(%s,%s)',
                             (sub['subscription_id'], event['id'])).fetchone()
        text = processing_events.verified_transcript(read(), event['snapshot']['processing']['artifact_version'])
        assert text and subscription_transcripts.matching_ids(c, sub['subscription_id'], [event['id']],
            lambda candidate: candidate == text) == {event['id']}
        with c.transaction(force_rollback=True):
            c.execute("UPDATE attachments SET active=false WHERE id='enrich-audio'")
            assert read() is None
        with c.transaction(force_rollback=True):
            c.execute("UPDATE messages SET revision=revision+1 WHERE id='demo-tg-2'")
            assert read() is None
        c.execute("UPDATE principals SET chat_ids='{}' WHERE id='event-reader'")
        assert read() is None
        c.execute("UPDATE principals SET chat_ids=NULL WHERE id='event-reader'")
        c.execute("UPDATE api_keys SET revoked=true WHERE principal='event-reader'")
        assert read() is None


# spec: ANYM-1007
def test_only_the_exact_spoken_match_reaches_the_subscription_and_webhook(seeded, tmp_path):
    from copy import copy

    from messaging_service.event_delivery import dispatch_hints
    from messaging_service.subscriptions import match_subscriptions
    from test_db_role_isolation import RolePool, install, refused, remove
    from test_event_delivery import call, identity, receiver
    from test_subscription_text_predicate import create_via_mcp

    store, _, _ = seeded
    token = identity(store)
    definition = create_via_mcp(store, token, {'chat_ids': ['telegram-demo-chat'], 'direction': 'both',
        'origins': ['fixture', 'reconcile', 'live'], 'kinds': ['file.transcript.ready'],
        'text_predicate': {'words': ['apricot']}})
    assert definition['kinds'] == ['file.transcript.ready']
    sid = definition['subscription_id']
    rid, _ = receiver(store, token, tmp_path)
    call(store, token, 'configure_subscription_delivery', sid, 1, rid)

    add_audio(store)
    enricher = worker(store, tmp_path)
    def publish(text, caption):
        with store.pool.connection() as c:
            c.execute("UPDATE messages SET body=%s WHERE id='demo-tg-2'", (caption,))
            c.execute("""UPDATE attachment_enrichment SET state='queued',next_due=now()
                WHERE attachment='enrich-audio'""")
        job, _ = enricher.claim()
        assert enricher.finish(job, {'text': text})
        return processing_rows(store, 'enrich-audio')[-1]

    role = install(store, 'subscription_role.sql', 'messaging_subscriptions')
    try:
        restricted = copy(store)
        restricted.pool = RolePool(store, role)
        refused(store, role, 'SELECT text_content FROM attachment_enrichment')
        publish('ordinary recording', 'apricot in caption only')
        match_subscriptions(restricted)
        assert store.get_subscription_events(token, sid)['items'] == []
        with store.pool.connection() as c:
            assert not c.execute("SELECT FROM subscription_outbox WHERE subscription=%s AND kind='events'", (sid,)).fetchone()
        stale = publish('another unrelated recording', 'no keyword')
        current = publish('PRIVATE spoke about an APRICOT today', 'no keyword')
        assert stale['snapshot']['processing']['artifact_version'] != current['snapshot']['processing']['artifact_version']
        match_subscriptions(restricted)
        [item] = store.get_subscription_events(token, sid)['items']
        assert item['event_id'] == current['id'] and item['kind'] == 'file.transcript.ready'
        assert item['processing'] == current['snapshot']['processing']
        assert 'PRIVATE' not in json.dumps(item) and 'body' not in item

        received = []
        def receive(endpoint, body, headers, **kwargs):
            received.append(json.loads(body))
            return 204
        assert dispatch_hints(store, transport=receive, resolver=lambda *a, **k: ['93.184.216.34'])['delivered'] == 1
        [hint] = received
        assert hint['subscription_id'] == sid
        assert 'apricot' not in json.dumps(hint).lower() and 'PRIVATE' not in json.dumps(hint)
    finally:
        remove(store, role)


# spec: ANYM-1007
def test_mixed_dynamic_selector_keeps_snapshot_bodies_and_rechecks_transcript_scope(seeded, tmp_path):
    from messaging_service.subscriptions import match_subscriptions
    from test_event_delivery import identity
    from test_subscription_text_predicate import publish

    store, _, _ = seeded
    token = identity(store)
    store.set_dynamic_subscriptions(True)
    try:
        sub = store.create_subscription(token, sources={'all_visible_chats': True},
            kinds=['message.created', 'file.transcript.ready'], origins=['fixture', 'live', 'reconcile'],
            direction='both', text_predicate={'substrings': ['договор']})
        sid = sub['subscription_id']
        expected = publish(store, 'demo-tg-1', 'договор в сообщении', 'incoming')
        add_audio(store)
        assert worker(store, tmp_path).once()
        [ready] = processing_rows(store, 'enrich-audio')
        with store.pool.connection() as c:
            # The previous text matcher only removes 'text:'. It must never treat a transcript as a body.
            kinds = c.execute('SELECT selector FROM subscriptions WHERE id=%s', (sid,)).fetchone()['selector']['kinds']
            assert 'file.transcript.ready' not in [kind.removeprefix('text:') for kind in kinds]
            # Excluding the chat prevents even the internal candidate read.
            c.execute("""UPDATE subscriptions SET selector=jsonb_set(selector,'{sources,exclude_chats}',
                '[{"account":"telegram-demo","chat":"telegram-demo-chat"}]') WHERE id=%s""", (sid,))
            assert not c.execute('SELECT FROM public.subscription_transcript_candidate(%s,%s)',
                                 (sid, ready['id'])).fetchone()
            c.execute("""UPDATE subscriptions SET selector=selector #- '{sources,exclude_chats}' WHERE id=%s""", (sid,))
        match_subscriptions(store)
        assert [item['event_id'] for item in store.get_subscription_events(token, sid)['items']] == [expected, ready['id']]
    finally:
        store.set_dynamic_subscriptions(False)
