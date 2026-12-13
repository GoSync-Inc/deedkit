"""The existing Android HTTP backend forwards to one BB conversation, never a phone engine."""
import hashlib
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from deedkit_android.app import create_app

TARGET = {'principal_id': 'one', 'device_id': 'home', 'node': '/synthetic/node', 'cli': '/synthetic/bb',
          'cli_sha256': '0' * 64, 'server_url': 'http://127.0.0.1:38890', 'thread_id': 'thread-one',
          'project_id': 'project-one', 'environment_id': 'env-one', 'host_id': 'host-one',
          'workspace': '/synthetic/android-lab'}


class BB:
    def __init__(self):
        self.calls = []
        self.fail = False
        self.status = 'active'
        self.wrong = False
        self.on_show = None

    def __call__(self, target, args, text=None):
        self.calls.append((list(args), text))
        if args[1] == 'show':
            if self.on_show:
                self.on_show()
            return {'thread': {'id': 'other' if self.wrong else TARGET['thread_id'],
                               'projectId': TARGET['project_id'], 'environmentId': TARGET['environment_id'],
                               'providerId': 'codex', 'status': self.status, 'queuedMessageCount': 0},
                    'environment': {'id': TARGET['environment_id'], 'hostId': TARGET['host_id'],
                                    'path': TARGET['workspace']}}
        if args[1] == 'tell':
            if self.fail:
                raise TimeoutError('synthetic')
            return {'ok': True, 'delivery': 'sent'}
        if args[1] == 'output':
            return {'output': 'synthetic basket summary'}
        raise AssertionError(args)


@pytest.fixture
def backend(tmp_path, monkeypatch):
    from deedkit_android import bb_conversation, device

    async def no_phone(*args, **kwargs):
        raise AssertionError('no phone/ADB/process in conversation HTTP')

    monkeypatch.setattr(device, 'run_process', no_phone)
    bb = BB()
    monkeypatch.setattr(bb_conversation, 'run_cli', bb)
    config = tmp_path / 'config.json'
    value = {'adb': '/synthetic/forbidden-adb', 'state_dir': str(tmp_path / 'state'),
             'devices': {'home': 'synthetic'}, 'principals': [
                 {'id': name, 'key_sha256': hashlib.sha256(name.encode()).hexdigest(), 'devices': ['home'],
                  'permissions': ['android:read', 'android:control']} for name in ('one', 'two')],
             'bb_conversation': TARGET}
    config.write_text(json.dumps(value))
    config.chmod(0o600)
    return config, bb


def post(client, action, key='one', **kwargs):
    return client.post('/v1/task', json={'device_id': 'home', 'action': action, **kwargs},
                       headers={'Authorization': 'Bearer ' + key})


# spec: ANYM-993
def test_existing_http_messages_and_clarification_use_same_bb_without_phone(backend):
    config, bb = backend
    with TestClient(create_app(config)) as client:
        first = post(client, 'message', request_id=str(uuid.uuid4()), text='Prepare basket only\nOwner words')
        second = post(client, 'message', request_id=str(uuid.uuid4()), text='Clarification: smaller size')
    assert first.status_code == second.status_code == 200
    assert first.json()['task_id'] == second.json()['task_id'] == TARGET['thread_id']
    sends = [call for call in bb.calls if call[0][1] == 'tell']
    assert len(sends) == 2 and sends[0][1] == 'Prepare basket only\nOwner words'
    assert sends[0][0] == ['thread', 'tell', TARGET['thread_id'], '--mode', 'auto', '--message-file', '-', '--json']


# spec: ANYM-993
def test_status_and_private_capabilities_are_phone_free_and_do_not_send(backend):
    config, bb = backend
    with TestClient(create_app(config)) as client:
        caps = client.post('/internal/v1/bb-conversation-capabilities', json={},
                           headers={'Authorization': 'Bearer one'})
        assert caps.status_code == 200 and caps.json()['tool_manifest']['names'] == ['task']
        assert bb.calls == []
        discovery = client.post('/v1/capabilities', json={}, headers={'Authorization': 'Bearer one'})
        assert discovery.status_code == 200
        assert discovery.json()['device_status_observed'] is False
        assert 'state' not in discovery.json()['devices'][0]
        assert bb.calls == []
        for _ in range(3):
            assert post(client, 'status').json()['status'] == 'active'
    assert [call[0][1] for call in bb.calls] == ['show'] * 3
    assert not (config.parent / 'state' / 'bb-conversation').exists()


