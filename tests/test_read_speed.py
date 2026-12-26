"""Reads of one chat and one page stay bounded by that chat and page, not by the archive around them."""
from test_search_performance import Measured, scans, visited


def quiet_chat(s, chat='quiet', *, platform_rows=30, busy=6000):
    """`chat` ended before `busy` newer messages of another chat; both accounts belong to the key."""
    with s.pool.connection() as c:
        c.execute("SET LOCAL statement_timeout='60s'")
        c.execute("""INSERT INTO chats(id,account,provider_chat,title,chat_type) VALUES
            (%s,'telegram-demo',%s,'Quiet','group'),('busy','telegram-demo','busy','Busy','group')""", (chat, chat))
        c.execute("""INSERT INTO messages(id,account,chat,provider_id,sender,body,sent_at)
            SELECT 'quiet-'||n,'telegram-demo',%s,n::text,'peer','quiet '||n,'2026-01-01Z'::timestamptz+n*interval '1 minute'
            FROM generate_series(1,%s) n""", (chat, platform_rows))
        c.execute("""INSERT INTO messages(id,account,chat,provider_id,sender,body,sent_at)
            SELECT 'busy-'||n,'telegram-demo','busy',n::text,'peer','busy '||n,'2026-02-01Z'::timestamptz+n*interval '1 minute'
            FROM generate_series(1,%s) n""", (busy,))
        c.execute('ANALYZE messages')
        c.execute('ANALYZE chats')


# spec: ANYM-37
def test_last_page_of_a_quiet_chat_does_not_walk_newer_messages_of_other_chats(seeded):
    from messaging_service.message_queries import search
    s, both, _ = seeded  # a key with two accounts: its scope is a list, which gives the chat index no date order
    quiet_chat(s)
    with s.authorized(both, 'get_messages') as (c, p):
        # The archive-sized plan: sorting the chat is priced out, as it is for a chat of tens of thousands of messages.
        c.execute('SET LOCAL enable_sort=off')
        c.execute('SET LOCAL enable_seqscan=off')
        for view in ('conversation', 'archive'):
            measured = Measured(c)
            page = search(s, measured, p, chat='quiet', order='desc', limit=20, view=view)
            assert [r['id'] for r in page['items']] == ['quiet-' + str(n) for n in range(30, 10, -1)]
            older = search(s, measured, p, chat='quiet', order='desc', limit=20, view=view, after=page['next_cursor'])
            assert [r['id'] for r in older['items']] == ['quiet-' + str(n) for n in range(10, 0, -1)]
            for plan in measured.plans:
                assert visited(plan, {'messages'}) < 500, scans(plan)


# spec: ANYM-38
def test_context_reads_the_chat_fingerprint_again_only_after_a_commit(seeded, monkeypatch):
    import pytest
    from messaging_service import message_queries
    from messaging_service.store import APIError
    s, key, _ = seeded
    quiet_chat(s, busy=10)
    real, reads = message_queries.history_snapshot, []

    def counted(*args, **kwargs):
        reads.append(1)
        return real(*args, **kwargs)
    monkeypatch.setattr(message_queries, 'history_snapshot', counted)
    window = s.get_context(key, 'quiet-15', view='conversation', limit=5)
    assert len(window['context']) == 5 and len(reads) == 1

    def commit(chat, provider):
        # Between the two checks: chat_statuses reads coverage after the window is built.
        from messaging_service import chat_evidence
        statuses = chat_evidence.chat_statuses

        def late(*args, **kwargs):
            with s.pool.connection() as other:
                other.execute("""INSERT INTO messages(id,account,chat,provider_id,sender,body,sent_at)
                    VALUES(%s,'telegram-demo',%s,%s,'peer','late','2026-01-01T00:10:30Z')""", ('late-' + provider, chat, provider))
            return statuses(*args, **kwargs)
        monkeypatch.setattr(chat_evidence, 'chat_statuses', late)
        try:
            return s.get_context(key, 'quiet-15', view='conversation', limit=5)
        finally:
            monkeypatch.setattr(chat_evidence, 'chat_statuses', statuses)
    del reads[:]
    commit('busy', '9001')  # another chat changed: the second read runs and agrees
    assert len(reads) == 2
    with pytest.raises(APIError, match='cursor_changed'):
        commit('quiet', '9002')
