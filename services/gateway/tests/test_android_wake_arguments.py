"""A wake action has its own inputs even when the native agent supports many other actions."""

import json

import pytest
from starlette.testclient import TestClient

from test_android import setup
from test_android_agent import call


def conversation(tmp_path):
    app, calls = setup(tmp_path)
    path = tmp_path / 'policy.json'
    policy = json.loads(path.read_text())
    policy['profiles']['reader']['tools'] = ['android_task', 'android_agent', 'android_capabilities',
                                             'platform_call_tool', 'platform_search_tools']
    policy['revision'] += 1
    path.write_text(json.dumps(policy))
    return app, calls


# spec: ANYM-984, ANYM-993, ANYM-997
@pytest.mark.parametrize('action,extra,field,reason', [
    ('fetch', {'device_id': 'private-device'}, 'device_id', 'unknown_field'),
    ('fetch', {'wake_digest': 'a' * 64}, 'wake_digest', 'unknown_field'),
    ('fetch', {'request_id': 'private-id'}, 'request_id', 'unknown_field'),
    ('read_receipt', {}, 'wake_digest', 'required'),
    ('read_receipt', {'wake_digest': 'wrong'}, 'wake_digest', 'pattern'),
    ('read_receipt', {'wake_digest': 'b' * 64, 'device_id': 'private-device'}, 'device_id', 'unknown_field'),
])
def test_wake_refusal_names_only_inputs_of_this_action_on_all_routes(tmp_path, action, extra, field, reason):
    app, calls = conversation(tmp_path)
    args = dict(action=action, wake_id='private-wake', **extra)
    headers = {'Authorization': 'Bearer gateway-a', 'Accept': 'application/json, text/event-stream'}
    with TestClient(app) as client:
        rest = client.post('/v1/android_agent', json=args, headers=headers)
        assert rest.status_code == 422 and not calls
        body = rest.json()
        assert body['error'] == 'invalid_arguments' and body['next_action'] == 'check_parameters'
        assert [(f['field'], f['reason']) for f in body['field_errors']] == [(field, reason)]
        required = [{'name': 'action', 'type': 'string', 'values': [action]}, {'name': 'wake_id', 'type': 'string'}]
        if action == 'read_receipt':
            required.append({'name': 'wake_digest', 'type': 'string'})
        assert body['tool_fields'] == {'required': required, 'optional': []}
        assert not {'next', 'tool_list_stale', 'retry_after_seconds'} & body.keys()
        assert 'private-' not in rest.text
        direct = call(client, **args)
        compact = client.post('/mcp/compact', headers=headers, json={
            'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {
                'name': 'platform_call_tool', 'arguments': {'name': 'android_agent', 'arguments': args}}}).json()['result']
        for reply in (direct, compact):
            assert reply['isError'] and reply['structuredContent'] == body
        assert not calls


# spec: ANYM-984, ANYM-997
def test_fixing_the_named_field_preserves_wake_and_does_not_change_the_native_tool(tmp_path):
    app, calls = setup(tmp_path)
    args = dict(action='fetch', wake_id='opaque', device_id='extra')
    with TestClient(app) as client:
        refusal = call(client, **args)
        assert refusal.get('isError') and not calls
        del args[refusal['structuredContent']['field_errors'][0]['field']]
        assert not call(client, **args).get('isError')
        assert calls == [('android', 'agent', {'action': 'fetch', 'wake_id': 'opaque'})]
        handoff = dict(action='handoff', wake_id='other', wake_digest='a' * 64,
                       snapshot_digest='b' * 64, next_check_at=1999999999)
        assert not call(client, **handoff).get('isError')
        assert calls[-1] == ('android', 'agent', handoff)


# spec: ANYM-984, ANYM-993
def test_fetch_hints_only_suggest_fields_that_work_for_fetch(tmp_path):
    app, calls = conversation(tmp_path)
    with TestClient(app) as client:
        for wrong in ('session_ids', 'wake_digests', 'wake_ids'):
            body = call(client, action='fetch', **{wrong: 'private-wake'})['structuredContent']
            if wrong == 'wake_ids':
                assert body['use_instead'] == {'wake_ids': 'wake_id'}
            else:
                assert 'use_instead' not in body and body['tool_list_stale'] == 'likely'
        assert not calls
