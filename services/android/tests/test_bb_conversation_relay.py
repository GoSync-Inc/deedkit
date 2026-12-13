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
    next(p for p in settings['principals'] if p['id'] == 'one')['task_only'] = True
    settings['bb_conversation'] = TARGET | {'relay_after_seq': 40}
    config.write_text(json.dumps(settings))
    bb = BB()
    now = int(time.time() * 1000)

    def event(seq, kind, message, age=0):
        return dict(seq=seq, threadId=TARGET['thread_id'], createdAt=now-age,
                    type='item/completed', scope=dict(kind='turn', turnId='turn-7'),
                    data=dict(item=dict(id=f'i-{seq}', type=kind, text=message)))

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


# spec: ANYM-993, ANYM-997
def test_wait_for_new_completion_reconciles_journal_without_another_gateway_tick(tmp_path, monkeypatch):
    from deedkit_android import bb_relay
    config, _ = order_host(tmp_path)
    settings = json.loads(config.read_text())
    settings['bb_conversation'] = TARGET | {'relay_after_seq': 40}
    config.write_text(json.dumps(settings))
    bb, rows, waits = BB(), [], []

    def run(target, args, text=None):
        if args[1] != 'log':
            return bb(target, args, text)
        after = int(args[args.index('--after-seq') + 1])
        return [row for row in rows if row['seq'] > after][:64]

    def signal(target, after, wait_ms):
        assert target.thread_id == TARGET['thread_id'] and 0 < wait_ms <= 29000
        waits.append(after)
        if after >= 241:
            return False
        # Command completion, then three pages of deltas before the public reply.
        for seq in range(after + 1, 42 if after == 40 else 242):
            rows.append(dict(seq=seq, threadId=target.thread_id, createdAt=int(time.time()*1000),
                             type='item/completed' if seq in (41,241) else 'item/agentMessage/delta',
                             scope=dict(kind='turn', turnId='turn-1'),
                             data=dict(item=dict(id=f'i{seq}',type='agentMessage' if seq==241 else 'commandExecution',
                                                 text='Ready?'))))
        return True

    monkeypatch.setattr(bb_conversation, 'run_cli', run)
    monkeypatch.setattr(bb_relay, 'wait_for_completion', signal, raising=False)
    def page(service, after):
        r = service.client.post('/internal/v1/order-source?wait_s=29', headers={'Authorization':'Bearer one'},
            json=dict(device_id='home',source_id='synthetic-configured-source',auth_epoch=1,after=after))
        assert r.status_code == 200
        return r.json()

    with Service(config) as service:
        answer = page(service, 0)
        assert len(answer['events']) == 1 and waits == [40,41]
        assert 'Ready?' not in json.dumps(answer)
    with Service(config) as service:
        assert page(service, 0) == answer
        assert not page(service, answer['next_after'])['events']
        assert waits == [40,41,241]
    assert not any(args[1] == 'tell' for args, _ in bb.calls)


# spec: ANYM-993, ANYM-997
def test_local_hint_is_not_content_and_source_epoch_is_checked_after_wait(tmp_path, monkeypatch):
    from deedkit_android import bb_relay
    config, _ = order_host(tmp_path)
    settings = json.loads(config.read_text())
    settings['bb_conversation'] = TARGET | {'relay_after_seq':40}
    config.write_text(json.dumps(settings))
    bb = BB()
    monkeypatch.setattr(bb_conversation, 'run_cli', lambda target, args, text=None:
                        [] if args[1]=='log' else bb(target,args,text))
    calls = []
    def signal(target, after, wait_ms):
        calls.append(after)
        if len(calls)==2:
            settings['agent']['order_events']['auth_epoch'] += 1
            config.write_text(json.dumps(settings))
        return True  # A stale or spurious hint can never create an event.
    monkeypatch.setattr(bb_relay,'wait_for_completion',signal)
    with Service(config) as service:
        def read():
            return service.client.post('/internal/v1/order-source?wait_s=29', headers={'Authorization':'Bearer one'},
                json=dict(device_id='home',source_id='synthetic-configured-source',auth_epoch=1,after=0))
        assert read().json()['events']==[]
        assert calls==[40]
        response=read()
        assert response.status_code == 409 and response.json()["error"] == "access_changed"


# spec: ANYM-993, ANYM-997
def test_loopback_hint_uses_the_exclusive_sequence_and_does_not_read_event_data(monkeypatch):
    from types import SimpleNamespace
    from deedkit_android import bb_relay
    observed = []

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port) == ('127.0.0.1', 38890) and timeout <= 30

        def request(self, method, path):
            observed.append((method, path))

        def getresponse(self):
            if len(observed) == 1:
                raise ConnectionResetError
            self.status = 204 if len(observed) == 2 else 200
            return self

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def close(self):
            pass

    monkeypatch.setattr(bb_relay.http.client, 'HTTPConnection', Connection)
    target = SimpleNamespace(**TARGET)
    assert [bb_relay.wait_for_completion(target, 40, 29000) for _ in range(3)] == [False, False, True]
    assert observed == [('GET', '/api/v1/threads/thread-one/events/wait?type=item%2Fcompleted&afterSeq=40&waitMs=29000')] * 3
