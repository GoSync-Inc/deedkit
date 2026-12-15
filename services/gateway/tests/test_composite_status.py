"""Recovery of a composite send can only suggest reading the same scoped receipt."""
import json

import httpx
import pytest
from starlette.testclient import TestClient

from test_module_selection import call, mcp
from test_send_guard_relay import HEADERS, SEND, setup

STATUS = 'messages_get_send_status'
SEND_TOOL = 'messages_send'
ROUTE = '/mcp/modules/messaging'
TOKEN = 'synthetic-confirmation-reference'
TOOLS = [STATUS, SEND_TOOL, 'platform_search_tools', 'platform_call_tool']


def manifest():
    return {'names': ['messages_send', 'get_send_status'], 'composite_receipts': True}


# spec: ANYM-546, ANYM-544, ANYM-205
@pytest.mark.parametrize('hidden', ['status', 'send', 'legacy', 'none'])
def test_composite_status_is_discovered_and_admitted_only_for_compatible_callers(tmp_path, hidden):
    tools = [t for t in TOOLS if t != {'send': SEND_TOOL, 'status': STATUS}.get(hidden)]
    caps = None if hidden == 'legacy' else manifest()
    app, seen = setup(tmp_path, ('send',), tools=tools, manifest=caps)
    supported = hidden == 'none'
    with TestClient(app) as client:
        listing = mcp(client, 'tools/list', path=ROUTE).json()['result']['tools']
        cards = {t['name']: t for t in listing}
        for name in [SEND_TOOL, STATUS]:
            compact = call(client, 'platform_search_tools', {'query': name, 'detail': 'full'}, path='/mcp/compact')
            rows = compact['structuredContent']['tools']
            if name not in tools:
                assert not rows and name not in cards
                continue
            assert rows[0]['inputSchema'] == cards[name]['inputSchema']
            assert rows[0]['description'] == cards[name]['description']
            assert ('parent_request_id' in rows[0]['description']) is supported
        if STATUS in cards:
            fields = cards[STATUS]['inputSchema']['properties']
            assert ('parent_request_id' in fields) is supported and ('confirm_token' in fields) is supported
        if caps:
            caps.pop('composite_receipts')  # a rollback after listing
        response = client.post('/v1/' + STATUS, json={'confirm_token': TOKEN}, headers=HEADERS)
        assert response.is_error and not seen and TOKEN not in response.text


# spec: ANYM-546, ANYM-544, ANYM-160
@pytest.mark.parametrize('selector', ['request_id', 'confirm_token', 'both'])
def test_lost_composite_reply_gives_a_read_only_pointer_without_echoing_the_token(tmp_path, selector):
    def backend(path, args):
        if path == '/v1/get_send_status':
            return httpx.Response(200, json={'admission': 'recorded', 'delivery': 'unknown'})
        raise httpx.ReadTimeout('synthetic timeout')

    app, seen = setup(tmp_path, ('send',), tools=TOOLS, manifest=manifest(), answer=backend)
    args = {} if selector == 'confirm_token' else {'request_id': SEND['request_id']}
    if selector != 'request_id':
        args['confirm_token'] = TOKEN
    with TestClient(app) as client:
        error = call(client, SEND_TOOL, args, path=ROUTE)['structuredContent']
        assert error['error'] == 'mutation_outcome_unknown' and error['automatic_retry'] is False
        assert TOKEN not in json.dumps(error)
        step = error['next_call']
        assert step['tool'] == STATUS
        if 'confirm_token' in args:
            assert step['caller_supplies'] == ['confirm_token'] and step['arguments'] == {}
            lookup = {'confirm_token': TOKEN}
        else:
            lookup = {'parent_request_id': args['request_id']}
            assert step['arguments'] == lookup and not step['caller_supplies']
        result = call(client, STATUS, lookup, path=ROUTE)
        assert result['structuredContent']['admission'] == 'recorded'
    assert [p for p, _ in seen] == ['/v1/messages_send', '/v1/get_send_status']
    assert seen[-1][1] == lookup


# spec: ANYM-546, ANYM-544, ANYM-205
@pytest.mark.parametrize('case', ['preview', 'legacy', 'hidden'])
def test_no_composite_receipt_hint_without_a_live_send_and_a_visible_read(tmp_path, case):
    def timeout(path, args):
        raise httpx.ReadTimeout('synthetic timeout')

    tools = [name for name in TOOLS if case != 'hidden' or name != STATUS]
    app, seen = setup(tmp_path, ('send',), tools=tools, manifest=None if case == 'legacy' else manifest(),
                      answer=timeout)
    args = {'request_id': SEND['request_id'], 'dry_run': case == 'preview'}
    with TestClient(app) as client:
        result = call(client, SEND_TOOL, args, path=ROUTE)
    assert result['isError'] and len(seen) == 1
    assert 'next_call' not in result['structuredContent'] and STATUS not in json.dumps(result)


# spec: ANYM-546, ANYM-160, ANYM-205
@pytest.mark.parametrize('direct', [{'request_id': SEND['request_id']}, {'send_id': 'send_' + 'a' * 32}])
def test_direct_receipt_survives_backend_rollback_with_null_composite_fields(tmp_path, direct):
    caps = manifest()
    app, seen = setup(tmp_path, ('send',), tools=TOOLS, manifest=caps)
    with TestClient(app) as client:
        cards = mcp(client, 'tools/list', path=ROUTE).json()['result']['tools']
        status = next(card for card in cards if card['name'] == STATUS)
        assert 'parent_request_id' in status['inputSchema']['properties']
        caps.pop('composite_receipts')
        # A client built from the earlier schema can serialize unused selectors as null.
        args = {**direct, 'confirm_token': None, 'parent_request_id': None}
        assert not call(client, STATUS, args, path=ROUTE)['isError']
        assert not call(client, 'platform_call_tool', {'name': STATUS, 'arguments': args},
                        path='/mcp/compact')['isError']
        assert client.post('/v1/' + STATUS, json=args, headers=HEADERS).status_code == 200
        denied = client.post('/v1/' + STATUS, json={**args, 'confirm_token': TOKEN}, headers=HEADERS)
        assert denied.is_error
    assert seen == [('/v1/get_send_status', direct)] * 3
