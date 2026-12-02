"""Connect failures through the managed run/result path using a local synthetic app-server."""
import json

import pytest

from agent_harness import Service
from test_codex_session import calls, live_host


# spec: ANYM-993
@pytest.mark.parametrize(('method', 'fault', 'cause', 'rpc_code'), [
    ('initialize', 'raise SystemExit(17)', 'eof', None),
    ('thread/start', "print('PRIVATE_INVALID_FRAME', flush=True); continue", 'JSONDecodeError', None),
    ('thread/resume', "emit(id=message['id'], error=dict(code=-32600, message='PRIVATE_RPC_BODY')); continue",
     'rpc_error', -32600),
], ids=['initialize-eof', 'start-invalid-frame', 'resume-rpc-refused'])
def test_connect_failure_is_diagnosed_before_cleanup_without_replaying_the_turn(tmp_path, method, fault, cause, rpc_code):
    config, record = live_host(tmp_path)
    lease = None
    if method == 'thread/resume':
        with Service(config) as service:
            lease = service.lease()
            previous = service.finished(service.start(lease)['request_id'])
            assert previous['state'] == 'succeeded'
    binary = tmp_path / 'codex'
    hook = "    if method == 'initialize':"
    script = binary.read_text()
    assert script.count(hook) == 1
    binary.write_text(script.replace(hook, f"    if method == {method!r}:\n        {fault}\n" + hook))
    before = len(calls(record))
    with Service(config) as service:
        result = service.finished(service.start(lease or service.lease())['request_id'])
        assert result['error'] == 'native_session_failed'
        evidence = result['native_session']['connect_failure']
        assert evidence['phase'] == method
        assert evidence['reason'] == cause
        assert evidence['rpc_code'] == rpc_code
        # At stdout EOF asyncio may not yet have reaped the process. Never report the cleanup signal.
        assert evidence['exit_status'] in ((None, 17) if cause == 'eof' else (None,))
        assert 'PRIVATE_' not in json.dumps(result)
        assert 'turn/start' not in [r['message'].get('method') for r in calls(record)[before:]]
