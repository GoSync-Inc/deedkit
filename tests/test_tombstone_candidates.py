"""The deletion sweep should start from outstanding provider IDs, even with pessimistic statistics."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
import random
from types import SimpleNamespace

import pytest

from messaging_service.collector_state import CollectorState
from test_search_performance import scans, visited


def sweep_tables(c):
    c.execute('''CREATE TEMP TABLE messages (
        id text PRIMARY KEY, account text, chat text, provider_id text, revision int, deleted boolean,
        UNIQUE(account,chat,provider_id)
    ) ON COMMIT DROP''')
    c.execute('CREATE INDEX ON messages(account,provider_id)')
    c.execute('''CREATE TEMP TABLE chats (
        id text PRIMARY KEY, account text, provider_chat text, UNIQUE(account,provider_chat)
    ) ON COMMIT DROP''')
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


def sweep_plan(c, matches=0):
    for name in ('messages','chats','message_revisions','provider_tombstones','collector_chats'):
        c.execute('ANALYZE '+name)
    plans = []

    def measure(sql, args):
        plan = c.execute('EXPLAIN (ANALYZE, TIMING OFF, FORMAT JSON) '+sql, args).fetchone()
        plans.append(plan['QUERY PLAN'][0]['Plan'])
        return c.execute(sql, args)

    pool = SimpleNamespace(connection=lambda: nullcontext(SimpleNamespace(execute=measure)))
    archive = SimpleNamespace(store=SimpleNamespace(pool=pool), ingest=lambda e, *, lease: {'outcome': 'deleted'})
    assert CollectorState(archive, 'a', None).apply_tombstones() == matches
    plan, = plans
    return plan


# spec: ANYM-95
def test_sparse_deletions_do_not_walk_the_archive_for_a_page_with_no_matches(database):
    # Each ID exists, but in another channel. A LIMIT cannot terminate the scan early.
    # Use local tables so the cardinality estimate never affects other collector tests.
    with database.pool.connection() as c:
        sweep_tables(c)
        c.execute("""INSERT INTO messages SELECT md5(i::text),'a','c'||(i%100),i::text,1,false
            FROM generate_series(1,20000) i""")
        c.execute("""INSERT INTO message_revisions
            SELECT id,1,jsonb_build_object('provider_chat',(provider_id::int % 100)::text) FROM messages""")
        c.execute("INSERT INTO collector_chats SELECT 'a',i::text,'channel' FROM generate_series(0,99) i")
        c.execute("""INSERT INTO provider_tombstones
            SELECT 'a',((i+1)%100)::text,i::text,now() FROM generate_series(1,150) i""")
        c.execute("INSERT INTO chats SELECT 'c'||provider_chat,account,provider_chat FROM collector_chats")
        c.execute('ALTER TABLE messages ALTER COLUMN provider_id SET (n_distinct=100)')
        plan = sweep_plan(c)
        assert visited(plan, {'messages', 'message_revisions'}) < 1000, scans(plan)


# spec: ANYM-95
def test_sweep_uses_current_revision_and_latest_matching_deletion_once(database):
    ingested = []
    with database.pool.connection() as c:
        c.execute('''CREATE TEMP TABLE messages ON COMMIT DROP AS
            SELECT * FROM (VALUES ('m','a','42',2,false,'c'),('other','b','42',1,false,'d'))
            m(id,account,provider_id,revision,deleted,chat)''')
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

        c.execute("CREATE TEMP TABLE chats ON COMMIT DROP AS SELECT 'c' AS id,'a' AS account,NULL::text AS provider_chat")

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


# spec: ANYM-95
def test_channel_id_collisions_do_not_load_unrelated_revision_snapshots(database):
    # A provider ID local to a channel can appear in every other channel.
    # None of the deletions below can match a live message in its own namespace.
    with database.pool.connection() as c:
        sweep_tables(c)
        c.execute("INSERT INTO chats SELECT 'c'||n,'a',n::text FROM generate_series(0,79) n")
        c.execute("INSERT INTO collector_chats SELECT account,provider_chat,'channel' FROM chats")
        c.execute("""INSERT INTO messages SELECT md5(id||':'||i),'a',id,i::text,1,false
            FROM chats CROSS JOIN generate_series(1,200) i WHERE id<>'c0'""")
        c.execute("""INSERT INTO message_revisions
            SELECT m.id,1,jsonb_build_object('provider_chat',ch.provider_chat)
            FROM messages m JOIN chats ch ON ch.id=m.chat""")
        c.execute("""INSERT INTO provider_tombstones SELECT 'a',chat,i::text,now()
            FROM unnest(ARRAY['0','']) chat CROSS JOIN generate_series(1,100) i""")
        plan = sweep_plan(c)
        assert visited(plan, {'message_revisions'}) == 0, scans(plan)


# spec: ANYM-95
def test_same_number_in_a_channel_and_private_chats_keeps_each_deletion_in_scope(database):
    with database.pool.connection() as c:
        sweep_tables(c)
        c.execute("""INSERT INTO collector_chats VALUES ('a','direct','user'),('a','basic','chat'),
            ('a','named','channel'),('a','unrelated','channel'),('a','legacy','channel'),('b','named','user')""")
        c.execute("""INSERT INTO chats SELECT account||provider_chat,account,nullif(provider_chat,'legacy')
            FROM collector_chats""")
        c.execute("""INSERT INTO messages SELECT id,account,id,'17',1,false FROM chats""")
        c.execute("""INSERT INTO message_revisions SELECT id,1,jsonb_build_object(
            'provider_chat',coalesce(provider_chat,'legacy'),'account',account,'updated_at','2026-11-01T00:00:00Z')
            FROM chats""")
        c.execute("""INSERT INTO provider_tombstones VALUES
            ('a','','17','2026-11-04T00:00Z'),('a','direct','17','2026-11-02T00:00Z'),
            ('a','named','17','2026-11-03T00:00Z'),('a','legacy','17','2026-11-02T00:00Z'),
            ('b','named','17','2026-11-05T00:00Z')""")
        seen = []

        def ingest(event, *, lease):
            seen.append((event['account'], event['chat'], event['updated_at'][:10]))
            return {'outcome': 'deleted'}

        pool = SimpleNamespace(connection=lambda: nullcontext(c))
        state = CollectorState(SimpleNamespace(store=SimpleNamespace(pool=pool), ingest=ingest), 'a', ('owner', 1))
        assert state.apply_tombstones() == 4
        assert sorted(seen) == [
            ('a', 'basic', '2026-11-04'), ('a', 'direct', '2026-11-04'),
            ('a', 'legacy', '2026-11-02'), ('a', 'named', '2026-11-03')]


# spec: ANYM-95
def test_a_deletion_that_names_its_chat_reads_no_message_of_another_chat(database):
    # Every number exists in the 79 other channels: probing it in all of them read 7,900 messages for no match.
    with database.pool.connection() as c:
        sweep_tables(c)
        c.execute("INSERT INTO chats SELECT 'c'||n,'a',n::text FROM generate_series(0,79) n")
        c.execute("INSERT INTO collector_chats SELECT account,provider_chat,'channel' FROM chats")
        c.execute("""INSERT INTO messages SELECT md5(id||':'||i),'a',id,i::text,1,false
            FROM chats CROSS JOIN generate_series(1,200) i WHERE id<>'c0'""")
        c.execute("INSERT INTO provider_tombstones SELECT 'a','0',i::text,now() FROM generate_series(1,100) i")
        plan = sweep_plan(c)
        assert visited(plan, {'messages'}) == 0, scans(plan)


# spec: ANYM-95
@pytest.mark.parametrize('legacy', [False, True])
def test_the_sweep_finds_exactly_the_live_messages_its_deletions_name(database, legacy):
    """Colliding numbers over every chat kind, with and without chats stored before provider chats were."""
    kinds = {'u1': 'user', 'u2': 'user', 'b1': 'chat', 'b2': 'chat', 'ch1': 'channel', 'ch2': 'channel', 'ch3': 'channel'}
    unmapped = {'u2', 'b2', 'ch3'} if legacy else set()
    day = datetime(2026, 11, 1, tzinfo=timezone.utc)
    pick = random.Random(95)
    stored = {(chat, str(n)): pick.random() < .2 for chat in kinds for n in range(1, 41) if pick.random() < .7}
    deletions = {(chat, str(n)): day + timedelta(hours=pick.randint(1, 500))
        for chat in ('', 'unknown', *kinds) for n in range(1, 41) if pick.random() < .5}
    expected = {}
    for (chat, number), gone in stored.items():
        named = [deletions.get((chat, number))] + ([deletions.get(('', number))] if kinds[chat] != 'channel' else [])
        if not gone and any(named):
            expected[chat, number] = max(at for at in named if at)
    assert len(expected) > 50
    with database.pool.connection() as c:
        sweep_tables(c)
        with c.cursor() as cur:
            cur.executemany("INSERT INTO collector_chats VALUES ('a',%s,%s)", list(kinds.items()))
            cur.executemany("INSERT INTO chats VALUES (%s,'a',%s)",
                [('id-'+chat, None if chat in unmapped else chat) for chat in kinds])
            cur.executemany("INSERT INTO messages VALUES (%s,'a',%s,%s,2,%s)",
                [(chat+':'+n, 'id-'+chat, n, gone) for (chat, n), gone in stored.items()])
            cur.executemany("""INSERT INTO message_revisions SELECT %s,rev,jsonb_build_object('provider_chat',%s::text,
                'provider_id',%s::text,'updated_at','2026-11-01T00:00:00+00:00') FROM generate_series(1,2) rev""",
                [(chat+':'+n, chat, n) for chat, n in stored])
            cur.executemany("INSERT INTO provider_tombstones VALUES ('a',%s,%s,%s)",
                [(chat, n, at) for (chat, n), at in deletions.items()])
        seen = []

        def ingest(event, *, lease):
            seen.append(((event['chat'], event['provider_id']), datetime.fromisoformat(event['updated_at'])))
            return {'outcome': 'deleted'}

        pool = SimpleNamespace(connection=lambda: nullcontext(c))
        state = CollectorState(SimpleNamespace(store=SimpleNamespace(pool=pool), ingest=ingest), 'a', ('owner', 1))
        assert state.apply_tombstones(limit=1000) == len(expected)
    assert len(seen) == len(expected) and dict(seen) == expected


# spec: ANYM-95
def test_a_chatless_deletion_reads_one_revision_per_match(database):
    # The final check paired every match with every private chat and read its revision snapshot once per pair.
    with database.pool.connection() as c:
        sweep_tables(c)
        c.execute("INSERT INTO chats SELECT 'c'||n,'a',n::text FROM generate_series(1,400) n")
        c.execute("INSERT INTO collector_chats SELECT account,provider_chat,'user' FROM chats")
        c.execute("""INSERT INTO messages SELECT 'm'||i,'a','c'||(i%400+1),i::text,1,false FROM generate_series(1,20000) i""")
        c.execute("""INSERT INTO message_revisions SELECT m.id,1,jsonb_build_object('provider_chat',ch.provider_chat,
            'updated_at','2026-11-01T00:00:00+00:00') FROM messages m JOIN chats ch ON ch.id=m.chat""")
        c.execute("INSERT INTO provider_tombstones SELECT 'a','',i::text,now() FROM generate_series(1,1000) i")
        plan = sweep_plan(c, matches=100)
        assert visited(plan, {'message_revisions'}) == 1000, scans(plan)
