"""Residual agent query and presentation feedback (DK-39): reply snippets, chat titles, unknown chats."""
import pytest

from messaging_service.archive import Archive
from messaging_service.envelope import stable_id
from messaging_service.presentation import render
from messaging_service.store import APIError
from messaging_service.error_details import payload
from test_archive import event
from test_file_index import add_file,drain,ids,search,worker_for

LONG='Это длинный вымышленный ответ о встрече во вторник, который должен быть обрезан до восьмидесяти символов в сниппете'


@pytest.fixture()
def replies(seeded):
    s,_,_=seeded
    ar=Archive(s)
    ar.register('reply-ctx','telegram','Synthetic replies',discover=True)
    key=s.issue_key('reply-ctx-reader',['reply-ctx'])
    def add(chat,mid,second,**changes):
        at=f'2026-10-01T12:00:{second:02d}Z'
        return ar.ingest(event(**{'account':'reply-ctx','chat':chat,'provider_id':mid,'sent_at':at,'updated_at':at,**changes}))['message']
    return s,key,add


def reply_to_of(result,message):
    item=next(i for i in result['items'] if i['id']==message)
    return item.get('reply_to')


# spec: ANYM-253
def test_compact_reply_to_includes_snippet(replies):
    s,key,add=replies
    target=add('100','10',1,body=LONG,sender='7',sender_profile={'display_name':'Анна'})
    reply=add('100','11',2,body='Согласна',metadata={'reply_to_provider_id':'10'})
    for view in ('conversation','archive'):
        found=s.search(key,compact=True,view=view)
        compact=render('search',found,'compact')
        item=next(i for i in compact['items'] if i['id']==reply)
        assert item['reply_to_provider_id']=='10'
        assert item['reply_to']['message_id']==target
        assert 0<len(item['reply_to']['snippet'])<=80 and LONG.startswith(item['reply_to']['snippet'][:40])
        assert item['reply_to']['sender_name']=='Анна'
        listed=render('get_messages',s.get_messages(key,stable_id('chat','reply-ctx','100'),compact=True,view=view),'compact')
        assert next(i for i in listed['items'] if i['id']==reply)['reply_to']['message_id']==target
        context=render('get_context',s.get_context(key,target,compact=True,view=view),'compact')
        assert next(i for i in context['context'] if i['id']==reply)['reply_to']['message_id']==target
        assert 'reply_to' not in next(i for i in compact['items'] if i['id']==target)


# spec: ANYM-253
def test_compact_reply_to_never_leaks_an_unarchived_or_foreign_target(replies):
    s,key,add=replies
    add('200','10',1,body='SECRET_OTHER_CHAT_TEXT')
    gone=add('100','12',2,body='SECRET_DELETED_TEXT')
    add('100','13',3,body='ответ на отсутствующее',metadata={'reply_to_provider_id':'99'})
    add('100','14',4,body='ответ в другом чате',metadata={'reply_to_provider_id':'10'})
    add('100','15',5,body='ответ на удалённое',metadata={'reply_to_provider_id':'12'})
    with s.pool.connection() as c:
        c.execute('UPDATE messages SET deleted=true WHERE id=%s',(gone,))
    s.set_access('reply-ctx-reader',chats=[stable_id('chat','reply-ctx','100')])
    for view in ('conversation','archive'):
        text=str(render('search',s.search(key,compact=True,view=view),'compact'))
        assert 'SECRET_' not in text
        items=render('search',s.search(key,compact=True,view=view,query='ответ'),'compact')['items']
        assert len(items)==3 and all('reply_to' not in i and i['reply_to_provider_id'] for i in items)


# spec: ANYM-253
def test_search_files_and_people_include_chat_title(seeded):
    s,a,_=seeded
    add_file(s,'file-title','demo-tg-1',b'Synthetic invoice for the lighthouse',"inv.txt")
    assert all(r['status']=='ready' for r in drain(worker_for(s)))
    full=search(s,a,'lighthouse',chats=['telegram-demo-chat'])
    assert 'file-title' in ids(full)
    row=next(i for i in full['items'] if i['attachment_id']=='file-title')
    assert row['chat_title']=='Synthetic chat' and row['sent_at']
    compact=render('search_files',full,'compact')
    item=next(i for i in compact['items'] if i['attachment_id']=='file-title')
    assert item['chat_title']=='Synthetic chat' and item['sent_at']
    ar=Archive(s);ar.register('title-people','telegram','Synthetic people',discover=True)
    key=s.issue_key('title-people-reader',['title-people'])
    ar.ingest(event(account='title-people',chat_title='Q'*100,sender_profile={'display_name':'Анна Иванова'}))
    for grouped in (False,True):
        found=s.search_people(key,'Анна',group_by_sender=grouped)['items'][0]
        person=found['observations'][0] if grouped else found
        assert person['chat_title']=='Q'*64 and person['source_sent_at']


