"""Import completed public BB messages from the explicitly bound phone conversation."""
import asyncio
import hashlib
import http.client
import json
import threading
import uuid
from urllib.parse import quote, urlsplit

from . import bb_conversation
from .config import Refused
from .order_events import document


def binding_key(target):
    return hashlib.sha256(document([target.principal_id, target.device_id, target.host_id, target.project_id,
                                    target.environment_id, target.workspace, target.thread_id]).encode()).hexdigest()


def read_page(configuration, authorization, target, directory, after):
    def authorize():
        _, current = bb_conversation.binding(configuration, authorization, target.device_id)
        if current != target:
            raise Refused('conversation_binding_changed')

    conversation = bb_conversation.Conversation(target, directory, authorize)
    conversation._metadata()
    return conversation.log_page(after)


def record(control, principal, target, key, event):
    item = bb_conversation.public_message(event)
    if item is None:
        return
    scope = event['scope']
    created = event['createdAt'] / 1000
    expires = created + control.feed.lifetime_s
    if expires <= control.events.clock():
        return
    owner, device, thread = principal.id, target.device_id, target.thread_id
    turn, item_id = scope['turnId'], item['id']
    identity = document([key, control.source_id, control.auth_epoch, thread, turn, item_id])
    wake = str(uuid.uuid5(uuid.NAMESPACE_URL, 'deedkit-bb-message:' + identity))
    order = 'obligation:' + wake
    db = control.events.db
    if db.execute('SELECT 1 FROM android_order_wakes WHERE wake_id=?', (wake,)).fetchone():
        return
    origin = dict(source='bb_conversation', task_id=thread, request_id=turn, binding=key,
                  native_thread_id=thread, native_turn_id=turn, item_id=item_id)
    control.events._authorize(principal, dict(owner=owner, device_id=device, task_id=thread, provider_order_id=None,
                                             source_id=control.source_id, auth_epoch=control.auth_epoch))
    db.execute('''INSERT INTO android_order_obligations
        (owner,order_id,device_id,source_id,auth_epoch,original_request_id,native_thread_id,native_turn_id,
         state_json,task_id,origin_json,task_only) VALUES(?,?,?,?,?,?,?,?,'{}',?,?,1)''',
        (owner,order,device,control.source_id,control.auth_epoch,turn,thread,turn,thread,document(origin)))
    payload = dict(source='bb_conversation', message=item['text'], reply_tool='android_task', reply_action='message',
                   item_id=item_id, native_turn_id=turn, expires_at=expires)
    db.execute('''INSERT INTO android_order_wakes
        (wake_id,owner,order_id,device_id,kind,target,principal,through,revision,payload,
         original_request_id,native_thread_id,native_turn_id) VALUES(?,?,?,?,'status','grok',?,0,1,?,?,?,?)''',
        (wake,owner,order,device,owner,json.dumps(payload, ensure_ascii=False),turn,thread,turn))
    return True


# Only a hint. The pinned CLI is still the sole source of events, text and sequence.
# A cancelled HTTP request may leave its bounded blocking read running in a thread.
_waiting = threading.BoundedSemaphore(1)


def wait_for_completion(target, after, wait_ms):
    """Wait on the configured loopback BB server without forwarding credentials or following redirects."""
    if not _waiting.acquire(blocking=False):
        return False
    try:
        connection = http.client.HTTPConnection('127.0.0.1', urlsplit(target.server_url).port,
                                                timeout=wait_ms / 1000 + 0.5)
        try:
            thread = quote(target.thread_id, safe='')
            connection.request('GET', f'/api/v1/threads/{thread}/events/wait'
                               f'?type=item%2Fcompleted&afterSeq={after}&waitMs={wait_ms}')
            with connection.getresponse() as response:
                return response.status == 200
        finally:
            connection.close()
    except (OSError, ValueError, http.client.HTTPException):
        return False  # Old or unavailable BB server. Keep periodic journal reconciliation.
    finally:
        _waiting.release()


async def refresh(configuration, authorization, principal, device, store, control, *, wait=False):
    target = configuration.read().bb_conversation
    if (target is None or target.relay_after_seq is None or target.principal_id != principal.id
            or target.device_id != device or 'android:control' not in principal.permissions):
        return
    key = binding_key(target)
    stream = document([key, control.source_id, control.auth_epoch])
    db = control.events.db
    db.execute('CREATE TABLE IF NOT EXISTS android_bb_relay_cursor (stream TEXT PRIMARY KEY, seq INTEGER NOT NULL)')
    stored = db.execute('SELECT seq FROM android_bb_relay_cursor WHERE stream=?', (stream,)).fetchone()
    after = max(target.relay_after_seq, stored[0] if stored else 0)
    deadline = asyncio.get_running_loop().time() + 29 if wait else 0
    signalled = False
    # Tool output and text deltas can fill a page. Drain a bounded burst before the next gateway tick.
    for page in range(8):
        rows = await asyncio.to_thread(read_page, configuration, authorization, target, store.directory, after)
        store.bb_progress.observe(target, after, rows)
        principal, current = bb_conversation.binding(configuration, authorization, device)
        if current != target or 'android:read' not in principal.permissions:
            raise Refused('conversation_binding_changed')
        if not rows and signalled:
            return False  # Unsupported cursor or stale hint. Never spin on a historical event.
        if rows:
            signalled = False
            after, visible = commit_page(control, principal, target, key, stream, rows)
            if visible:
                return True
            if len(rows) == bb_conversation.LOG_PAGE:
                continue
        remaining = int((deadline - asyncio.get_running_loop().time()) * 1000)
        if page == 7 or remaining <= 0:
            return False
        signalled = await asyncio.to_thread(wait_for_completion, target, after, remaining)
        if not signalled:
            return False
    return False


def commit_page(control, principal, target, key, stream, rows):
    db = control.events.db
    with control.events.tx():
        visible = False
        for event in rows:
            if record(control, principal, target, key, event):
                visible = True
        after = rows[-1]['seq']
        db.execute('''INSERT INTO android_bb_relay_cursor VALUES(?,?) ON CONFLICT(stream) DO UPDATE
                      SET seq=max(seq,excluded.seq)''', (stream, after))
    return after, visible


def fetched(configuration, principal, control, content):
    meta, origin = content['metadata'], content['origin']
    target = configuration.read().bb_conversation
    if (not target or target.relay_after_seq is None or target.principal_id != principal.id
            or 'android:control' not in principal.permissions or meta['device_id'] != target.device_id
            or origin['binding'] != binding_key(target)):
        raise Refused('not_found', 404)
    digest = hashlib.sha256(json.dumps(content, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    read = control.events.db.execute("""SELECT 1 FROM android_order_feed_receipts
        WHERE wake_id=? AND kind='read' AND principal=?""", (meta['wake_id'], principal.id)).fetchone()
    return content | {'wake_digest': digest, 'read_receipt': {'state': 'recorded' if read else 'not_recorded'}}