# spec: ANYM-993
def test_transport_unknown_and_receipt_survive_http_restart_without_resending(backend):
    config, bb = backend
    request = str(uuid.uuid4())
    bb.fail = True
    with TestClient(create_app(config)) as client:
        first = post(client, 'message', request_id=request, text='Original')
        assert first.json()['delivery'] == 'unknown'
    bb.fail = False
    with TestClient(create_app(config)) as client:
        repeated = post(client, 'message', request_id=request, text='Original')
        receipt = post(client, 'receipt', request_id=request)
        assert repeated.json() == receipt.json() == first.json()
        assert post(client, 'message', request_id=request, text='Changed').status_code == 409
    assert len([call for call in bb.calls if call[0][1] == 'tell']) == 1
    assert b'Original' not in b''.join(p.read_bytes() for p in (config.parent / 'state' / 'bb-conversation').rglob('*.json'))


# spec: ANYM-993
@pytest.mark.parametrize('change', ['foreign', 'revoked', 'missing'])
def test_conversation_admission_refuses_identity_or_rights_or_missing_binding(backend, change):
    config, bb = backend
    if change != 'foreign':
        value = json.loads(config.read_text())
        if change == 'revoked':
            value['principals'][0]['permissions'] = ['android:read']
        else:
            value.pop('bb_conversation')
        config.write_text(json.dumps(value))
    with TestClient(create_app(config)) as client:
        response = post(client, 'message', key='two' if change == 'foreign' else 'one',
                        request_id=str(uuid.uuid4()), text='Do not send')
    assert response.status_code in (403, 404, 503)
    assert bb.calls == []


# spec: ANYM-993
def test_wrong_bb_target_never_starts_another_conversation(backend):
    config, bb = backend
    bb.wrong = True
    with TestClient(create_app(config)) as client:
        response = post(client, 'message', request_id=str(uuid.uuid4()), text='Original')
    assert response.status_code == 409 and response.json()['error'] == 'conversation_binding_changed'
    assert [call[0][1] for call in bb.calls] == ['show']


# spec: ANYM-993
def test_control_revocation_during_metadata_read_prevents_message_dispatch(backend):
    config, bb = backend
    def revoke():
        value = json.loads(config.read_text())
        value['principals'][0]['permissions'] = ['android:read']
        config.write_text(json.dumps(value))
    bb.on_show = revoke
    with TestClient(create_app(config)) as client:
        response = post(client, 'message', request_id=str(uuid.uuid4()), text='Original')
    assert response.status_code in (200, 403)
    if response.status_code == 200:
        assert response.json()['delivery'] == 'unknown'
    assert [call[0][1] for call in bb.calls] == ['show']


# spec: ANYM-993
def test_latest_conversation_result_is_read_only_and_explicitly_scoped(backend):
    config, bb = backend
    with TestClient(create_app(config)) as client:
        assert post(client, 'result').json()['result'] is None
        bb.status = 'idle'
        result = post(client, 'result').json()
    assert result['scope'] == 'latest_conversation_result' and result['result'] == 'synthetic basket summary'
    assert [call[0][1] for call in bb.calls] == ['show', 'show', 'output']


