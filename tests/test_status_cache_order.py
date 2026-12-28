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


# spec: ANYM-671, ANYM-115, ANYM-865
@pytest.mark.parametrize('recover', [True, False])
def test_not_ready_cannot_hide_a_new_connection_or_policy_observation(out, recover):
    def read(detailed):
        result = out.store.get_sync_status(out.key, refresh=detailed, include_latency=detailed)
        row = next(source for source in result['sources'] if source['account'] == 'out-wa')
        assert row['outbound']['sender'] == 'not_ready'
        return row['operations']['connection']['state'], row['outbound']['reason_code'], result['cache']['hit']

    out.archive.set_sending('out-wa', False)
    out.states['out-wa'][0].connection_failed('provider_disconnected')
    assert read(False) == ('retry_wait', 'sending_disabled', False)
    if recover:
        out.connection('out-wa', 'connected', 'provider_ready')
        expected = ('connected', 'sending_disabled', False)
    else:
        out.archive.set_sending('out-wa', True)
        expected = ('retry_wait', 'provider_disconnected', False)
    assert read(True) == expected
    assert read(False) == expected


# spec: ANYM-115, ANYM-865, ANYM-937
def test_cached_overview_tracks_attachment_generation_but_ignores_heartbeat_time(out):
    from messaging_service.whatsapp_holder import HolderState

    state, _ = out.states['out-wa']
    holder = HolderState(out.archive, state.account, state.lease)

    def read(generation, detailed=False):
        holder.holder_observation(state='attached', generation=generation, protocol=1)
        result = out.store.get_sync_status(out.key, refresh=detailed, include_latency=detailed)
        row = next(source for source in result['sources'] if source['account'] == 'out-wa')
        return row['operations']['holder']['generation'], result['cache']['hit']

    assert read(1) == (1, False)
    assert read(1, detailed=True) == (1, False)
    assert read(1) == (1, True)
    assert read(2, detailed=True) == (2, False)
    assert read(2) == (2, False)


# spec: ANYM-671, ANYM-865
@pytest.mark.parametrize('change', ['expired', 'more_waiting', 'stalled', 'cooldown'])
def test_refresh_replaces_outdated_queue_advice_across_windows(out, change):
    def read(diagnostic=False):
        result = out.store.get_sync_status(out.key, refresh=diagnostic, include_latency=diagnostic)
        row = next(s for s in result['sources'] if s['account'] == 'out-tg')
        queue = row['outbound']
        return (queue['sender'], queue['queued'], queue['expired_unsettled'], queue['next_action'],
                'outbound_queue_stalled' in row['alerts']), result['cache']['hit']

    send_id, = out.send('out-tg')
    if change == 'cooldown':
        out.states['out-tg'][0].defer(90000)  # longer than the 24 h a send waits (ANYM-159)
    original, hit = read()
    assert not hit
    out.wait('out-tg', 10)
    assert read(True) == (original, False)
    assert read() == (original, True)  # queue age alone should not throw away a compatible summary
    if change == 'expired':
        out.expire(send_id)
    elif change == 'more_waiting':
        out.send('out-tg')
    elif change == 'stalled':
        out.wait('out-tg', 120)
    else:
        out.sql("UPDATE collector_health SET cooldown_until=clock_timestamp()+interval '30 seconds' WHERE account='out-tg'")
    latest, hit = read(True)
    assert not hit and latest[0] == original[0] and latest != original
    assert read() == (latest, False)
    assert read() == (latest, True)


# spec: ANYM-671, ANYM-865
@pytest.mark.parametrize('detailed_first', [False, True])
def test_extended_cooldown_replaces_the_deadline_in_other_reports(out, detailed_first):
    def read(detailed, refresh=False):
        summary = out.store.get_sync_status(out.key, refresh=refresh, include_latency=detailed)
        row = next(s for s in summary['sources'] if s['account'] == 'out-wa')
        assert row['outbound']['sender'] == 'cooling_down' and row['outbound']['queued'] == 0
        return row['cooldown_until'], summary['cache']['hit']

    state, _ = out.states['out-wa']
    state.defer(30)
    original, hit = read(detailed_first)
    assert not hit
    assert read(not detailed_first, refresh=True) == (original, False)
    assert read(detailed_first) == (original, True)
    state.defer(900)
    extended, hit = read(not detailed_first, refresh=True)
    assert not hit and extended != original
    assert read(detailed_first) == (extended, False)
    assert read(detailed_first) == (extended, True)
