"""The latest account observation wins, even when refreshes finish out of order."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from messaging_service import sync_status
from test_status_outbound import out as out


def sender(summary):
    return next(s for s in summary['sources'] if s['account'] == 'out-wa')['outbound']['sender']


# spec: ANYM-671, ANYM-115
@pytest.mark.parametrize('pause_before_read', [False, True])
@pytest.mark.parametrize('latency', [False, True])
def test_late_refresh_preserves_the_newest_sender_observation(out, monkeypatch, pause_before_read, latency):
    waiting, resume = Event(), Event()
    sources = sync_status._account_sources

    def pause_once(*args):
        if waiting.is_set():
            return sources(*args)
        if not pause_before_read:
            observed = sources(*args)
        waiting.set()
        assert resume.wait(5)
        return sources(*args) if pause_before_read else observed

    def read(refresh=True):
        return out.store.get_sync_status(out.key, refresh=refresh, include_latency=latency)

    monkeypatch.setattr(sync_status, '_account_sources', pause_once)
    with ThreadPoolExecutor(1) as pool:
        slow = pool.submit(read)
        try:
            assert waiting.wait(5)
            if pause_before_read:
                fast = read()
            out.states['out-wa'][0].connection_failed('provider_disconnected')
            if not pause_before_read:
                fast = read()
        finally:
            resume.set()
        late = slow.result(timeout=5)
    older, newer = (fast, late) if pause_before_read else (late, fast)
    assert not older['cache']['hit'] and not newer['cache']['hit']
    assert sender(older) == 'ready' and sender(newer) == 'not_ready'
    cached = read(refresh=False)
    assert cached['cache']['hit'] and sender(cached) == 'not_ready'
    assert older['observed_at'] < newer['observed_at'] == cached['observed_at']


# spec: ANYM-671
def test_time_spent_finishing_a_summary_does_not_extend_cache_lifetime(out, monkeypatch):
    from types import SimpleNamespace
    from messaging_service import store

    clock = SimpleNamespace(now=500.0)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(store, 'time', clock)
    read = sync_status.get_sync_status

    def delayed(*args):
        summary = read(*args)
        clock.now += 8
        return summary

    monkeypatch.setattr(sync_status, 'get_sync_status', delayed)
    first = out.status()
    assert sender(first) == 'ready'
    first['sources'].clear()
    clock.now += 1
    cached = out.store.get_sync_status(out.key, refresh=False)
    assert sender(cached) == 'ready'
    assert cached['cache'] == {'hit': True, 'age_seconds': 9, 'max_age_seconds': 10}
    out.states['out-wa'][0].connection_failed('provider_disconnected')
    clock.now += 1
    after = out.store.get_sync_status(out.key, refresh=False)
    assert not after['cache']['hit'] and sender(after) == 'not_ready'


# spec: ANYM-671
def test_narrowed_key_cannot_reuse_account_ready_evidence(out):
    from messaging_service.envelope import stable_id

    assert sender(out.status()) == 'ready'
    out.store.set_access('out-agent', chats=[stable_id('chat', 'out-tg', '100')])
    for hit in (False, True):
        summary = out.store.get_sync_status(out.key, refresh=False)
        assert summary['scope'] == 'permitted_chats' and summary['cache']['hit'] is hit
        source, = summary['sources']
        assert source['account'] == 'out-tg'
        assert not source.keys() & {'outbound', 'session_owner', 'operations'}


# spec: ANYM-671, ANYM-865
@pytest.mark.parametrize('first,second', [(None, 24), (24, None), (1, 72)])
def test_sender_transition_invalidates_conflicting_latency_windows(out, first, second):
    def read(window, refresh=False):
        result = out.store.get_sync_status(out.key, refresh=refresh,
                                           include_latency=window is not None, latency_window_h=window or 24)
        assert ('latency' in result) == (window is not None)
        return sender(result), result['cache']['hit']

    assert read(first) == ('ready', False)
    assert read(second) == ('ready', False)
    assert read(first) == ('ready', True)
    out.states['out-wa'][0].connection_failed('provider_disconnected')
    assert read(second, refresh=True) == ('not_ready', False)
    assert read(first) == ('not_ready', False)
    assert read(second) == ('not_ready', True)
    out.connection('out-wa', 'connected', 'provider_ready')
    assert read(first, refresh=True) == ('ready', False)
    assert read(second) == ('ready', False)


# spec: ANYM-671, ANYM-865
def test_late_summary_cannot_restore_a_stale_sender_in_another_window():
    cache = sync_status.SummaryCache()
    basic, detailed = ('key', 1, None), ('key', 1, 24)
    ready = {'sources': [{'account': 'out-wa', 'outbound': {'sender': 'ready'}}]}
    down = {'sources': [{'account': 'out-wa', 'outbound': {'sender': 'not_ready'}}]}
    cache.remember(detailed, 2, 2, down)
    cache.remember(basic, 1, 1, ready)
    assert cache.read(basic, 3) is None
    assert sender(cache.read(detailed, 3)) == 'not_ready'