# spec: ANYM-253
def test_unknown_and_forbidden_chat_are_indistinguishable(seeded):
    s,a,b=seeded
    forbidden='whatsapp-demo-1-chat'
    seen=[]
    for chat in ('no-such-chat',forbidden):
        with pytest.raises(APIError) as error:
            s.search(b,chat=chat)
        assert error.value.status==404
        seen.append((error.value.code,payload(error.value,'search',request_id='r')))
    assert seen[0]==seen[1] and seen[0][0]=='not_found'
    assert seen[0][1]['fields']==['chat']
    with pytest.raises(APIError) as error:
        s.search(b,chats=['no-such-chat',forbidden])
    assert error.value.code=='not_found' and payload(error.value,'search')['fields']==['chats']
    # One unreadable name makes the list not_found, even beside a readable chat and other filters.
    for kwargs in ({},{'accounts':['telegram-demo']},{'senders':['nobody']}):
        for names in (['no-such-chat','telegram-demo-chat'],[forbidden,'telegram-demo-chat']):
            with pytest.raises(APIError) as error:
                s.search(b,chats=names,**kwargs)
            assert error.value.code=='not_found'
    # Malformed values keep invalid_filter, not not_found or a retryable database error.
    for bad in ('x'*257,'x\x00'):
        with pytest.raises(APIError) as error:
            s.search(b,chat=bad)
        assert error.value.code=='invalid_filter'
    assert s.search(a,chat=forbidden)['items']
    assert s.search(b,chats=[])['items']==[]
    assert s.search(b,chat='telegram-demo-chat')['items']
    assert s.search(b,chat='')['items']
    with pytest.raises(APIError) as error:
        s.search(b,chat=7)
    assert error.value.code!='not_found'
    # Unrelated reads keep their empty page.
    assert s.get_messages(b,forbidden)['items']==[]


# spec: ANYM-253
def test_reply_to_resolves_a_whatsapp_native_reference(seeded):
    s,_,_=seeded
    ar=Archive(s)
    ar.register('reply-wa','whatsapp','Synthetic WhatsApp',discover=True)
    key=s.issue_key('reply-wa-reader',['reply-wa'])
    chat='120363@g.us'
    def add(mid,second,**changes):
        at=f'2026-10-01T12:00:{second:02d}Z'
        return ar.ingest(event(**{'account':'reply-wa','platform':'whatsapp','chat':chat,'provider_id':mid,
            'sent_at':at,'updated_at':at,**changes}))['message']
    target=add(f'false_{chat}_ABC123_77@lid',1,body='Исходное сообщение группы')
    reply=add(f'false_{chat}_DEF456_88@lid',2,body='ответ',metadata={'reply_to_provider_id':'ABC123'})
    miss=add(f'false_{chat}_GHI789_88@lid',3,body='ответ мимо',metadata={'reply_to_provider_id':'ABC'})
    items=render('search',s.search(key,compact=True),'compact')['items']
    by_id={i['id']:i for i in items}
    assert by_id[reply]['reply_to']['message_id']==target and by_id[reply]['reply_to']['snippet']=='Исходное сообщение группы'
    assert 'reply_to' not in by_id[miss]


