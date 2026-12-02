"""The phone's existing BB conversation delivers new public messages through the order feed."""
import json
import time
import uuid

from deedkit_android import bb_conversation
from test_bb_conversation_http import BB, TARGET
from test_order_control_http import Service, order_host


# spec: ANYM-993, ANYM-997
def test_active_bb_question_reaches_owner_and_reply_returns_to_same_conversation(tmp_path, monkeypatch):
    config, _ = order_host(tmp_path)
    settings = json.loads(config.read_text())
    settings['bb_conversation'] = TARGET | {'relay_after_seq': 40}
    config.write_text(json.dumps(settings))
    bb = BB()
    now = int(time.time() * 1000)

    def event(seq, kind, message, age=0):
        return dict(seq=seq, threadId=TARGET['thread_id'], createdAt=now-age,
                    type='item/completed', scope=dict(kind='turn', turnId='turn-7'),
                    data=dict(providerThreadId='native-1', item=dict(id=f'i-{seq}', type=kind, text=message)))

    rows = [event(40, 'agentMessage', 'Before enrollment'), event(41, 'reasoning', 'Private'),
            event(42, 'agentMessage', 'Expired', 7200000), event(43, 'agentMessage', 'Which size?')]
    cursors = []

    def run(target, args, text=None):
        if args[1] != 'log':
            return bb(target, args, text)
        after = int(args[args.index('--after-seq') + 1])
        cursors.append(after)
        return [row for row in rows if row['seq'] > after]

    monkeypatch.setattr(bb_conversation, 'run_cli', run)

    def source(service, after=0):
        response = service.client.post('/internal/v1/order-source', headers={'Authorization': 'Bearer one'},
            json=dict(device_id='home', source_id='synthetic-configured-source', auth_epoch=1, after=after))
        assert response.status_code == 200, response.text
        return response.json()

    with Service(config) as service:
        page = source(service)
        wake, = page['events']
        assert 'Which size?' not in json.dumps(page)
        fetch = dict(action='fetch', wake_id=wake['wake_id'])
        service.post('agent', fetch, key='two', code=404)
        content = service.post('agent', fetch)
        assert content['payload']['message'] == 'Which size?'
        assert content['payload']['reply_tool'] == 'android_task'
        assert content['metadata']['task_id'] == TARGET['thread_id']
        ack = service.post('agent', dict(action='read_receipt', wake_id=wake['wake_id'],
                                          wake_digest=content['wake_digest']))
        assert ack['grok_state'] == 'read'
        answer = dict(device_id='home', action='message', text='Small', request_id=str(uuid.uuid4()))
        assert service.post('task', answer) == service.post('task', answer)
    rows.append(event(44, 'agentMessage', 'Basket ready'))
    with Service(config) as service:
        next_page = source(service, page['next_after'])
        final, = next_page['events']
        assert service.post('agent', dict(action='fetch', wake_id=final['wake_id']))['payload']['message'] == 'Basket ready'
        assert not source(service, next_page['next_after'])['events']
    assert cursors == [40, 43, 44]
    sends = [(args[2], text) for args, text in bb.calls if args[1] == 'tell']
    assert sends == [(TARGET['thread_id'], 'Small')]
