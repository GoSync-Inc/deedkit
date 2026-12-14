"""Native MCP images for Android observations and explicit conversation shares."""

import base64
import asyncio
import binascii
import hashlib
import json

from mcp.types import ImageContent, TextContent

from ..catalog import CATALOG, scopes_met
from ..policy import Denied

IMAGE_LIMIT = 16 * 1024 * 1024
ENCODED_LIMIT = ((IMAGE_LIMIT + 2) // 3) * 4


def caller_capabilities(result):
    """Project MCP orientation from Dispatch's effective tools, never the backend's larger catalog."""
    operations = {CATALOG[name]['operation'] for name in result.get('gateway_tools', [])
                  if name in CATALOG and CATALOG[name]['module'] == 'android'}
    result = dict(result)
    if isinstance(result.get('input_schemas'), dict):
        result['input_schemas'] = {name: schema for name, schema in result['input_schemas'].items()
                                   if name in operations}
    if 'execute' not in operations:
        result.pop('adb_commands', None)
    if 'maestro' not in operations:
        result.pop('maestro', None)
    if 'agent' not in operations:
        result.pop('agent', None)
    if not operations & {'maestro', 'run_flow'}:
        result.pop('ui', None)
    elif isinstance(result.get('ui'), dict):
        ui = dict(result['ui'])
        for field in ('reference_tool', 'batch_tool'):
            if ui.get(field) not in result['gateway_tools']:
                ui.pop(field, None)
        result['ui'] = ui
    return result


async def has_originals(dispatch, snapshot, agent, selected):
    """When showing just Android, check the one cross-module permission on a combined route."""
    if selected is not None and 'messaging' not in selected:
        return False
    names = dispatch.policy.visible(snapshot, agent)
    name = 'messages_get_attachment'
    if 'android_task' not in names or name not in names:
        return False
    try:
        caps = await dispatch.backend_capabilities(snapshot, agent, 'messaging', admission=True)
    except Denied:
        return False
    return (scopes_met(CATALOG[name], caps['permissions'])
            and dispatch.implemented(CATALOG[name], snapshot, agent, caps))


async def task_image(dispatch, key, args, route, caps):
    """Never accept remote URLs. Resolve attachment IDs with the same caller and module selection."""
    args = {k: v for k, v in args.items() if v is not None or k not in ('image_base64', 'image_attachment_id', 'image_id')}
    if not any(field in args for field in ('image_base64', 'image_attachment_id', 'image_id')):
        return args
    if (caps.get('bb_conversation') or {}).get('images') is not True:
        raise Denied('conversation_images_unavailable', 409)
    if 'image_attachment_id' in args:
        args = dict(args)
        try:
            grant = await dispatch.call(key, 'messages_get_attachment',
                                        {'attachment_id': args.pop('image_attachment_id')}, route)
        except Denied as error:
            if error.code in ('module_not_selected', 'not_found_or_forbidden'):
                error.detail = {'error': error.code, **(getattr(error, 'detail', None) or {}),
                    'hint': 'For image_attachment_id use /mcp/modules/android,messaging with original access. '
                            'On Android alone, attach one PNG/JPEG via image_base64 (256 KiB).'}
            raise
        args['image_base64'] = base64.b64encode(await dispatch.tickets.task_image(grant)).decode('ascii')
    elif 'image_base64' in args:
        try:
            if len(base64.b64decode(args['image_base64'], validate=True)) > 262144:
                raise ValueError
        except ValueError:
            raise Denied('invalid_task_image', 422) from None
    return args


def content(name, result):
    if name == 'android_capabilities':
        result = caller_capabilities(result)
    if name not in {"android_observe", "android_task"} or "image" not in result:
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, separators=(",", ":")))], result
    picture = result["image"]
    try:
        mime = picture.get("mime_type") if isinstance(picture, dict) else None
        jpeg = name == 'android_task' and mime == 'image/jpeg'
        if not jpeg and mime != "image/png":
            raise ValueError
        encoded = picture["data"]
        if not isinstance(encoded, str) or len(encoded) > ENCODED_LIMIT:
            raise ValueError
        data = base64.b64decode(encoded, validate=True)
        if not data.startswith(b"\xff\xd8\xff" if jpeg else b"\x89PNG\r\n\x1a\n") or len(data) > IMAGE_LIMIT:
            raise ValueError
    except (KeyError, ValueError, binascii.Error):
        raise Denied("invalid_android_image", 502) from None
    structured = {**result, "image": {"mime_type": mime, "bytes": len(data),
                                     "sha256": hashlib.sha256(data).hexdigest(),
                                     **{key: picture[key] for key in ("width", "height") if key in picture}}}
    return [TextContent(type="text", text=json.dumps(structured, ensure_ascii=False, separators=(",", ":"))),
            ImageContent(type="image", mimeType=mime, data=encoded)], structured


