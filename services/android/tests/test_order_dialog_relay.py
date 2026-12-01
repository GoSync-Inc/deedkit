"""An owner chat can follow and answer the native phone conversation over the existing feed."""
import sqlite3
from contextlib import closing

from test_agent_dialogue_http import question
from test_native_dialogue import messages
from test_order_control_http import WORDS, Service, order_host


# spec: ANYM-993, ANYM-997
def test_owner_chat_receives_progress_question_and_final_from_one_native_conversation(tmp_path):
    config, record = order_host(tmp_path)
    fake = tmp_path / 'native'
    mark = "elif mode.startswith('async-'):"
    progress = "Собрал корзину. " * 32
    emit = f"event('item/completed',turnId=turn,item=dict(id='basket',type='agentMessage',phase='commentary',text={progress!r}))"
    source = fake.read_text()
    assert source.count(mark) == 1
    fake.write_text(source.replace(mark, mark + '\n            ' + emit + '\n            ' + emit))
    with Service(config) as service:
        lease = service.lease()
        started = service.start(lease, goal='async-open', owner_instruction=WORDS, relay_messages=True)
        request = started['request_id']
        question(service, request)

        def fetch_page(after):
            feed = service.client.post('/internal/v1/order-source', headers={'Authorization': 'Bearer one'},
                json=dict(device_id='home', source_id='synthetic-configured-source', auth_epoch=1, after=after))
            assert feed.status_code == 200, feed.text
            return [service.post('agent', dict(action='fetch', wake_id=row['wake_id']))
                    for row in feed.json()['events']], feed.json()['next_after']

        (status, ask), cursor = fetch_page(0)
        assert status['payload']['message'] == progress
        assert [item['metadata']['kind'] for item in (status, ask)] == ['status', 'question']
        assert ask['payload']['questions'][0]['title'] == 'Which address?'
        meta = ask['metadata']
        answer = '  Home, apartment two.  '
        service.post('agent', dict(action='reply', request_id=request, device_id='home', session_id=lease,
            native_thread_id=meta['native_thread_id'], native_turn_id=meta['native_turn_id'],
            item_id=meta['item_id'], message_id='owner-answer', text=answer))
        service.finished(request)
        (final,), _ = fetch_page(cursor)
        assert final['payload']['message'] == 'ordinary reply'
        assert final['metadata']['native_thread_id'] == meta['native_thread_id']
        turns = [r['message'] for r in messages(record) if r['message'].get('method') in ('turn/start', 'turn/steer')]
        assert len(turns) == 2 and turns[1]['params']['input'][0]['text'] == answer


# spec: ANYM-993, ANYM-997
def test_reading_the_last_relayed_status_closes_only_its_task_notice(tmp_path):
    config, _ = order_host(tmp_path)
    with Service(config) as service:
        lease = service.lease()
        request = service.start(lease, goal='  Home, apartment two.', relay_messages=True)
        service.finished(request['request_id'])
        feed = service.client.post('/internal/v1/order-source', headers={'Authorization': 'Bearer one'},
            json=dict(device_id='home', source_id='synthetic-configured-source', auth_epoch=1, after=0)).json()
        wake, = feed['events']
        fetched = service.post('agent', dict(action='fetch', wake_id=wake['wake_id']))
        service.post('agent', dict(action='read_receipt', wake_id=wake['wake_id'], wake_digest=fetched['wake_digest']))
        with closing(sqlite3.connect(tmp_path / 'state' / 'state.sqlite3')) as db:
            row = db.execute('SELECT lifecycle,task_only FROM android_order_obligations WHERE order_id=?',
                             (fetched['obligation_ref'],)).fetchone()
            assert row == ('settled', 1)
