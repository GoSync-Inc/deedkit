"""The deletion sweep should start from outstanding provider IDs, even with pessimistic statistics."""
from contextlib import nullcontext
from types import SimpleNamespace

from messaging_service.collector_state import CollectorState
from test_search_performance import scans, visited


# spec: ANYM-95
def test_sparse_deletions_do_not_walk_the_archive_for_a_page_with_no_matches(database):
    # Each ID exists, but in another channel. A LIMIT cannot terminate the scan early.
    # Use local tables so the cardinality estimate never affects other collector tests.
    with database.pool.connection() as c:
        c.execute('''CREATE TEMP TABLE messages (
            id text PRIMARY KEY, account text, provider_id text, revision int, deleted boolean
        ) ON COMMIT DROP''')
        c.execute('CREATE INDEX ON messages(account,provider_id)')
        c.execute('''CREATE TEMP TABLE message_revisions (
            message text, revision int, snapshot jsonb, PRIMARY KEY(message,revision)
        ) ON COMMIT DROP''')
        c.execute('''CREATE TEMP TABLE collector_chats (
            account text, provider_chat text, peer_kind text, PRIMARY KEY(account,provider_chat)
        ) ON COMMIT DROP''')
        c.execute('''CREATE TEMP TABLE provider_tombstones (
            account text, provider_chat text, provider_id text, observed_at timestamptz,
            PRIMARY KEY(account,provider_chat,provider_id)
        ) ON COMMIT DROP''')
        c.execute("INSERT INTO messages SELECT md5(i::text),'a',i::text,1,false FROM generate_series(1,20000) i")
        c.execute("""INSERT INTO message_revisions
            SELECT id,1,jsonb_build_object('provider_chat',(provider_id::int % 100)::text) FROM messages""")
        c.execute("INSERT INTO collector_chats SELECT 'a',i::text,'channel' FROM generate_series(0,99) i")
        c.execute("""INSERT INTO provider_tombstones
            SELECT 'a',((i+1)%100)::text,i::text,now() FROM generate_series(1,150) i""")
        c.execute('ALTER TABLE messages ALTER COLUMN provider_id SET (n_distinct=100)')
        for name in ('messages','message_revisions','provider_tombstones','collector_chats'):
            c.execute('ANALYZE '+name)
        plans = []

        def measure(sql, args):
            plan = c.execute('EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) '+sql, args).fetchone()
            plans.append(plan['QUERY PLAN'][0]['Plan'])
            return c.execute(sql, args)

        pool = SimpleNamespace(connection=lambda: nullcontext(SimpleNamespace(execute=measure)))
        state = CollectorState(SimpleNamespace(store=SimpleNamespace(pool=pool)), 'a', None)
        assert state.apply_tombstones() == 0
        plan, = plans
        assert visited(plan, {'messages', 'message_revisions'}) < 1000, scans(plan)


# spec: ANYM-95
def test_sweep_uses_current_revision_and_latest_matching_deletion_once(database):
    from datetime import datetime, timezone

    ingested = []
    with database.pool.connection() as c:
        c.execute('''CREATE TEMP TABLE messages ON COMMIT DROP AS
            SELECT * FROM (VALUES ('m','a','42',2,false),('other','b','42',1,false))
            m(id,account,provider_id,revision,deleted)''')
        c.execute('''CREATE TEMP TABLE message_revisions ON COMMIT DROP AS
            SELECT id AS message,rev AS revision,jsonb_build_object('provider_chat',chat,'revision',rev,
                'message',id,'updated_at','2026-11-01T00:00:00+00:00') AS snapshot
            FROM (VALUES ('m',1,'old'),('m',2,'new'),('other',1,'new')) r(id,rev,chat)''')
        c.execute('''CREATE TEMP TABLE collector_chats ON COMMIT DROP AS
            SELECT 'a' AS account, unnest(ARRAY['old','new']) AS provider_chat, 'user' AS peer_kind''')
        c.execute('''CREATE TEMP TABLE provider_tombstones ON COMMIT DROP AS
            SELECT account,chat AS provider_chat,'42' AS provider_id,stamp::timestamptz AS observed_at
            FROM (VALUES ('a','','2026-11-02T00:00Z'),('a','new','2026-11-03T00:00Z'),
                         ('a','old','2026-11-04T00:00Z'),('b','new','2026-11-05T00:00Z')) t(account,chat,stamp)''')

        def ingest(event, *, lease):
            ingested.append((event, lease))
            return {'outcome': 'deleted'}

        pool = SimpleNamespace(connection=lambda: nullcontext(c))
        archive = SimpleNamespace(store=SimpleNamespace(pool=pool), ingest=ingest)
        state = CollectorState(archive, 'a', ('owner', 7))
        assert state.apply_tombstones(limit=2) == 1
        assert not state.tombstones_page_full
        (event, lease), = ingested
        assert lease == ('owner', 7) and event['chat'] == 'new' and event['deleted']
        assert datetime.fromisoformat(event['updated_at']) == datetime(2026, 11, 3, tzinfo=timezone.utc)