async def wake_step(dispatch, *, wait=False):
    """Bounded metadata producer. Root-configured routes/credentials only; no subscription/provider ACK."""
    from ..android_wake_bridge import Route, step
    snapshot = dispatch.policy.load()
    # A blocked device must never hold up a second route.
    wait = wait and sum(b['enabled'] for b in snapshot.get('android_wakes', [])) == 1
    statuses = []
    for binding in snapshot.get('android_wakes', []):
        route = Route(**{k: binding[k] for k in ('owner_id', 'device_id', 'source_id', 'auth_epoch', 'enabled')})
        if not route.enabled:
            statuses.append({'status': 'unavailable', 'reason': 'android_wake_paused'})
            continue
        actor = next(p for p in snapshot['principals'] if p['id'] == binding['principal_id'])

        def admit():
            current, principal, _ = dispatch.policy.authorize_digest(actor['key_sha256'], 'android_agent')
            if (current['revision'] != snapshot['revision'] or binding not in current.get('android_wakes', [])
                    or principal['id'] != binding['principal_id']):
                raise Denied('policy_changed', 409)
            if any(module not in principal['credentials'] for module in ('android', 'messaging')):
                raise Denied('android_wake_credentials_unavailable', 503)
            return current, principal

        async def call(module, operation, body):
            current, principal = admit()
            key = dispatch.call_credential(current, principal, module)
            try:
                result = await dispatch.clients.call(module, operation, key, body)
            except Denied:
                raise OSError('android_wake_backend_unconfirmed') from None
            admit()  # no policy/key snapshot survives an await
            return result

        async def read_source(after, limit):
            return await call('android', 'order_source', {'device_id': route.device_id,
                'source_id': route.source_id, 'auth_epoch': route.auth_epoch, 'after': after, 'limit': limit,
                **({'wait_s': 29} if wait else {})})

        try:
            async with asyncio.timeout(35 if wait else 10):
                statuses.append(await step(route,
                    read_cursor=lambda device: call('messaging', 'android-wakes/state', {'device_id': device}),
                    read_source=read_source,
                    stage=lambda body: call('messaging', 'android-wakes/stage', body),
                    receipt=lambda wake: call('messaging', 'android-wakes/receipt', {'wake_id': wake})))
        except (Denied, OSError, ValueError):
            statuses.append({'status': 'held', 'reason': 'android_wake_admission_or_receipt_unconfirmed'})
    return statuses


async def wake_loop(dispatch, status):
    """One task owned by the existing gateway lifespan; bounded reads, no native or phone process."""
    while True:
        started = asyncio.get_running_loop().time()
        try:
            status[:] = await wake_step(dispatch, wait=True)
        except (Denied, OSError, ValueError):
            status[:] = [{'status': 'held', 'reason': 'android_wake_policy_unavailable'}]
        # Old Android hosts ignore the query parameter. Empty reads still run at most once per
        # period. After a confirmed cursor advance, drain the next page without a 30 s gap.
        elapsed = asyncio.get_running_loop().time() - started
        staged = any(row.get('status') == 'staged' for row in status)
        await asyncio.sleep(0 if staged else max(0, 30 - elapsed))
