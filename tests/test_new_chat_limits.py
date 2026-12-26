"""First messages to new WhatsApp people: isolated PostgreSQL, synthetic people, no provider."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from messaging_service import new_chat_limits
from messaging_service.archive import Archive
from messaging_service.collector_state import CollectorState
from messaging_service.envelope import stable_id
from messaging_service.store import APIError
from test_archive import event

ACCOUNT='wa-pacing'


def person(number):
    return f'{number}@c.us'


def chat_id(provider_chat):
    return stable_id('chat',ACCOUNT,provider_chat)


@pytest.fixture
def pacing(seeded,monkeypatch):
    s,_,_=seeded
    archive=Archive(s)
    archive.register(ACCOUNT,'whatsapp','Synthetic pacing',discover=True)
    key=s.issue_key('pacing-agent',[ACCOUNT],permissions=['read','send'])
    epoch=archive.acquire(ACCOUNT,'synthetic-pacing-worker')
    CollectorState(archive,ACCOUNT,('synthetic-pacing-worker',epoch)).phase('connection','connected','provider_ready')
    archive.set_sending(ACCOUNT,True)
    s.set_messenger_operations(ACCOUNT,['send_poll'])
    monkeypatch.setenv(new_chat_limits.SETTING,'1/10m,3/1h')
    yield s,archive,key
    archive.release(ACCOUNT,'synthetic-pacing-worker',epoch)


def new_chat(s,provider_chat):
    """A chat opened by phone number: known to the archive, without any message."""
    with s.pool.connection() as c:
        c.execute('INSERT INTO chats(id,account,title,provider_chat) VALUES(%s,%s,%s,%s)',
            (chat_id(provider_chat),ACCOUNT,'Synthetic person',provider_chat))


def archived(archive,provider_chat,direction,minutes_ago,number='1',**changes):
    at=(datetime.now(UTC)-timedelta(minutes=minutes_ago)).replace(microsecond=0).isoformat()
    archive.ingest(event(**{'account':ACCOUNT,'platform':'whatsapp','chat':provider_chat,'provider_id':provider_chat+number,
        'direction':direction,'sent_at':at,'updated_at':at,**changes}))


def text(s,key,provider_chat,request='1'):
    return s.send_message(key,account=ACCOUNT,chat_id=chat_id(provider_chat),text='Synthetic text',
        request_id='pacing-request-'+provider_chat.split('@')[0]+'-'+request)


def poll(s,key,provider_chat):
    args={'account':ACCOUNT,'operation':'send_poll','chat_id':chat_id(provider_chat),
        'parameters':{'question':'Synthetic?','options':['Yes','No']}}
    preview=s.preview_messenger_operation(key,**args)
    return s.execute_messenger_operation(key,**args,preview_digest=preview['preview_digest'],
        request_id='pacing-poll-'+provider_chat.split('@')[0])


def refused(call,*args):
    with pytest.raises(APIError) as error:call(*args)
    assert (error.value.code,error.value.status)==('rate_limited',429)
    assert error.value.hint.startswith('new_chat_limit')
    return error.value.resets_in_seconds


def queued(s):
    with s.pool.connection() as c:
        return c.execute('SELECT (SELECT count(*) FROM outgoing_messages)+(SELECT count(*) FROM messenger_commands) AS n').fetchone()['n']


def test_the_second_new_person_waits_while_known_people_do_not(pacing):
    s,archive,key=pacing
    for number in (1001,1002):new_chat(s,person(number))
    archived(archive,person(2001),'incoming',5000)
    first=text(s,key,person(1001))
    assert first['status']=='queued'
    assert 590<=refused(text,s,key,person(1002))<=601
    assert queued(s)==1
    assert text(s,key,person(2001))['status']=='queued'  # A reply.
    assert text(s,key,person(1001),'2')['status']=='queued'  # The same new person.
    assert text(s,key,person(1001))['send_id']==first['send_id']  # An exact retry.


def test_text_and_other_message_operations_share_one_count(pacing):
    s,_,key=pacing
    for number in (1001,1002):new_chat(s,person(number))
    assert poll(s,key,person(1001))['status']=='queued'
    refused(text,s,key,person(1002))
    refused(poll,s,key,person(1002))
    assert queued(s)==1


def test_first_messages_from_the_phone_count_in_every_window(pacing):
    s,archive,key=pacing
    for number,minutes in ((3001,50),(3002,40),(3003,30)):archived(archive,person(number),'outgoing',minutes)
    new_chat(s,person(1001))
    # The hour frees up when the oldest of the three leaves it.
    assert 590<=refused(text,s,key,person(1001))<=601


@pytest.mark.parametrize('before',[
    pytest.param([('incoming',20),('outgoing',5)],id='a reply'),
    pytest.param([('outgoing',3000),('outgoing',5)],id='an old conversation'),
    pytest.param([('outgoing',11)],id='outside the window')])
def test_messages_that_are_not_recent_first_contacts_do_not_count(pacing,before):
    s,archive,key=pacing
    for number,(direction,minutes) in enumerate(before):archived(archive,person(3001),direction,minutes,str(number))
    new_chat(s,person(1001))
    assert text(s,key,person(1001))['status']=='queued'


def settle(s,provider_chat,status,minutes_ago=0):
    """The collector's record of one attempt: started_at is set before its last checks, so a refusal has it too."""
    with s.pool.connection() as c:
        c.execute("""UPDATE outgoing_messages SET status=%s,started_at=clock_timestamp()-%s*interval '1 minute',
            finished_at=clock_timestamp()-%s*interval '1 minute' WHERE chat=%s""",(status,minutes_ago,minutes_ago,chat_id(provider_chat)))


