"""Image discovery on a phone-only route and on one with access to originals."""

import json

import httpx
from jsonschema import Draft202012Validator
from starlette.testclient import TestClient

from agent_gateway.app import create_app
from test_android_capability_projection import backend_catalog
from test_files import setup as files
from test_module_selection import call, mcp


def phone_and_archive(tmp_path):
    policy = tmp_path / 'policy.json'
    files(tmp_path)
    permissions = json.loads(policy.read_text())
    phone, _, extra = backend_catalog(tmp_path)
    doc = json.loads(policy.read_text())
    doc['deployment']['modules'].append('messaging')
    doc['deployment']['backends'].update(permissions['deployment']['backends'])
    for field in ('credentials', 'grants'):
        doc['principals'][0][field].update(permissions['principals'][0][field])
    doc['profiles']['reader']['tools'] = [
        'android_task', 'android_capabilities', 'android_agent', 'messages_get_attachment',
        'platform_capabilities', 'platform_call_tool', 'platform_search_tools']
    policy.write_text(json.dumps(doc))
    extra['bb_conversation'] = {'enabled': True, 'images': True}
    requests = []
    scopes = ['read', 'download']

    def messaging(request):
        requests.append(request.url.path)
        assert request.url.path == '/v1/capabilities'
        return httpx.Response(200, json={'permissions': scopes})

    async def android(request):
        if request.url.path == '/internal/v1/bb-conversation-capabilities':
            return httpx.Response(200, json={**extra, 'permissions': ['android:control'],
                                            'tool_manifest': {'version': 1, 'names': ['task']}})
        assert request.url.path == '/v1/capabilities'
        return await phone.state.clients.transports['android'].handler(request)

    clients = {'android': httpx.MockTransport(android), 'messaging': httpx.MockTransport(messaging)}
    return create_app(policy, 'http://testserver', transports=clients), extra, requests, scopes


def check(client, path, *, images, originals):
    if path == '/mcp/compact':
        task = call(client, 'platform_search_tools', {'module': 'android', 'query': 'android_task',
                    'detail': 'full'}, path=path)['structuredContent']['tools'][0]
        caps = call(client, 'platform_call_tool', {'name': 'android_capabilities'}, path=path)
    else:
        listing = mcp(client, 'tools/list', path=path).json()['result']
        task = next(t for t in listing['tools'] if t['name'] == 'android_task')
        caps = call(client, 'android_capabilities', path=path)
    schema = task['inputSchema']
    assert 'receipt' in task['description'] and 'Never resend' in task['description']
    assert caps['structuredContent']['input_schemas']['task'] == schema
    Draft202012Validator.check_schema(schema)
    for field, expected in [('image_attachment_id', originals), ('image_base64', images), ('image_id', images)]:
        assert (field in schema['properties']) == expected
        assert (field in task['description']) == expected
        if not expected:
            assert field not in json.dumps(schema)
    assert ('image' in schema['properties']['action']['enum']) == images
    assert ('action=image' in task['description']) == images
    if path != '/mcp/compact':
        return listing['_meta']['deedkit.discovery']['catalog']


# spec: ANYM-1008, ANYM-452, ANYM-964
def test_task_images_follow_selected_modules_download_scope_and_live_backend(tmp_path):
    app, extra, reads, scopes = phone_and_archive(tmp_path)
    with TestClient(app) as client:
        check(client, '/mcp/modules/android', images=True, originals=False)
        assert reads == []
        path = '/mcp/modules/android,messaging'
        full = check(client, path, images=True, originals=True)
        info = call(client, 'platform_capabilities', {'module': 'android', 'since': 28}, path=path)
        assert info['structuredContent']['discovery']['catalog'] == full
        assert any(row['revision'] == 29 for row in info['structuredContent']['whats_new'])
        check(client, '/mcp/compact', images=True, originals=True)
        scopes.remove('download')
        limited = check(client, path, images=True, originals=False)
        check(client, '/mcp/compact', images=True, originals=False)
        extra['bb_conversation']['images'] = False
        text = check(client, path, images=False, originals=False)
        check(client, '/mcp/compact', images=False, originals=False)
        assert len({full, limited, text}) == 3
        scopes.append('download')
        extra['bb_conversation']['images'] = True
        assert check(client, path, images=True, originals=True) == full


# spec: ANYM-1008, ANYM-452
def test_android_only_attachment_error_keeps_module_refusal_and_explains_inline_limit(tmp_path):
    app, _, reads, _ = phone_and_archive(tmp_path)
    with TestClient(app) as client:
        response = call(client, 'android_task', {
            'action': 'message', 'text': 'Check this picture', 'device_id': 'home',
            'request_id': 'f4da9621-05b6-4056-877c-875040c4d727', 'image_attachment_id': 'synthetic',
        }, path='/mcp/modules/android')
        assert response['isError'] and not reads
        body = response['structuredContent']
        assert body['error'] == 'module_not_selected'
        assert 'image_base64' in body['hint'] and '256 KiB' in body['hint']
        assert '/mcp/modules/android,messaging' in body['hint']
        assert 'synthetic' not in body['hint']


# spec: ANYM-1008, ANYM-951
def test_mixed_native_profile_preserves_session_schema_and_projects_bb_task_only(tmp_path):
    app, extra, _, _ = phone_and_archive(tmp_path)
    path = tmp_path / 'policy.json'
    doc = json.loads(path.read_text())
    doc['profiles']['reader']['tools'].append('android_session')
    doc['revision'] += 1
    path.write_text(json.dumps(doc))
    with TestClient(app) as client:
        route = '/mcp/modules/android'
        available = mcp(client, 'tools/list', path=route).json()['result']
        schemas = {tool['name']: tool['inputSchema'] for tool in available['tools']}
        caps = call(client, 'android_capabilities', path=route)['structuredContent']['input_schemas']
        assert caps['session'] == extra['input_schemas']['session'] == schemas['android_session']
        assert caps['task'] == schemas['android_task']
        assert 'image_base64' in caps['task']['properties']
        assert 'image_attachment_id' not in caps['task']['properties']
