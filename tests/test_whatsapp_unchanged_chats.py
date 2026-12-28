"""A WhatsApp history pass compares the pages of a chat at rest and re-applies only what changed.

Fake providers only: no credentials, client, network or live session."""
import pytest

from messaging_service.collector_state import CollectorState
from test_whatsapp import event
from test_whatsapp_unverified_spans import A, B, native as native, scan


@pytest.fixture
def rest(native, monkeypatch):
    """Two chats at rest, with every applied message counted."""
    w, s = native
    w.provider.keep(A, 1, 2, 3); w.provider.keep(B, 4)
    scan(w, 3)
    applied, apply = [], w.state.apply
    monkeypatch.setattr(w.state, 'apply', lambda item: applied.append(item['event']['messageId']) or apply(item))
    return w, s, applied


def evidence(s, chat):
    with s.pool.connection() as c:
        return c.execute('''SELECT cc.last_head_scan_at AS head,cc.last_error_code AS error,wa.last_scan_at AS scan,
            (wa.progress->>'last_attempt_at')::float8 AS attempt,clock_timestamp() AS now
            FROM collector_chats cc JOIN whatsapp_checkpoints wa USING(account,provider_chat)
            WHERE provider_chat=%s''', (chat,)).fetchone()


# spec: ANYM-103
def test_a_pass_over_unchanged_chats_applies_nothing_and_still_proves_the_reading(rest):
    w, s, applied = rest
    before = evidence(s, A); pages = w.provider.pages
    w.state.failed(B, 'provider_unavailable')
    scan(w)
    assert applied == [] and w.provider.pages > pages  # read, compared, not applied again
    for chat in (A, B):
        after = evidence(s, chat)
        assert before['now'] < after['head'] <= after['now'] and before['now'] < after['scan'] <= after['now']
        assert after['attempt'] > before['attempt'] and after['error'] is None


# spec: ANYM-103
def test_a_new_message_an_edit_and_older_history_are_applied_in_the_next_pass(rest):
    w, s, applied = rest
    w.provider.keep(A, 1, 2, 3, 5); scan(w)
    assert event(5, chat=A)['messageId'] in applied
    scan(w); applied.clear(); scan(w)
    assert applied == []
    w.provider.cache[A][-1] = event(5, chat=A, body='edited synthetic body', edited=1790000500000); scan(w)
    with s.pool.connection() as c:
        assert c.execute('SELECT count(*) AS n FROM messages WHERE body=%s', ('edited synthetic body',)).fetchone()['n'] == 1
    scan(w); applied.clear()
    w.provider.keep(B, 0, 4); scan(w)  # an older page that arrived later, as a phone answers
    assert event(0, chat=B)['messageId'] in applied


# spec: ANYM-103
def test_a_changed_policy_or_a_refused_message_is_never_remembered_as_stored(rest, monkeypatch):
    w, s, applied = rest
    def policy(excluded):
        with s.pool.connection() as c:
            c.execute('UPDATE account_policies SET exclude_chats=%s WHERE account=%s', (excluded, w.account))
    policy([B]); scan(w)
    assert applied and not any(B in mid for mid in applied)
    policy([]); applied.clear(); scan(w)
    assert any(B in mid for mid in applied)
    # A message refused between the pass's policy read and its own is offered again in the next pass.
    w.provider.keep(A, 1, 2, 3, 6)
    with monkeypatch.context() as m:
        m.setattr(w.state, 'apply', lambda item: {'outcome': 'excluded'}); scan(w)
    applied.clear(); scan(w)
    assert event(6, chat=A)['messageId'] in applied


# spec: ANYM-103
def test_an_idle_drain_pass_takes_no_lock_and_writes_nothing(native, monkeypatch):
    w, s = native
    fences = []
    monkeypatch.setattr(w.archive, 'fence', lambda *args: fences.append(args))
    assert CollectorState.publish_receipts(w.state) is None and fences == []
