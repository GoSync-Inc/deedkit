"""An account summary must not combine two readers' connection and sender verdicts."""
import pytest

from messaging_service import sync_status
from messaging_service.presentation import render
from messaging_service.send_admission import require_ready
from messaging_service.store import APIError
from test_status_outbound import out as out


# spec: ANYM-671, ANYM-115
@pytest.mark.parametrize('account', ['out-tg', 'out-wa'])
@pytest.mark.parametrize('transition', ['disconnect', 'recover', 'handover'])
def test_status_tracks_the_same_reader_as_sender_admission(out, monkeypatch, account, transition):
    old, _ = out.states[account]
    old.phase('live_capture', 'receiving', 'capture_ready')
    if transition == 'recover':
        old.connection_failed('provider_disconnected')
    files = sync_status._files
    successor = None

    def switch(c, *args, **kwargs):
        nonlocal successor
        result = files(c, *args, **kwargs)
        # Commit on a second connection while the summary is reading the archive.
        if transition == 'disconnect':
            old.connection_failed('provider_disconnected')
        elif transition == 'recover':
            old.phase('connection', 'connected', 'provider_ready')
            old.phase('live_capture', 'receiving', 'capture_ready')
        else:
            out.archive.release(account, *old.lease)
            successor = ('next', out.archive.acquire(account, 'next'))
        return result

    monkeypatch.setattr(sync_status, '_files', switch)
    try:
        result = out.status()
        ready = transition == 'recover'
        with out.store.pool.connection() as c:
            if ready:
                require_ready(c, account)
            else:
                with pytest.raises(APIError) as refusal:
                    require_ready(c, account)
                assert refusal.value.code == 'sender_not_ready'
        for view in (result, render('get_sync_status', result, 'compact')):
            source = next(item for item in view['sources'] if item['account'] == account)
            assert not source.keys() & {"queue", "status_at", "has_policy", "send_enabled"}
            connection = source['operations']['connection']
            sender = source.get('outbound', {'sender': 'ready'})
            assert sender['sender'] == ('ready' if ready else 'not_ready')
            assert connection['state'] == {'disconnect': 'retry_wait', 'recover': 'connected',
                                           'handover': 'connecting'}[transition]
            if not ready:
                assert connection['reason_code'] == sender['reason_code']
                assert connection.get('retry_at') == sender.get('retry_at')
        assert not out.store_send_ids(account)
    finally:
        if successor:
            out.archive.release(account, *successor)
