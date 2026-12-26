"""Work a message search no longer repeats: parsing whole documents, metadata lookups and a hopeless side query."""
import re

import pytest
from psycopg.types.json import Jsonb

from messaging_service import message_media_search as media
from messaging_service.message_queries import search
from messaging_service.search_query import compile_query


# spec: ANYM-665
@pytest.mark.parametrize('mode', ['all', 'phrase'])
@pytest.mark.parametrize('name,text,found', [
    ('scan.pdf', 'the harbour contract is signed', True),
    ('harbour contract.pdf', 'nothing of the kind', False),      # only the file name matches
    ('harbour contract.pdf', 'a harbour contract inside', True),  # the name matches and the text too
    ('harbour.pdf', 'only the contract is in the text', False),  # one word from each: not a text match
    ('Договоры гавани.pdf', 'договор гавань', False),            # stems count as the words they come from
])
def test_text_recheck_is_skipped_only_when_the_header_holds_no_query_word(database, mode, name, text, found):
    query = 'договорами гавани' if 'гавани' in name else 'harbour contract'
    plan = compile_query(query, mode, 'auto')
    header, vector = "row.name||' '||row.name", "row.name||' '||row.name||' '||row.body"
    hit = ' OR '.join(f"to_tsvector('{lang}',{vector}) @@ q.{lang}" for lang in plan.languages)
    with database.pool.connection() as c:
        def ask(predicate):
            return c.execute('WITH ' + plan.cte + ' SELECT coalesce(bool_or(' + predicate + '),false) AS v FROM (SELECT %s::text AS name,'
                             '%s::text AS body) row CROSS JOIN search_query q WHERE ' + hit, [*plan.params, name, text]).fetchone()['v']
        exact = ask(plan.text_predicate('row.body'))
        assert ask(media._text_matches(plan, 'row.body', header)) == exact
    if 'гавани' not in name and mode == 'all':
        assert exact == found


# spec: ANYM-665
def test_plain_search_reads_a_document_text_only_for_a_name_hit():
    for mode, skips in (('all', True), ('phrase', True), ('any', False), ('web', False)):
        plan = compile_query('harbour contract', mode, 'auto')
        sql = media.ctes(plan)[0][0]
        assert sql.count('CASE WHEN tsvector_to_array') == (4 if skips else 0), mode


# spec: ANYM-273
def test_forward_grouping_reads_metadata_again_only_for_forwarded_hits(seeded):
    from test_search_performance import Measured, nodes
    s, _, key = seeded
    origin = {'kind': 'channel', 'chat_id': 'src', 'provider_message_id': '7', 'sent_at': '2026-01-01T00:00:00Z'}
    with s.pool.connection() as c:
        c.execute("""INSERT INTO messages(id,account,chat,provider_id,sender,body,sent_at)
            SELECT 'plain-'||n,'telegram-demo','telegram-demo-chat',(100+n)::text,'peer','ordinary meeting','2026-01-01Z'::timestamptz+n*interval '1 second'
            FROM generate_series(1,300) n""")
        c.execute("""INSERT INTO message_metadata(message,revision,metadata) SELECT 'plain-'||n,1,'{"message_kind":"text"}' FROM generate_series(1,300) n""")
        for n in (1, 2):
            c.execute("UPDATE message_metadata SET metadata=%s WHERE message=%s",
                      (Jsonb({'message_kind': 'text', 'forwarded': True, 'forward_origin': origin}), f'plain-{n}'))
    with s.authorized(key, 'search') as (c, p):
        measured = Measured(c)
        page = search(s, measured, p, query='ordinary meeting', limit=5, view='conversation')
        archive = search(s, c, p, query='ordinary meeting', limit=5)
    assert [r['id'] for r in page['items']] == [r['id'] for r in archive['items']] == ['plain-1', *(f'plain-{n}' for n in range(3, 7))]
    assert page['items'][0]['copies_total'] == archive['items'][0]['copies_total'] == 2
    plan, = measured.plans
    forwarded, = [n for n in nodes(plan) if n.get('Subplan Name') == 'CTE forwarded']
    lookups = [n for n in nodes(forwarded) if n.get('Relation Name') == 'message_metadata']
    matched, = [n for n in nodes(forwarded) if n.get('CTE Name') == 'matches']
    assert matched['Actual Rows'] == 2 and lookups, matched


# spec: ANYM-665
def test_empty_search_does_not_try_media_evidence_that_cannot_fit_its_budget(seeded, monkeypatch):
    s, _, key = seeded

    class Recorded:
        def __init__(self, connection): self.connection, self.ran = connection, []

        def execute(self, sql, args=None):
            if 'row_number() OVER (PARTITION BY verdict' in sql:
                self.ran.append(re.match('EXPLAIN|SELECT', sql)[0])
            return self.connection.execute(sql, args)

        def __getattr__(self, name): return getattr(self.connection, name)

    def empty_search():
        with s.authorized(key, 'search') as (c, p):
            recorded = Recorded(c)
            page = search(s, recorded, p, query='absentlexicalneedleqxz')
            assert c.execute("SELECT current_setting('statement_timeout') AS v").fetchone()['v'] == '5s'
        assert page['items'] == []
        return page['result_evidence'], recorded.ran
    small, ran = empty_search()
    monkeypatch.setattr(media, 'EVIDENCE_COST', 0, raising=False)
    large, skipped = empty_search()
    assert ran == ['EXPLAIN', 'SELECT'] and skipped == ['EXPLAIN']
    assert small['empty_reason'] == large['empty_reason']


# spec: ANYM-665
def test_common_word_reads_the_metadata_of_its_matches_only(seeded):
    from test_search_performance import Measured, scans, visited
    s, _, key = seeded
    with s.pool.connection() as c:
        c.execute("""INSERT INTO messages(id,account,chat,provider_id,sender,body,sent_at)
            SELECT 'word-'||n,'telegram-demo','telegram-demo-chat',(100+n)::text,'peer',
                CASE WHEN n%10=0 THEN 'commonneedle' ELSE 'other' END,'2026-01-01Z'::timestamptz+n*interval '1 second'
            FROM generate_series(1,6000) n""")
        c.execute("""INSERT INTO message_metadata(message,revision,metadata)
            SELECT 'word-'||n,1,jsonb_build_object('message_kind','text','is_service',n=20) FROM generate_series(1,6000) n""")
        # Without a row of the current revision the filter still falls back to the stored snapshot.
        c.execute("UPDATE message_metadata SET revision=2 WHERE message='word-30'")
        for table in ('messages', 'message_metadata'):
            c.execute('ANALYZE ' + table)
    with s.authorized(key, 'search') as (c, p):
        measured = Measured(c)
        page = search(s, measured, p, query='commonneedle', limit=3, view='conversation')
    assert [r['id'] for r in page['items']] == ['word-10', 'word-30', 'word-40']
    plan, = measured.plans
    assert visited(plan, {'message_metadata'}) < 1500, scans(plan)