@pytest.mark.parametrize('status',['failed','cancelled','expired'])
def test_a_send_that_was_not_made_takes_no_place_and_leaves_the_person_new(pacing,status):
    s,_,key=pacing
    for number in (1001,1002):new_chat(s,person(number))
    text(s,key,person(1001));settle(s,person(1001),status)
    assert text(s,key,person(1002))['status']=='queued'
    refused(text,s,key,person(1001),'2')


@pytest.mark.parametrize('status',['sent','unknown'])
def test_the_window_runs_from_the_attempt_not_from_the_queue(pacing,status):
    s,_,key=pacing
    for number in (1001,1002):new_chat(s,person(number))
    text(s,key,person(1001));settle(s,person(1001),status,1)
    with s.pool.connection() as c:c.execute("UPDATE outgoing_messages SET created_at=created_at-interval '10 minutes'")
    assert 530<=refused(text,s,key,person(1002))<=541


def test_the_day_runs_from_the_attempt_of_a_send_queued_a_day_ago(pacing,monkeypatch):
    s,_,key=pacing
    monkeypatch.setenv(new_chat_limits.SETTING,'1/1d')
    for number in (1001,1002):new_chat(s,person(number))
    text(s,key,person(1001));settle(s,person(1001),'unknown',24*60-7)
    with s.pool.connection() as c:c.execute("UPDATE outgoing_messages SET created_at=created_at-interval '1442 minutes'")
    assert 410<=refused(text,s,key,person(1002))<=421


@pytest.mark.parametrize(('status','finished'),[('unknown','2 minutes'),('dispatching',None)])
def test_a_quick_answer_does_not_hide_an_unconfirmed_first_message(pacing,status,finished):
    s,archive,key=pacing
    for number in (1001,1002):new_chat(s,person(number))
    text(s,key,person(1001))
    with s.pool.connection() as c:
        c.execute("""UPDATE outgoing_messages SET status=%s,started_at=clock_timestamp()-interval '4 minutes',
            finished_at=clock_timestamp()-%s::interval""",(status,finished))
    archived(archive,person(1001),'incoming',3)
    assert refused(text,s,key,person(1002))>=(470 if finished else 600)
    assert text(s,key,person(1001),'2')['status']=='queued'


