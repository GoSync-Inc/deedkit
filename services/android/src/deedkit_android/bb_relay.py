"""Import completed public BB messages from the explicitly bound phone conversation."""
import asyncio
import hashlib
import json
import uuid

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
    rows = conversation._run(['thread', 'log', target.thread_id, '--after-seq', str(after), '--limit', '64', '--json'])
    authorize()
    if not isinstance(rows, list) or len(rows) > 64:
        raise Refused('bb_log_invalid')
    previous = after
    for row in rows:
        if (not isinstance(row, dict) or row.get('threadId') != target.thread_id
                or type(row.get('seq')) is not int or row['seq'] <= previous):
            raise Refused('bb_log_invalid')
        previous = row['seq']
    return rows


def record(control, principal, target, key, event):
    data, scope = event.get('data') or {}, event.get('scope') or {}
    item = data.get('item') or {}
    if (event.get('type') != 'item/completed' or item.get('type') != 'agentMessage'
            or scope.get('kind') != 'turn' or not isinstance(item.get('text'), str) or not item['text'].strip()):
        return
    created = event['createdAt'] / 1000
    expires = created + control.feed.lifetime_s
    if expires <= control.events.clock():
        return
    owner, device, thread = principal.id, target.device_id, target.thread_id
    turn, item_id, provider = scope['turnId'], item['id'], data['providerThreadId']
    identity = document([key, control.source_id, control.auth_epoch, provider, turn, item_id])
    wake = str(uuid.uuid5(uuid.NAMESPACE_URL, 'deedkit-bb-message:' + identity))
    order = 'obligation:' + wake
    db = control.events.db
    if db.execute('SELECT 1 FROM android_order_wakes WHERE wake_id=?', (wake,)).fetchone():
        return
    origin = dict(source='bb_conversation', task_id=thread, request_id=turn, binding=key,
                  native_thread_id=provider, native_turn_id=turn, item_id=item_id)
    control.events._authorize(principal, dict(owner=owner, device_id=device, task_id=thread, provider_order_id=None,
                                             source_id=control.source_id, auth_epoch=control.auth_epoch))
    db.execute('''INSERT INTO android_order_obligations
        (owner,order_id,device_id,source_id,auth_epoch,original_request_id,native_thread_id,native_turn_id,
         state_json,task_id,origin_json,task_only) VALUES(?,?,?,?,?,?,?,?,'{}',?,?,1)''',
        (owner,order,device,control.source_id,control.auth_epoch,turn,provider,turn,thread,document(origin)))
    payload = dict(source='bb_conversation', message=item['text'], reply_tool='android_task', reply_action='message',
                   item_id=item_id, native_turn_id=turn, expires_at=expires)
    db.execute('''INSERT INTO android_order_wakes
        (wake_id,owner,order_id,device_id,kind,target,principal,through,revision,payload,
         original_request_id,native_thread_id,native_turn_id) VALUES(?,?,?,?,'status','grok',?,0,1,?,?,?,?)''',
        (wake,owner,order,device,owner,json.dumps(payload, ensure_ascii=False),turn,provider,turn))
    return True


async def refresh(configuration, authorization, principal, device, directory, control):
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
    # Tool output and text deltas can fill a page. Drain a bounded burst before the next gateway tick.
    for _ in range(8):
        rows = await asyncio.to_thread(read_page, configuration, authorization, target, directory, after)
        if not rows:
            return False
        _, current = bb_conversation.binding(configuration, authorization, device)
        if current != target:
            raise Refused('conversation_binding_changed')
        with control.events.tx():
            visible = False
            for event in rows:
                if record(control, principal, target, key, event):
                    visible = True
            after = rows[-1]['seq']
            db.execute('''INSERT INTO android_bb_relay_cursor VALUES(?,?) ON CONFLICT(stream) DO UPDATE
                          SET seq=max(seq,excluded.seq)''', (stream, after))
        if visible or len(rows) < 64:
            return visible
    return False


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