# spec: ANYM-253
@pytest.mark.parametrize('times', [(1, 2), (2, 1), (1, 1)])
def test_whatsapp_short_reply_never_selects_a_participant_by_time(seeded, times):
    s,_,_=seeded
    ar=Archive(s)
    ar.register('wa-group','whatsapp','Synthetic group',discover=True)
    key=s.issue_key('group-reader',['wa-group'])
    group='10001@g.us'
    def add(mid,second,ref=None):
        at=f'2026-10-01T12:00:{second:02d}Z'
        return ar.ingest(event(account='wa-group',platform='whatsapp',chat=group,provider_id=mid,
            sender=mid.rsplit('_',1)[1],sent_at=at,updated_at=at,body='quote' if ref else 'target',
            metadata={'reply_to_provider_id':ref} if ref else {}))['message']
    first=add(f'false_{group}_SHARED_11@lid',times[0])
    full=f'false_{group}_SHARED_22@lid'
    second=add(full,times[1])
    short=add(f'false_{group}_Q1_33@lid',3,'SHARED')
    exact=add(f'false_{group}_Q2_33@lid',4,full)
    for view in ('conversation','archive'):
        rows=render('search',s.search(key,query='quote',compact=True,view=view),'compact')['items']
        by_id={r['id']:r for r in rows}
        assert by_id[short]['reply_to_provider_id']=='SHARED'
        assert 'reply_to' not in by_id[short]
        assert by_id[exact]['reply_to']['message_id']==second
    # A deleted candidate cannot establish that the reply referred to its surviving namesake.
    with s.pool.connection() as c:
        c.execute('UPDATE messages SET deleted=true WHERE id=%s',(first,))
    context=render('get_context',s.get_context(key,short,compact=True),'compact')
    assert 'reply_to' not in context['message']


# spec: ANYM-253
def test_whatsapp_short_reply_respects_complete_stanza_and_participant(seeded):
    s,_,_=seeded
    ar=Archive(s)
    ar.register('wa-refs','whatsapp','Synthetic references',discover=True)
    key=s.issue_key('reference-reader',['wa-refs'])
    group='10002@g.us'
    def add(native,sender,ref=None):
        return ar.ingest(event(account='wa-refs',platform='whatsapp',chat=group,
            provider_id=f'false_{group}_{native}',sender=sender,
            metadata={'reply_to_provider_id':ref} if ref else {}))['message']
    target=add('PART_TWO_person_a@lid','person_a@lid')
    complete=add('Q1_88@lid','88@lid','PART_TWO')
    prefix=add('Q2_88@lid','88@lid','PART')
    malformed=add('Q3_88@lid','88@lid','OTHER')
    add('OTHER_22@lid','33@lid')
    rows=s.search(key,compact=True)
    assert reply_to_of(rows,complete)['message_id']==target
    assert reply_to_of(rows,prefix) is None
    assert reply_to_of(rows,malformed) is None
    shorter=add('PART_44@lid','44@lid')
    assert reply_to_of(s.search(key,compact=True),prefix)['message_id']==shorter
    add('PART_TWO_22@lid','33@lid')
    assert reply_to_of(s.search(key,compact=True),complete) is None


# spec: ANYM-253
def test_deleted_exact_whatsapp_reference_never_falls_back_to_another_message(seeded):
    s,_,_=seeded
    ar=Archive(s)
    ar.register('wa-exact','whatsapp','Synthetic archive',discover=True)
    key=s.issue_key('exact-reader',['wa-exact'])
    group='10003@g.us'
    def add(mid,sender,ref=None):
        return ar.ingest(event(account='wa-exact',platform='whatsapp',chat=group,
            provider_id=mid,sender=sender,metadata={'reply_to_provider_id':ref} if ref else {}))['message']
    primary=add('COMPETE','22@lid')
    add(f'false_{group}_COMPETE_11@lid','11@lid')
    reply=add(f'false_{group}_QUESTION_33@lid','33@lid','COMPETE')
    assert reply_to_of(s.search(key,compact=True),reply)['message_id']==primary
    with s.pool.connection() as c:
        c.execute('UPDATE messages SET deleted=true WHERE id=%s',(primary,))
    for view in ('conversation','archive'):
        assert reply_to_of(s.search(key,compact=True,view=view),reply) is None
        anchor=render('get_context',s.get_context(key,reply,compact=True,view=view),'compact')['message']
        assert anchor['reply_to_provider_id']=='COMPETE' and 'reply_to' not in anchor


# spec: ANYM-253
def test_reply_to_sender_name_ignores_a_deleted_profile_source(replies):
    s,key,add=replies
    target=add('100','10',1,body='Исходное',sender='7')
    named=add('100','11',2,body='позже',sender='7',sender_profile={'display_name':'DELETED_PROFILE_NAME'})
    reply=add('100','12',3,body='ответ',metadata={'reply_to_provider_id':'10'})
    with s.pool.connection() as c:
        c.execute('UPDATE messages SET deleted=true WHERE id=%s',(named,))
    for view in ('conversation','archive'):
        item=next(i for i in render('search',s.search(key,compact=True,view=view),'compact')['items'] if i['id']==reply)
        assert item['reply_to']['message_id']==target
        assert 'sender_name' not in item['reply_to'] and 'DELETED_PROFILE_NAME' not in str(item)
