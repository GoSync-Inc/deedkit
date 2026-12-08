"""Caller-visible silence uses only the current BB turn's public updates."""
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient

from deedkit_android import bb_conversation
from deedkit_android.app import create_app
from test_bb_conversation_http import TARGET, backend, post  # noqa: F401


# spec: ANYM-993
def test_active_silence_and_idle_transition_through_status_and_result(backend, monkeypatch):  # noqa: F811
    config, bb = backend
    now = int(time.time() * 1000)
    monkeypatch.setattr(bb_conversation, 'time', SimpleNamespace(time_ns=lambda: now * 1_000_000))
    updated = now - 1_200_000
    rows = []

    def event(kind, seconds, turn='current', item=None):
        rows.append(dict(seq=len(rows) + 1, threadId=TARGET['thread_id'], type=kind,
                         scope=dict(kind='turn', turnId=turn), createdAt=now-seconds*1000,
                         data={'item': item} if item else {}))

    event('turn/started', 1200)
    event('item/completed', 720, item={'type': 'agentMessage', 'text': 'Checking stock'})
    event('item/completed', 700, item={'type': 'reasoning', 'text': 'Internal notes'})
    idle_during_log = False

    def run(target, args, text=None):
        if args[1] == 'log':
            if idle_during_log:
                bb.status = 'idle'
            after = int(args[args.index('--after-seq') + 1])
            return [row for row in rows if row['seq'] > after][:int(args[args.index('--limit') + 1])]
        value = bb(target, args, text)
        if args[1] == 'show':
            value['thread']['updatedAt'] = updated
        return value

    monkeypatch.setattr(bb_conversation, 'run_cli', run)
    with TestClient(create_app(config)) as client:
        result = post(client, 'status').json()
        assert result['public_update_age_s'] == 720
        assert result['public_update_overdue'] is True
        assert 'Internal notes' not in str(result) and 'Checking stock' not in str(result)
        event('item/completed', 600, item={'type': 'agentMessage', 'text': 'Still checking'})
        assert post(client, 'status').json()['public_update_overdue'] is True
        event('item/completed', 599, item={'type': 'agentMessage', 'text': 'Cart ready'})
        result = post(client, 'result').json()
        assert result['public_update_overdue'] is False and result['result'] is None

        idle_during_log = True
        result = post(client, 'status').json()
        assert result['status'] == 'idle' and result.get('public_update_overdue') is None
        idle_during_log = False
        bb.status = 'active'
        updated = now
        event('turn/completed', 1)
        event('turn/started', 0, turn='next')
        result = post(client, 'status').json()
        assert result['public_update_age_s'] == 0 and result['public_update_overdue'] is False


# spec: ANYM-993
def test_status_catches_up_without_guessing_and_resets_across_unseen_idle(backend, monkeypatch):  # noqa: F811
    config, bb = backend
    now = int(time.time() * 1000)
    monkeypatch.setattr(bb_conversation, 'time', SimpleNamespace(time_ns=lambda: now * 1_000_000))
    updated = now - 900_000
    rows = [dict(seq=n+1, threadId=TARGET['thread_id'], type='turn/started' if n == 0 else 'item/delta',
                 scope=dict(kind='turn', turnId='task'), data={}, createdAt=updated)
            for n in range(bb_conversation.LOG_PAGE)]

    def run(target, args, text=None):
        if args[1] == 'log':
            return rows if args[args.index('--after-seq') + 1] == '0' else []
        value = bb(target, args, text)
        value['thread']['updatedAt'] = updated
        return value

    monkeypatch.setattr(bb_conversation, 'run_cli', run)
    with TestClient(create_app(config)) as client:
        assert post(client, 'status').json()['public_update_overdue'] is None
        assert post(client, 'status').json()['public_update_overdue'] is True
        updated = now - 10_000  # BB updated the thread when it became active again between reads.
        assert post(client, 'status').json()['public_update_age_s'] == 10
        updated = now + 1000
        assert post(client, 'status').json()['public_update_overdue'] is None