def test_a_waiting_send_holds_its_place_for_the_whole_window(pacing):
    s,_,key=pacing
    for number in (1001,1002):new_chat(s,person(number))
    text(s,key,person(1001))
    with s.pool.connection() as c:c.execute("UPDATE outgoing_messages SET created_at=created_at-interval '9 minutes'")
    assert refused(text,s,key,person(1002))==601


def link(s,phone,lid):
    with s.pool.connection() as c:
        source=c.execute('SELECT id FROM messages WHERE account=%s LIMIT 1',(ACCOUNT,)).fetchone()['id']
        c.execute("""INSERT INTO whatsapp_identity_observations(account,source_message,identity_id,pn,lid,provenance,
            first_observed_at,observed_at) VALUES(%s,%s,%s,%s,%s,'whatsmeow_message_alt_v1',clock_timestamp(),clock_timestamp())""",
            (ACCOUNT,source,lid,phone,lid))


def test_the_phone_and_lid_chats_of_one_person_are_one_person(pacing):
    s,archive,key=pacing
    archived(archive,person(3001),'outgoing',5)
    new_chat(s,'777@lid');new_chat(s,'888@lid');link(s,person(3001),'777@lid')
    assert text(s,key,'777@lid')['status']=='queued'
    refused(text,s,key,'888@lid')


def test_a_reply_in_the_other_chat_of_a_known_person_takes_no_place(pacing):
    s,archive,key=pacing
    archived(archive,person(3001),'incoming',5000)
    new_chat(s,'777@lid');new_chat(s,person(1001));link(s,person(3001),'777@lid')
    assert text(s,key,'777@lid')['status']=='queued'
    assert text(s,key,person(1001))['status']=='queued'


def test_a_conflicting_identity_link_joins_nobody(pacing):
    s,archive,key=pacing
    archived(archive,person(3001),'incoming',5000);archived(archive,person(3002),'outgoing',5)
    for lid in ('777@lid','888@lid'):new_chat(s,lid);link(s,person(3001),lid)
    refused(text,s,key,'777@lid')
    refused(text,s,key,'888@lid')


def test_many_observations_of_one_pair_do_not_slow_the_check(pacing):
    s,archive,key=pacing
    archived(archive,person(3001),'outgoing',5);new_chat(s,'777@lid');new_chat(s,person(1001));link(s,person(3001),'777@lid')
    with s.pool.connection() as c:
        c.execute("SET LOCAL session_replication_role='replica'")  # 20000 observations without 20000 source messages.
        c.execute("""INSERT INTO whatsapp_identity_observations(account,source_message,identity_id,pn,lid,provenance,
            first_observed_at,observed_at) SELECT account,source_message||n,identity_id,pn,lid,provenance,first_observed_at,
            observed_at FROM whatsapp_identity_observations,generate_series(1,20000) n WHERE account=%s""",(ACCOUNT,))
        c.execute("SET LOCAL enable_indexscan=off;SET LOCAL enable_indexonlyscan=off;SET LOCAL enable_bitmapscan=off")
        c.execute("SET LOCAL statement_timeout='1s'")
        rows=c.execute(new_chat_limits.FIRST_CONTACTS,{'account':ACCOUNT,'chat':chat_id('777@lid'),
            'operations':list(new_chat_limits.MESSAGE_OPERATIONS)}).fetchall()
    assert [row['target'] for row in rows]==[True]
    refused(text,s,key,person(1001))


def test_a_long_lid_is_a_person(pacing):
    s,archive,key=pacing
    archived(archive,person(3001),'outgoing',5);new_chat(s,'9'*30+'@lid')
    refused(text,s,key,'9'*30+'@lid')