# spec: ANYM-993
def test_request_progress_separates_three_inputs_restart_and_another_turn(backend, monkeypatch):
    import time
    from deedkit_android import bb_conversation
    config, bb = backend
    rows = []
    ids = [str(uuid.uuid4()) for _ in range(3)]

    def event(kind, turn, **data):
        rows.append(dict(seq=len(rows)+1, threadId=TARGET['thread_id'], createdAt=time.time_ns()//1000000,
                         type=kind, scope=dict(kind='turn',turnId=turn), data=data))

    def message(item, turn='shared'):
        event('item/completed', turn, item=dict(type='agentMessage',id=item,text='private synthetic reply'))

    def run(target, args, text=None):
        if args[1] == 'log':
            position = int(args[args.index('--after-seq')+1])
            return rows[position:position+64]
        if args[1] == 'tell':
            key = 'client-' + str(len(rows))
            event('client/turn/requested', None, requestId=key, source='tell', initiator='user',
                  input=[{'type':'text','text':text}])
            event('turn/input/accepted', 'shared', clientRequestId=key)
        return bb(target,args,text)

    monkeypatch.setattr(bb_conversation,'run_cli',run)
    with TestClient(create_app(config)) as client:
        for i, ident in enumerate(ids):
            assert post(client,'message',request_id=ident,text=f'private request {i}').json()['delivery']=='sent'
            if i != 1:
                message(f'update-{i}')
    event('turn/completed','shared')
    message('foreign','later')
    with TestClient(create_app(config)) as client:
        for i, ident in enumerate(ids):
            response = post(client, 'status', request_id=ident)
            assert response.status_code == 200, response.text
            assert 'private' not in response.text
            progress = response.json()['input_progress']
            assert progress['request_id']==ident and progress['turn_id']=='shared'
            assert progress['link']=='matching_input' and progress['outcome']=='unknown'
            assert progress['public_item_id'] == (None if i==1 else f'update-{i}')
        assert post(client, 'status', key='two', request_id=ids[0]).status_code == 404
        ambiguous = dict(rows[0],seq=len(rows)+1)
        rows.append(ambiguous)
        assert post(client,'status',request_id=ids[0]).json()['input_progress']['link']=='unconfirmed'
    assert sum(args[1]=='tell' for args,_ in bb.calls)==3


# spec: ANYM-993
def test_request_progress_keeps_unknown_delivery_unknown_without_searching_for_a_reply(backend):
    config, bb = backend
    bb.fail = True
    key = str(uuid.uuid4())
    with TestClient(create_app(config)) as client:
        assert post(client,'message',request_id=key,text='uncertain').json()['delivery']=='unknown'
        progress = post(client,'status',request_id=key).json()['input_progress']
        assert progress == {'request_id':key,'delivery':'unknown','link':'unconfirmed','outcome':'unknown'}
        assert len([args for args,_ in bb.calls if args[1]=='tell']) == 1


# spec: ANYM-993
def test_request_progress_does_not_guess_a_turn_for_queued_input(backend, monkeypatch):
    from deedkit_android import bb_conversation
    config, bb = backend

    def run(target, args, text=None):
        if args[1] == 'tell':
            return {'ok': True, 'delivery': 'queued', 'queuedMessage': {'id': 'q1'}}
        assert args[1] != 'log'
        return bb(target, args, text)

    monkeypatch.setattr(bb_conversation, 'run_cli', run)
    ident = str(uuid.uuid4())
    with TestClient(create_app(config)) as client:
        assert post(client, 'message', request_id=ident, text='Later').json()['queued_message_id'] == 'q1'
        status = post(client, 'status', request_id=ident).json()
        assert status['input_progress'] == dict(request_id=ident, delivery='queued',
                                                link='unconfirmed', outcome='unknown')


# spec: ANYM-993, ANYM-997
def test_task_only_principal_cannot_bypass_conversation_even_when_binding_is_absent(backend):
    config, bb = backend
    value = json.loads(config.read_text())
    value['principals'][0]['task_only'] = True
    config.write_text(json.dumps(value))
    headers = {'Authorization': 'Bearer one'}
    with TestClient(create_app(config)) as client:
        caps = client.post('/v1/capabilities', headers=headers, json={}).json()
        assert set(caps['tool_manifest']['names']) == {'task', 'capabilities', 'agent'}
        assert caps['input_schemas']['agent']['properties']['action']['enum'] == ['fetch', 'read_receipt']
        assert post(client, 'status').status_code == 200
        assert post(client, 'status', key='two').status_code == 404
        for bound in (True, False):
            if not bound:
                value.pop('bb_conversation')
                config.write_text(json.dumps(value))
            for op in ('observe', 'execute', 'download', 'upload', 'session', 'run_flow', 'courier_chat'):
                assert client.post('/v1/' + op, headers=headers, json={}).status_code == 403
            for action in ('start', 'get', 'reply', 'steer', 'stop', 'handoff'):
                response = client.post('/v1/agent', headers=headers, json={'action': action})
                assert response.status_code == 403
        assert post(client, 'status').status_code == 503
        assert not any(args[1] == 'tell' for args, _ in bb.calls)
