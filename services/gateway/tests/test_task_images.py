"""Exercise the same MCP tool for goals, permissioned file transfer and shared pictures."""
import base64
import hashlib
import json
import uuid

import httpx
from starlette.testclient import TestClient

from agent_gateway.app import create_app
from test_android import setup
from test_bb_conversation_bridge import task
from test_files import setup as file_backend

PNG = b'\x89PNG\r\n\x1a\nsynthetic'
JPEG = b'\xff\xd8\xffsynthetic'


# spec: ANYM-1008
def test_authorized_original_crosses_to_bb_without_bearer_link_and_returns_native_image(tmp_path):
    setup(tmp_path)
    policy = tmp_path / 'policy.json'
    original = json.loads(policy.read_text())
    archive, _, raw, reads = file_backend(tmp_path, original=PNG)
    grants = json.loads(policy.read_text())
    original['deployment']['backends'].update(grants['deployment']['backends'])
    original['deployment']['modules'].append('messaging')
    for field in ['credentials', 'grants']:
        original['principals'][0][field].update(grants['principals'][0][field])
    original['profiles']['reader']['tools'] = ['android_task', 'messages_get_attachment']
    policy.write_text(json.dumps(original))
    calls = []

    def android(request):
        if request.url.path.endswith('capabilities'):
            return httpx.Response(200, json={'permissions': ['android:control'],
                'tool_manifest': {'version': 1, 'names': ['task']}, 'bb_conversation': {'enabled': True, 'images': True}})
        args = json.loads(request.content)
        calls.append(args)
        if args['action'] == 'image':
            return httpx.Response(200, json={'image_id': args['image_id'], 'image': {
                'mime_type': 'image/jpeg', 'data': base64.b64encode(JPEG).decode()}})
        return httpx.Response(200, json={'delivery': 'sent'})

    app = create_app(policy, 'http://testserver', transports={'android': httpx.MockTransport(android),
        'messaging': archive.state.clients.transports['messaging']})
    args = dict(text='Compare photo', request_id=str(uuid.uuid4()), image_attachment_id='file-a')
    with TestClient(app) as client:
        response = task(client, 'message', **args)
        assert not response.get('isError'), response
        assert base64.b64decode(calls[0]['image_base64']) == raw
        assert 'image_attachment_id' not in calls[0] and 'download' not in str(calls[0])
        assert any(r.method == 'GET' for r in reads)
        result = task(client, 'image', image_id='c'*64)
        text, picture = result['content']
        assert picture['type'] == 'image' and picture['mimeType'] == 'image/jpeg'
        assert base64.b64decode(picture['data']) == JPEG
        assert result['structuredContent']['image']['sha256'] == hashlib.sha256(JPEG).hexdigest()
        assert picture['data'] not in text['text']
        original['profiles']['reader']['tools'].remove('messages_get_attachment')
        original['revision'] += 1
        policy.write_text(json.dumps(original))
        assert task(client, 'message', **args)['isError']
        assert task(client, 'message', **args, image_base64='YWJj')['isError']
        assert task(client, 'status', image_id='b'*64)['isError']
        assert len(calls) == 2
        inline = base64.b64encode(PNG + b'x'*99000).decode()
        assert not task(client, 'message', text='inline', request_id=str(uuid.uuid4()), image_base64=inline).get('isError')
        assert calls[-1]['image_base64'] == inline
