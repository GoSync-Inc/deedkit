"""The plain file list and a common caption word read what they return, not every stored file or message."""
from messaging_service.file_index import search_files
from test_search_performance import Measured, ordered_visits, scans, visited


def stored_files(s, files=400, gap=1):
    """`files` indexed attachments; each is followed by `gap` messages without a file; every body holds one common word."""
    with s.pool.connection() as c:
        c.execute("SET LOCAL statement_timeout='60s'")
        c.execute("""INSERT INTO messages(id,account,chat,provider_id,sender,body,sent_at)
            SELECT 'file-'||n,'telegram-demo','telegram-demo-chat',(100000+n)::text,'peer','quarterly notes',
                '2026-01-01Z'::timestamptz+n*interval '1 minute' FROM generate_series(1,%s) n""", (files,))
        c.execute("""INSERT INTO messages(id,account,chat,provider_id,sender,body,sent_at)
            SELECT 'talk-'||n,'telegram-demo','telegram-demo-chat',(200000+n)::text,'peer','quarterly notes',
                '2026-01-01Z'::timestamptz+n*interval '10 seconds' FROM generate_series(1,%s) n""", (files * gap,))
        c.execute("""INSERT INTO attachments(id,message,digest,filename,mime,bytes,active)
            SELECT 'att-'||n,'file-'||n,md5(n::text)||md5(n::text),'scan-'||n||'.pdf','application/pdf',10,true FROM generate_series(1,%s) n""", (files,))
        for table in ('messages', 'attachments', 'attachment_text'):
            c.execute('ANALYZE ' + table)


def page(s, key, measured=None, **filters):
    with s.authorized(key, 'search_files') as (c, p):
        c.execute('SET LOCAL enable_seqscan=off')
        plans = Measured(c)
        # The originals are synthetic rows without bytes on disk: keep the rows, whatever their residency.
        found = search_files(s, plans, p, include_coverage=False, **filters)
        return found, plans.plans


# spec: ANYM-579
def test_plain_file_list_reads_the_messages_of_its_page_only(seeded, monkeypatch):
    from messaging_service import file_index, file_pages
    monkeypatch.setattr(file_index, '_retained_readable', lambda *_: True)
    s, both, _ = seeded
    stored_files(s, files=2000)
    monkeypatch.setattr(file_pages, 'WALK', 200)  # in an archive smaller than the walk, sorting all of it is cheaper
    for order in ('desc', 'asc'):
        after = narrowed_after = ''
        for _ in range(2):
            found, (*_, plan) = page(s, both, order=order, limit=20, after=after)
            # Naming both accounts is the same list, read the general way.
            general, _ = page(s, both, order=order, limit=20, after=narrowed_after, accounts=['telegram-demo', 'whatsapp-demo-1'])
            assert found['items'] == general['items'] and len(found['items']) == 20
            assert visited(plan, {'messages'}) < 600, scans(plan)
            after, narrowed_after = found['next_cursor'], general['next_cursor']
            assert after == narrowed_after


# spec: ANYM-579
def test_common_caption_word_does_not_collect_the_messages_without_a_file(seeded, monkeypatch):
    from messaging_service import file_index
    monkeypatch.setattr(file_index, '_retained_readable', lambda *_: True)
    s, _, key = seeded
    stored_files(s, files=20, gap=300)
    found, plans = page(s, key, query='quarterly', order='desc', limit=5)
    assert [i['attachment_id'] for i in found['items']] == ['att-' + str(n) for n in range(20, 15, -1)]
    assert sum(visited(plan, {'messages'}) for plan in plans) < 600, [scans(plan) for plan in plans]


# spec: ANYM-579
def test_word_in_many_files_picks_passages_for_its_page_only(seeded, monkeypatch):
    from messaging_service import file_index
    monkeypatch.setattr(file_index, '_retained_readable', lambda *_: True)
    s, _, key = seeded
    stored_files(s, files=400)
    with s.pool.connection() as c:
        c.execute("UPDATE attachment_text SET state='ready',text_content='quarterly figures' WHERE attachment LIKE 'att-%'")
        c.execute("UPDATE attachment_text_chunks SET text_content='quarterly figures',end_offset=17 WHERE attachment LIKE 'att-%'")
        for table in ('attachment_text', 'attachment_text_chunks'):
            c.execute('ANALYZE ' + table)
    after, seen = '', []
    for _ in range(3):
        found, plans = page(s, key, query='figures', order='desc', limit=5, after=after)
        assert max(visited(plan, {'attachment_text_chunks'}) for plan in plans) < 600, [scans(plan) for plan in plans]
        after = found['next_cursor']
        seen += [i['attachment_id'] for i in found['items']]
    assert seen == ['att-' + str(n) for n in range(400, 385, -1)]
    assert page(s, key, query='figures', order='relevance', limit=5)[0]['items']


# spec: ANYM-579
def test_plain_file_list_stops_walking_an_archive_whose_files_are_all_new(seeded, monkeypatch):
    from messaging_service import file_index, file_pages
    monkeypatch.setattr(file_index, '_retained_readable', lambda *_: True)
    monkeypatch.setattr(file_pages, 'WALK', 100, raising=False)
    s, both, _ = seeded
    without_files = s.issue_key('agent-w', ['whatsapp-demo-1'])
    with s.pool.connection() as c:
        for account in ('telegram-demo', 'whatsapp-demo-1'):
            c.execute("""INSERT INTO messages(id,account,chat,provider_id,sender,body,sent_at)
                SELECT 'old-'||%s||n,%s,%s||'-chat',(300000+n)::text,'peer','old talk','2025-01-01Z'::timestamptz+n*interval '1 minute'
                FROM generate_series(1,5000) n""", (account, account, account))
    stored_files(s, files=2000)
    expected = ['att-' + str(n) for n in range(1, 2001)]
    for order in ('asc', 'desc'):
        for key, accounts in ((both, ['telegram-demo', 'whatsapp-demo-1']), (without_files, ['whatsapp-demo-1'])):
            after, seen = '', []
            for _ in range(3):
                found, (*_, plan) = page(s, key, order=order, limit=40, after=after)
                assert ordered_visits(plan) <= 200, scans(plan)
                seen += [i['attachment_id'] for i in found['items']]
                # Naming the accounts is the same list, read the general way.
                if not after:
                    assert found['items'] == page(s, key, order=order, limit=40, accounts=accounts)[0]['items']
                after = found['next_cursor']
                if not after:
                    break
            own = [i for i in seen if i in set(expected)]
            assert own == (expected if order == 'asc' else expected[::-1])[:len(own)] and len(own) >= (100 if key == both else 0)
