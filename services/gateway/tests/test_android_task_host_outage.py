"""android_task while the Android host is down: the failure names the host and leaves the task state unknown."""
import hashlib
import json
import uuid

import httpx
from starlette.testclient import TestClient

from agent_gateway.app import create_app
from test_policy import config
from test_transport import rpc


def outage_app(tmp_path, failure, requests):
    def backend(request):
        requests.append(request.url.path)
        raise failure

    value = config()
    key = tmp_path / 'android.key'
    key.write_text('backend-key')
    key.chmod(0o600)
    value['deployment'] = {'modules': ['android'], 'backends': {'android': {'url': 'http://android'}}}
    value['profiles']['reader']['tools'] = ['platform_capabilities', 'android_task']
    actor = value['principals'][0]
    actor['grants']['android'] = ['android:read', 'android:control']
    actor['credentials'] = {'android': {'key_file': str(key), 'key_sha256': hashlib.sha256(b'backend-key').hexdigest()}}
    policy = tmp_path / 'policy.json'
    policy.write_text(json.dumps(value))
    policy.chmod(0o600)
    return create_app(policy, 'http://testserver', transports={'android': httpx.MockTransport(backend)})


# spec: ANYM-993
def test_unreachable_android_host_names_the_cause_and_leaves_the_task_state_unknown(tmp_path):
    for failure, reason in ((httpx.ConnectError('synthetic host down'), 'backend_connection_failed'),
                            (httpx.ReadTimeout('synthetic host stalled'), 'gateway_timeout')):
        requests = []
        calls = [{'action': 'status'}, {'action': 'result'}, {'action': 'receipt', 'request_id': str(uuid.uuid4())},
                 {'action': 'message', 'request_id': str(uuid.uuid4()), 'text': 'Synthetic goal'}]
        with TestClient(outage_app(tmp_path, failure, requests)) as client:
            answers = [rpc(client, 'tools/call', {'name': 'android_task', 'arguments': {'device_id': 'home', **args}})
                       .json()['result'] for args in calls]
        for answer in answers:
            assert answer['isError'], answer
            value = answer['structuredContent']
            assert value['error'] == 'backend_unavailable' and value['phase'] == 'capabilities'
            assert value['reason'] == reason and value['operation_sent'] is False
            assert value['component'] == 'android_host' and value['task_state'] == 'unknown'
            assert 'not a task failure' in value['hint'] and 'never resend' in value['hint']
        assert requests == ['/internal/v1/bb-conversation-capabilities'] * len(calls)