def test_a_service_event_is_no_contact_and_a_deleted_first_message_is(pacing):
    s,archive,key=pacing
    archived(archive,person(1001),'incoming',5,metadata={'is_service':True,'message_kind':'system'})
    archived(archive,person(3001),'outgoing',5)
    with s.pool.connection() as c:c.execute('UPDATE messages SET deleted=true WHERE chat=%s',(chat_id(person(3001)),))
    refused(text,s,key,person(1001))


def test_an_answer_in_the_same_second_is_an_answer(pacing):
    s,archive,key=pacing
    at=datetime.now(UTC).replace(microsecond=0).isoformat()
    for number,direction in enumerate(('outgoing','incoming')):
        archived(archive,person(3001),direction,0,str(number),sent_at=at,updated_at=at)
    new_chat(s,person(1001))
    assert text(s,key,person(1001))['status']=='queued'


def test_the_day_window_ends_after_a_day(pacing,monkeypatch):
    s,archive,key=pacing
    monkeypatch.setenv(new_chat_limits.SETTING,'1/1d')
    archived(archive,person(3001),'outgoing',24*60-5);new_chat(s,person(1001))
    assert 230<=refused(text,s,key,person(1001))<=301
    with s.pool.connection() as c:c.execute("UPDATE messages SET sent_at=sent_at-interval '6 minutes'")
    assert text(s,key,person(1001))['status']=='queued'


def test_two_keys_at_once_share_one_place(pacing):
    s,_,key=pacing
    other=s.issue_key('pacing-other',[ACCOUNT],permissions=['read','send'])
    for number in (1001,1002):new_chat(s,person(number))
    def attempt(call,token,number):
        try:return call(s,token,person(number))['status']
        except APIError as error:return error.code
    with ThreadPoolExecutor(2) as pool:
        results=[pool.submit(attempt,text,key,1001),pool.submit(attempt,poll,other,1002)]
        assert sorted(r.result() for r in results)==['queued','rate_limited']


def test_a_chat_scoped_key_learns_the_window_only(pacing):
    s,archive,_=pacing
    archived(archive,person(3001),'outgoing',5);new_chat(s,person(1001))
    scoped=s.issue_key('pacing-scoped',[ACCOUNT],permissions=['read','send'],chats=[chat_id(person(1001))])
    assert refused(text,s,scoped,person(1001))==601


def test_a_composite_send_step_keeps_the_hint_and_the_wait():
    from messaging_service.send_intent import _limit, _steps_public
    error=APIError('rate_limited',429)
    error.hint,error.resets_in_seconds='new_chat_limit: synthetic',42
    step={'name':'text','kind':'text','state':'failed','error':error.code,**_limit(error)}
    assert _steps_public([step])==[step]
    assert _limit(APIError('not_found',404))=={}


def test_groups_are_not_limited(pacing):
    s,_,key=pacing
    new_chat(s,person(1001));new_chat(s,'55-66@g.us')
    text(s,key,person(1001))
    assert text(s,key,'55-66@g.us')['status']=='queued'


def test_no_setting_means_no_limit_and_capabilities_name_the_active_one(pacing,monkeypatch):
    s,_,key=pacing
    active=s.capabilities(key,detail='full')['limits']['whatsapp_new_people']
    assert active==[{'people':1,'seconds':600},{'people':3,'seconds':3600}]
    monkeypatch.delenv(new_chat_limits.SETTING)
    assert 'whatsapp_new_people' not in s.capabilities(key,detail='full')['limits']
    for number in range(1001,1006):
        new_chat(s,person(number));assert text(s,key,person(number))['status']=='queued'


@pytest.mark.parametrize('value',['5','0/1h','5/1w','5/2d','5/1h;1/10m','1/10m,','five/1h',','.join(['1/1m']*9)])
def test_a_malformed_limit_is_refused(monkeypatch,value):
    monkeypatch.setenv(new_chat_limits.SETTING,value)
    with pytest.raises(ValueError,match='invalid_new_chat_limits'):new_chat_limits.configured()
