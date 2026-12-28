"""Feedback follows its card: apply triage dispositions, ask for a re-check once its pull request is live (ANYM-473)."""
from datetime import datetime, timedelta, timezone
import fcntl
import json
from pathlib import Path
import re
import shutil
import subprocess

from hypothesis import given, strategies as st
import pytest

import scripts.feedback_sync as sync

IMAGE = 'sha256:' + 'c' * 64
IDS = ['22222222-2222-4222-8222-%012d' % n for n in range(1, 160)]
A, B, C, D, E, F, G, H, I, J = IDS[:10]  # noqa: E741
LIVE, MERGED, OLD = 'a' * 40, 'b' * 40, 'd' * 40
START = datetime(2026, 10, 22, 9, 0, tzinfo=timezone.utc)


def disp(status='received', spec=None, dup=None, fixed=None, note=None):
    return {'status': status, 'spec_ref': spec, 'duplicate_of': dup, 'fixed_in': fixed, 'note': note}


def flags(argv):
    out, key = {'--id': []}, None
    for word in argv[argv.index('set-feedback-status') + 1:]:
        if word.startswith('--'):
            key = word
        elif key == '--id':
            out['--id'].append(word)
        else:
            out[key] = word
    return out


class Prod:
    """The operator commands over SSH: the changed-mode export (paged by 2, one head per export) and the atomic
    conditional setter. A minute passes between every export and write; `at` None is an item never set."""

    def __init__(self, rows):
        self.rows = {i: dict(d, at=d.get('at', START)) for i, d in rows.items()}
        self.calls, self.writes, self.clock, self.head = [], [], START + timedelta(hours=1), None

    def tick(self):
        self.clock += timedelta(minutes=1)
        return self.clock

    def ssh(self, host, argv):
        self.calls.append(argv)
        if argv[:2] == ['docker', 'inspect']:
            return IMAGE + '\n'
        args = argv[argv.index('export-feedback') + 1:]
        assert args == ['--changed-since', sync.EPOCH] or (len(args) == 2 and args[0] == '--page')
        if args[0] != '--page':
            self.head = self.tick()
        ids = sorted(i for i, d in self.rows.items() if d['at'] is not None and d['at'] <= self.head)
        start = int(args[1]) if args[0] == '--page' else 0
        page, more = ids[start:start + 2], start + 2 < len(ids)
        rows = [{'id': i, 'status': self.rows[i]['status'], 'spec_ref': self.rows[i]['spec_ref'],
                 'duplicate_of': self.rows[i]['duplicate_of'], 'fixed_in': self.rows[i]['fixed_in'],
                 'status_note': self.rows[i]['note'], 'status_changed_at': self.rows[i]['at'].isoformat()} for i in page]
        return json.dumps({'untrusted_content': True, 'mode': 'changed', 'export_head': self.head.isoformat(),
                           'dispositions': rows, 'has_more': more, 'next_page': str(start + 2) if more else None})

    def run(self, host, argv):
        self.writes.append(argv)
        given = flags(argv)
        since, until = datetime.fromisoformat(given['--unchanged-since']), datetime.fromisoformat(given['--not-after'])
        if self.clock > until:
            raise sync.Refused('set-feedback-status exited 1')
        if any(self.rows.get(i, {}).get('at') and self.rows[i]['at'] > since for i in given['--id']):
            raise sync.Refused('set-feedback-status exited 1')
        at = self.tick()
        for i in given['--id']:
            self.rows[i] = dict(disp(given['--status'], given.get('--spec'), given.get('--duplicate-of'),
                                     given.get('--fixed-in'), given.get('--note')), at=at)
        return json.dumps({'updated': len(given['--id']), 'status': given['--status'], 'feedback_ids': sorted(given['--id'])})


def state_dir(tmp_path):
    return tmp_path / 'sync-state'


def dispositions_file(tmp_path, rows):
    path = tmp_path / 'dispositions.json'
    path.write_text(json.dumps([dict(d, id=i) for i, d in rows.items()]))
    return path


def apply(tmp_path, prod, rows, *extra, run=None):
    return sync.main(['apply', '--dispositions', str(dispositions_file(tmp_path, rows)),
                      '--state', str(state_dir(tmp_path)), *extra], ssh=prod.ssh, run=run or prod.run)


def audited(tmp_path):
    return [json.loads(line) for line in (state_dir(tmp_path) / 'audit.jsonl').read_text().splitlines()]


def shown(prod, i):
    return {key: value for key, value in prod.rows[i].items() if key != 'at'}


# spec: ANYM-473
@pytest.mark.parametrize('row', [
    dict(disp('verified', 'ANYM-10')), dict(disp('reopened')), dict(disp('bogus')),
    dict(disp('accepted', 'anym-10')), dict(disp('accepted')), dict(disp('accepted', 'ANYM-10', fixed='deedkit@' + LIVE)),
    dict(disp('verify_requested', 'ANYM-10')), dict(disp('fixed', 'ANYM-10', fixed='deedkit@abc')),
    dict(disp('received', note='two\nlines')), dict(disp('received', note='x' * 281)), dict(disp('received', note='  ')),
    dict(disp('duplicate')), dict(disp('accepted', 'ANYM-10', dup=B)), dict(disp('duplicate', dup='not-a-uuid')),
    dict(disp('received'), extra=1),
], ids=['verified', 'reopened', 'unknown', 'spec-case', 'accepted-no-spec', 'fixed-in-on-accepted',
        'verify-no-fixed-in', 'fixed-in-format', 'note-control', 'note-long', 'note-blank', 'duplicate-no-target',
        'duplicate-of-on-accepted', 'duplicate-of-format', 'extra-key'])
def test_dispositions_file_is_validated_before_any_read(tmp_path, row):
    prod = Prod({})
    assert apply(tmp_path, prod, {A: row}) == 1
    assert prod.calls == [] and prod.writes == []


# spec: ANYM-473
def test_a_duplicated_id_an_upper_case_id_or_a_file_in_git_refuses_the_whole_file(tmp_path):
    prod = Prod({})
    path = tmp_path / 'dispositions.json'
    for rows in ([dict(disp(), id=A), dict(disp(), id=A)], [dict(disp(), id='ABCDEF01-2222-4222-8222-000000000001')], {'id': A}):
        path.write_text(json.dumps(rows))
        assert sync.main(['apply', '--dispositions', str(path), '--state', str(state_dir(tmp_path))],
                         ssh=prod.ssh, run=prod.run) == 1
    checkout = tmp_path / 'checkout'
    (checkout / '.git').mkdir(parents=True)
    (checkout / 'd.json').write_text('[]')
    assert sync.main(['apply', '--dispositions', str(checkout / 'd.json'), '--state', str(state_dir(tmp_path))],
                     ssh=prod.ssh, run=prod.run) == 1
    assert prod.calls == []


# spec: ANYM-473
def test_decision_table_never_moves_down_and_keeps_agent_verdicts():
    for now in (*sync.RANK, *sync.AGENT_VERDICTS):
        for status in sync.RANK:
            target = disp(status, None if status in ('received', 'declined') else 'ANYM-10',
                          fixed='deedkit@' + LIVE if status in ('fixed', 'verify_requested') else None, note='new')
            chosen, reason = sync.decide(disp(now, 'ANYM-10'), target)
            if now in sync.AGENT_VERDICTS:
                assert (chosen, reason) == (None, 'agent verdict kept')
            elif sync.RANK[status] < sync.RANK[now]:
                assert (chosen, reason) == (None, 'further along'), (now, status)
            else:  # up, or a triage correction at the same rank
                assert chosen == target and reason == 'write', (now, status)
    assert sync.decide(disp('accepted', 'ANYM-10', note='n'), disp('accepted', 'ANYM-10', note='n')) == (None, 'unchanged')


# spec: ANYM-473
def test_apply_dry_run_writes_nothing_and_a_second_apply_is_a_no_op(tmp_path, capsys):
    prod = Prod({A: dict(disp(), at=None), B: disp('accepted', 'ANYM-10', note='kept'),
                 C: disp('verify_requested', 'ANYM-10', fixed='deedkit@' + LIVE), D: disp('verified', 'ANYM-10'),
                 E: disp('declined', 'ANYM-12', note='no')})
    rows = {A: disp('accepted', 'ANYM-10', note='matches'), B: disp('accepted', 'ANYM-10', note='kept'),
            C: disp('accepted', 'ANYM-10'), D: disp('accepted', 'ANYM-10'), E: disp('duplicate', dup=A)}
    assert apply(tmp_path, prod, rows) == 0
    assert prod.writes == []
    out = capsys.readouterr().out
    assert f'{A} received -> accepted ANYM-10 - (write)' in out  # absent from the inventory: never set
    assert f'{C} verify_requested -> no change (further along)' in out and f'{D} verified -> no change (agent verdict kept)' in out
    assert 'items 5; writes 2; agent verdict kept 1, further along 1, unchanged 1, write 2' in out
    assert 'dry run: nothing written' in out
    assert apply(tmp_path, prod, rows, '--apply') == 0
    assert len(prod.writes) == 2 and prod.rows[A]['status'] == 'accepted' and prod.rows[E]['duplicate_of'] == A
    prod.writes.clear()
    assert apply(tmp_path, prod, rows, '--apply') == 0
    assert prod.writes == [] and 'writes 0;' in capsys.readouterr().out


# spec: ANYM-473
def test_writes_are_grouped_with_the_exact_argv_and_split_at_100(tmp_path):
    prod = Prod({})
    many = {i: disp('accepted', 'ANYM-10', note='one note') for i in IDS[:150]}
    assert apply(tmp_path, prod, many, '--apply') == 0
    assert [len(flags(argv)['--id']) for argv in prod.writes] == [100, 50]
    first = prod.writes[0]
    assert first[:len(sync.OPERATOR)] == sync.OPERATOR and 'deedkit-feedback-sync' in first
    assert first[len(sync.OPERATOR):len(sync.OPERATOR) + 5] == [IMAGE, 'python', '-m', 'messaging_service',
                                                                 'set-feedback-status']
    head = START + timedelta(hours=1, minutes=1)
    assert first[first.index('--status'):] == ['--status', 'accepted', '--unchanged-since',
                                               (head - timedelta(seconds=10)).isoformat(), '--not-after',
                                               (head + timedelta(minutes=15)).isoformat(), '--spec', 'ANYM-10',
                                               '--note', 'one note']


# spec: ANYM-473
def test_a_disposition_changed_during_the_read_or_after_the_plan_is_never_overwritten(tmp_path, capsys):
    prod = Prod({A: dict(disp(), at=None), B: disp('accepted', 'ANYM-10')})
    # B changed 5 s before the head: inside the guard, so it may still be committing; skipped.
    prod.rows[B]['at'] = START + timedelta(hours=1, minutes=1) - timedelta(seconds=5)
    assert apply(tmp_path, prod, {A: disp('declined'), B: disp('declined')}, '--apply') == 0
    assert f'{B} accepted -> no change (changed during read)' in capsys.readouterr().out
    assert [flags(argv)['--id'] for argv in prod.writes] == [[A]]
    # An operator changes A after the plan: the conditional write refuses and the run stops, nothing resent.
    prod.writes.clear()

    def racing(host, argv):
        prod.rows[A] = dict(disp('accepted', 'ANYM-11'), at=prod.tick())
        return prod.run(host, argv)
    assert apply(tmp_path, prod, {A: disp('declined', note='again')}, '--apply', run=racing) == 1
    assert len(prod.writes) == 1 and prod.rows[A]['status'] == 'accepted'
    assert audited(tmp_path)[-1]['outcome'] == 'refused' and not (state_dir(tmp_path) / 'pending.json').exists()


# spec: ANYM-473
@pytest.mark.parametrize('failure, outcome', [(sync.Uncertain('TimeoutExpired'), 'uncertain'),
                                              (sync.Refused('set-feedback-status exited 1'), 'refused')])
def test_every_write_is_audited_and_a_failed_or_unknown_call_stops_the_run(tmp_path, failure, outcome):
    prod = Prod({})
    rows = {A: disp('accepted', 'ANYM-10', note='Private triage note'), B: disp('declined', 'ANYM-12')}
    assert apply(tmp_path, prod, {C: disp('accepted', 'ANYM-11')}, '--apply') == 0
    calls = []

    def failing(host, argv):
        calls.append(argv)
        raise failure
    assert apply(tmp_path, prod, rows, '--apply', run=failing) == 1
    assert len(calls) == 1
    lines = audited(tmp_path)
    assert [line['outcome'] for line in lines] == ['started', 'ok', 'started', outcome]
    assert lines[1]['ids'] == [C] and lines[1]['from'] == {C: 'received'} and lines[1]['to'] == 'accepted'
    audit = state_dir(tmp_path) / 'audit.jsonl'
    assert oct(audit.stat().st_mode & 0o777) == '0o600' and 'Private triage note' not in audit.read_text()
    assert (state_dir(tmp_path) / 'pending.json').exists() == (outcome == 'uncertain')


# spec: ANYM-473
def test_an_uncertain_call_blocks_writes_until_it_lands_or_can_no_longer_land(tmp_path, capsys):
    prod = Prod({})
    rows = {A: disp('accepted', 'ANYM-10'), B: disp('declined', 'ANYM-12')}

    def crash(host, argv):
        raise KeyboardInterrupt  # the process dies before any reply
    with pytest.raises(KeyboardInterrupt):
        apply(tmp_path, prod, rows, '--apply', run=crash)
    pending = state_dir(tmp_path) / 'pending.json'
    assert json.loads(pending.read_text())['ids'] == [A] and oct(pending.stat().st_mode & 0o777) == '0o600'
    # Not landed and not expired: the next run plans but writes nothing, and never resends.
    assert apply(tmp_path, prod, rows, '--apply') == 1
    assert prod.writes == [] and 'PENDING' in capsys.readouterr().err
    # The call lands late: the next run sees it, clears the record and goes on.
    prod.rows[A] = dict(disp('accepted', 'ANYM-10'), at=prod.tick())
    assert apply(tmp_path, prod, rows, '--apply') == 0
    assert not pending.exists() and [flags(argv)['--id'] for argv in prod.writes] == [[B]]
    assert [line['outcome'] for line in audited(tmp_path)][-3:] == ['landed', 'started', 'ok']
    # A call that never lands: blocked until an export head is past its not-after bound plus 10 s.
    prod.writes.clear()

    def timeout(host, argv):
        raise sync.Uncertain('TimeoutExpired')
    assert apply(tmp_path, prod, {C: disp('declined')}, '--apply', run=timeout) == 1
    until = datetime.fromisoformat(json.loads(pending.read_text())['not_after'])
    prod.clock = until - timedelta(minutes=1)
    assert apply(tmp_path, prod, {D: disp('declined')}, '--apply') == 1 and prod.writes == []  # head = until
    prod.clock = until + timedelta(seconds=1)
    with pytest.raises(sync.Refused):  # the original command, delivered late, can no longer commit
        prod.run('deedkit-prod', sync.set_command(IMAGE, disp('declined'), [C], START.isoformat(), until.isoformat()))
    prod.writes.clear()
    assert apply(tmp_path, prod, {D: disp('declined')}, '--apply') == 0  # head = until + 1 min
    assert [flags(argv)['--id'] for argv in prod.writes] == [[D]] and prod.rows.get(C) is None
    assert [line['outcome'] for line in audited(tmp_path)][-4:] == ['uncertain', 'expired', 'started', 'ok']


# spec: ANYM-473
def test_one_run_at_a_time_and_the_exit_codes(tmp_path):
    prod = Prod({})
    state = state_dir(tmp_path)
    state.mkdir(mode=0o700)
    with open(state / 'lock', 'w') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert apply(tmp_path, prod, {A: disp('declined')}, '--apply') == 1
    assert prod.calls == [] and prod.writes == []
    assert apply(tmp_path, prod, {A: disp('declined')}, '--apply') == 0
    for argv in (['apply'], ['follow', '--dispositions', 'x.json'], ['merge']):
        with pytest.raises(SystemExit) as usage:
            sync.main(argv + ['--state', str(state)], ssh=prod.ssh, run=prod.run)
        assert usage.value.code == 2


def git(root, *argv):
    return subprocess.run(['git', '-C', str(root), *argv], check=True, capture_output=True, text=True).stdout.strip()


def repo(tmp_path, subjects):
    """A git fixture: one empty commit per subject on origin/main; returns subject -> SHA."""
    root = tmp_path / 'repo'
    root.mkdir()
    git(root, 'init', '-q')
    shas = {}
    for subject in subjects:
        git(root, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit', '-q', '--allow-empty',
            '-m', subject)
        shas[subject] = git(root, 'rev-parse', 'HEAD')
    git(root, 'update-ref', 'refs/remotes/origin/main', 'HEAD')
    return root, shas


def pull_requests(prs):
    """A `gh pr list` stub: the merged pull requests the search returns, per card."""
    asked = []

    def gh(argv):
        query = argv[argv.index('--search') + 1]
        ref = query.split('"')[1]
        assert query == f'"{ref}" in:body'
        asked.append(ref)
        return json.dumps([{'number': n, 'body': body, 'mergeCommit': {'oid': sha}} for n, body, sha in prs.get(ref, [])])
    return gh, asked


def spec(n, status):
    return {'seqNum': n, 'title': f'card {n}', 'status': status, 'content': '', 'children': []}


MAIN = {'requirements': [spec(10, 'Done'), spec(11, 'Done'), spec(12, 'Active'), spec(13, 'Done'), spec(14, 'Done'),
                         spec(15, 'Done')],
        'pagination': {'nextPageToken': '', 'totalCount': 6}}


def follow(tmp_path, prod, root, gh, live, main=MAIN):
    def read(*argv):
        assert argv == ('spec', 'list', '--branch', 'main')
        return main
    return sync.main(['follow', '--state', str(state_dir(tmp_path)), '--apply'], ssh=prod.ssh, read=read, live=live,
                     gh=gh, run=prod.run, root=root, fetch=False)


# spec: ANYM-473
def test_follow_moves_each_status_after_its_card(tmp_path):
    root, shas = repo(tmp_path, ['one', 'two', 'three'])
    one, two, three = shas['one'], shas['two'], shas['three']
    gh, asked = pull_requests({
        A: [(1, f'Spec: ANYM-10\nDelivers: ANYM-10\nFeedback: {A}, {J}', one), (9, f'mentions {A}', OLD)],
        J: [(1, f'Spec: ANYM-10\nDelivers: ANYM-10\nFeedback: {A}, {J}', one)],
        B: [(2, f'Spec: ANYM-9\nFeedback: {C}, {B}', two)],  # second ID of the line
        F: [(3, f'Feedback: {F}', one), (4, f'Feedback: {F}', three)],  # two pull requests: both must be live
        IDS[10]: [(5, f'fix(x): mentions {IDS[10]} only in the title', three)],
        IDS[11]: [(6, f'Feedback: {IDS[11]}', MERGED)],  # not on origin/main
    })
    prod = Prod({A: disp('accepted', 'ANYM-10', note='triage'), B: disp('accepted', 'ANYM-11'),
                 C: disp('received', 'ANYM-12', note='Reporter text kept by triage'), D: disp('accepted', 'ANYM-12'), E: disp('accepted', 'ANYM-20'),
                 F: disp('accepted', 'ANYM-13'), G: disp('verified', 'ANYM-10'), H: disp('declined', 'ANYM-10'),
                 I: disp('verify_requested', 'ANYM-10', fixed='deedkit@' + OLD, note='earlier'),
                 J: disp('fixed', 'ANYM-10', fixed='deedkit@' + MERGED)})
    prod.rows[IDS[10]] = dict(disp('accepted', 'ANYM-14'), at=START)
    prod.rows[IDS[11]] = dict(disp('accepted', 'ANYM-15'), at=START)
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE if commit == one else None) == 0
    assert sorted(asked) == sorted([A, B, C, D, F, J, IDS[10], IDS[11]])  # movable items whose card is on main
    assert shown(prod, A) == disp('verify_requested', 'ANYM-10', fixed='deedkit@' + LIVE,
                                  note=f'Delivered by ANYM-10; live in deedkit@{LIVE[:12]}. Please re-check.')
    assert prod.rows[B]['status'] == 'accepted'  # merged, not live: no `fixed` step (owner 11-11)
    assert shown(prod, C) == disp('accepted', 'ANYM-12', note='Accepted as ANYM-12; it follows that card.')
    assert prod.rows[J]['status'] == 'verify_requested'
    for unchanged, status in ((D, 'accepted'), (E, 'accepted'), (F, 'accepted'), (G, 'verified'), (H, 'declined'),
                              (IDS[10], 'accepted'), (IDS[11], 'accepted')):
        assert prod.rows[unchanged]['status'] == status
    assert prod.rows[I]['fixed_in'] == 'deedkit@' + OLD and prod.rows[I]['note'] == 'earlier'  # first live SHA kept
    for argv in prod.writes:
        assert 'triage' not in argv  # follow writes its own note, never kept feedback-derived text
    prod.writes.clear()
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE) == 0
    assert [flags(argv)['--status'] for argv in prod.writes] == ['verify_requested'] * 2  # B and F are live now
    prod.writes.clear()
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE) == 0 and prod.writes == []


# spec: ANYM-473
def test_follow_moves_an_item_only_after_the_pull_request_naming_it_in_a_feedback_line_is_live(tmp_path, capsys):
    """Owner 11-11: a card's `Delivers:` pull request alone moves nothing and there is no `fixed` step; an item moves to
    verify_requested only when the merged pull requests whose `Feedback:` line names it are LIVE."""
    root, shas = repo(tmp_path, ['one', 'two'])
    one, two = shas['one'], shas['two']
    gh, asked = pull_requests({
        'ANYM-10': [(1, 'Spec: ANYM-10\nDelivers: ANYM-10', one)],
        A: [(2, f'Spec: ANYM-10\nFeedback: {A}', two)],
        B: [(3, f'Delivers: ANYM-10\n```\nFeedback: {B}\n```', one)],  # an example in a fence names nothing
        C: [(4, f'Feedback: {C}', MERGED)],  # not on origin/main
    })
    prod = Prod({A: disp('accepted', 'ANYM-10'), B: disp('accepted', 'ANYM-10'), C: disp('accepted', 'ANYM-10'),
                 D: disp('received', 'ANYM-10')})
    assert follow(tmp_path, prod, root, gh, lambda commit: None) == 0  # merged, nothing live: no `fixed`
    assert [prod.rows[i]['status'] for i in (A, B, C)] == ['accepted'] * 3
    assert shown(prod, D) == disp('accepted', 'ANYM-10', note='Accepted as ANYM-10; it follows that card.')
    out = capsys.readouterr().out
    assert f'{A} accepted -> no change (not live yet)' in out
    assert f'{B} accepted -> no change (no Feedback: pull request)' in out
    assert {A, B, C, D} <= set(asked)
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE if commit == two else None) == 0
    assert shown(prod, A) == disp('verify_requested', 'ANYM-10', fixed='deedkit@' + LIVE,
                                  note=f'Delivered by ANYM-10; live in deedkit@{LIVE[:12]}. Please re-check.')
    prod.writes.clear()
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE) == 0  # the Delivers: pull request is live too
    assert prod.writes == [] and [prod.rows[i]['status'] for i in (B, C, D)] == ['accepted'] * 3


REVIEW_LINE = '2. Read-back on production. [open: live]'


def in_review(content=REVIEW_LINE):
    return main_of(dict(spec(10, 'Review'), content=content))


# spec: ANYM-764
def test_a_review_card_with_a_live_commit_asks_for_a_re_check_and_names_its_open_check(tmp_path, capsys):
    root, shas = repo(tmp_path, ['one'])
    gh, _ = pull_requests({i: [(1, f'Delivers: ANYM-10\nFeedback: {A}, {B}', shas['one'])] for i in (A, B)})
    prod = Prod({A: disp('accepted', 'ANYM-10'), B: disp('fixed', 'ANYM-10', fixed='deedkit@' + OLD)})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, in_review('Text\n' + REVIEW_LINE + '\n[open: measured] later')) == 0
    note = f'Delivered by ANYM-10; live in deedkit@{LIVE[:12]}; the card still waits for {REVIEW_LINE}. Please re-check.'
    assert shown(prod, A) == shown(prod, B) == disp('verify_requested', 'ANYM-10', fixed='deedkit@' + LIVE, note=note)
    assert '(live, still in Review)' in capsys.readouterr().out
    # A second deploy keeps the first live SHA, also when the card then moves to Done.
    prod.writes.clear()
    for main in (in_review(), main_of(spec(10, 'Done'))):
        assert follow(tmp_path, prod, root, gh, lambda commit: OLD, main) == 0
        assert prod.writes == [] and 'already verify_requested' in capsys.readouterr().out
    assert prod.rows[A]['fixed_in'] == 'deedkit@' + LIVE


# spec: ANYM-764
def test_a_review_card_merged_but_not_live_is_fixed_and_without_a_commit_stays_not_delivered(tmp_path, capsys):
    root, shas = repo(tmp_path, ['one'])
    one = shas['one']
    gh, asked = pull_requests({A: [(1, f'Delivers: ANYM-10\nFeedback: {A}', one)], B: [(2, f'Spec: ANYM-11 {B}', one)]})
    prod = Prod({A: disp('accepted', 'ANYM-10'), B: disp('accepted', 'ANYM-11'), C: disp('received', 'ANYM-11'),
                 D: disp('accepted', 'ANYM-12'), E: disp('accepted', 'ANYM-13')})
    main = main_of(spec(10, 'Review'), spec(11, 'Review'), spec(12, 'Active'), spec(13, 'Backlog'))
    assert follow(tmp_path, prod, root, gh, lambda commit: None, main) == 0
    assert prod.rows[A]['status'] == 'accepted'  # merged, not live: no `fixed` step (owner 11-11)
    assert shown(prod, C) == disp('accepted', 'ANYM-11', note='Accepted as ANYM-11; it follows that card.')
    out = capsys.readouterr().out
    assert f'{A} accepted -> no change (not live yet)' in out and f'{B} accepted -> no change (no Feedback: pull request)' in out
    assert f'{D} accepted -> no change (no Feedback: pull request)' in out
    assert f'{E} accepted -> no change (no Feedback: pull request)' in out
    assert sorted(asked) == sorted([A, B, C, D, E])  # every movable item whose card is on main


# spec: ANYM-764
@pytest.mark.parametrize('content, check', [
    ('no marker at all', 'review'),
    ('```\n[open: live] an example in a fence\n```\n<!-- [open: live] a comment -->', 'review'),
    ('first\n  [open: measured]\tspaced\x01out  \nsecond [open: live]', '[open: measured] spaced out'),
    ('[open: live] ' + 'x' * 300, '[open: live] ' + 'x' * 106 + '…'),
], ids=['no-marker', 'fence-and-comment', 'control-characters', 'long-line'])
def test_the_open_check_is_the_first_marker_line_or_review(content, check):
    assert sync.open_check(content) == check


# spec: ANYM-764
@given(st.text(max_size=400), st.sampled_from(['[open: live]', '[open: measured]', '']), st.text(max_size=400))
def test_any_card_text_gives_a_note_the_setter_accepts(before, marker, after):
    check = sync.open_check(before + marker + after)
    assert 1 <= len(check) <= 120 and sync.note_ok(check) and check == check.strip()
    target, _ = sync.follow_target(disp('accepted', 'ANYM-10'), 'Review', LIVE, lambda commit: LIVE, check)
    assert not sync.problems(target)


def write_mapping(root, text):
    (root / 'config').mkdir(exist_ok=True)
    (root / 'config' / 'feedback-delivery.json').write_text(text if isinstance(text, str) else json.dumps(text))


def entry(commit, pr=7):
    return {'commit': commit, 'pr': pr, 'evidence': 'one line of provenance', 'added': '2026-11-05'}


def github(merged=(), others=(), fail=None):
    """`gh pr list`: (number, body, commit) per card, `others` the unmerged ones (state, number, body); `fail` is
    the `--state` whose listing fails ('truncated' for one too long)."""
    calls = []

    def gh(argv):
        state, ref = argv[argv.index('--state') + 1], argv[argv.index('--search') + 1].split('"')[1]
        calls.append((state, ref))
        if fail == state:
            raise sync.Refused('gh pr exited 1')
        rows = [{'number': n, 'body': body, 'state': 'MERGED', 'mergeCommit': {'oid': sha}} for n, body, sha in merged
                if ref in body]
        if state == 'all':
            rows += [{'number': n, 'body': body, 'state': kind, 'mergeCommit': None} for kind, n, body in others if ref in body]
            rows += rows[:1] * (sync.PR_LIMIT if fail == 'truncated' else 0)
        return json.dumps(rows)
    return gh, calls


DONE = {'requirements': [spec(10, 'Done')], 'pagination': {'nextPageToken': '', 'totalCount': 1}}


# spec: ANYM-764
def test_a_done_card_follows_its_reviewed_mapping_entry(tmp_path, capsys):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'ANYM-10': entry(shas['one'])})
    gh, _ = github([(7, 'Spec: ANYM-9, ANYM-10', shas['one'])])
    prod = Prod({A: disp('accepted', 'ANYM-10'), B: disp('verified', 'ANYM-10'), C: disp('declined', 'ANYM-10'),
                 D: disp('duplicate', 'ANYM-10')})
    assert follow(tmp_path, prod, root, gh, lambda commit: None, DONE) == 0
    assert prod.rows[A]['status'] == 'accepted'  # merged, not live: no `fixed` step (owner 11-11)
    assert f'{A} accepted -> no change (not live yet)' in capsys.readouterr().out
    assert [prod.rows[i]['status'] for i in (B, C, D)] == ['verified', 'declined', 'duplicate']
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, DONE) == 0
    assert shown(prod, A)['status'] == 'verify_requested' and shown(prod, A)['fixed_in'] == 'deedkit@' + LIVE
    assert f'{A} accepted -> verify_requested ANYM-10 deedkit@{LIVE} (delivered by mapping (#7))' in capsys.readouterr().out


# spec: ANYM-764
def test_a_mapping_entry_moves_an_item_only_when_its_commit_is_live(tmp_path, capsys):
    """Owner 11-11: a reviewed entry stays a source for an old pull request with no `Feedback:` line, but it moves
    the item only when its commit is LIVE; merged and not live is no `fixed` step."""
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'ANYM-10': entry(shas['one'])})
    gh, _ = github([(7, 'Spec: ANYM-9, ANYM-10', shas['one'])])
    prod = Prod({A: disp('accepted', 'ANYM-10'), B: disp('received', 'ANYM-10')})
    assert follow(tmp_path, prod, root, gh, lambda commit: None, DONE) == 0
    assert [prod.rows[i]['status'] for i in (A, B)] == ['accepted', 'accepted']
    assert f'{A} accepted -> no change (not live yet)' in capsys.readouterr().out
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, DONE) == 0
    assert shown(prod, A) == shown(prod, B) == disp(
        'verify_requested', 'ANYM-10', fixed='deedkit@' + LIVE,
        note=f'Delivered by ANYM-10; live in deedkit@{LIVE[:12]}. Please re-check.')
    assert '(delivered by mapping (#7))' in capsys.readouterr().out


# spec: ANYM-764
@pytest.mark.parametrize('case, why', [
    ('not-merged', 'pull request #7 is not merged'),
    ('off-main', 'the commit is not on origin/main'),
    ('other-commit', 'pull request #7 merged with another commit'),
    ('not-named', 'pull request #7 has no Spec: line naming the card'),
    ('absent', 'pull request #7 does not name the card'),
    ('has-delivers', 'the card has a Delivers: pull request'),
    ('not-done', 'the card is not Done'),
    ('shape', 'needs exactly commit, pr, evidence, added'),
    ('short-commit', 'commit is not 40 hex'),
    ('bad-pr', 'pr is not a number'),
    ('bad-evidence', 'evidence is not one line'),
    ('bad-date', 'added is not a date'),
    ('twice', 'two entries for the card'),
])
def test_a_mapping_entry_that_fails_a_condition_is_refused_by_name_and_writes_nothing(tmp_path, capsys, case, why):
    root, shas = repo(tmp_path, ['one', 'two'])
    one, two = shas['one'], shas['two']
    good = entry(one)
    spec_line = 'Spec: ANYM-10\nmentions ANYM-10'
    merged, others, main = [(7, spec_line, one)], [], DONE
    mapping = {'ANYM-10': good}
    if case == 'not-merged':
        merged, others = [], [('CLOSED', 7, spec_line)]
    elif case == 'off-main':
        mapping = {'ANYM-10': entry(OLD)}
        merged = [(7, spec_line, OLD)]
    elif case == 'other-commit':
        merged = [(7, spec_line, two)]
    elif case == 'not-named':
        merged = [(7, 'Spec: ANYM-9\nmentions ANYM-10', one)]
    elif case == 'absent':
        merged = []
    elif case == 'has-delivers':
        merged = [(7, spec_line, one), (8, 'Delivers: ANYM-10', two)]
    elif case == 'not-done':  # ANYM-798: a Review card may use an entry; the parameter is a Tiden ID, kept
        main, why = main_of(spec(10, 'Backlog')), why + ' or in Review'
    elif case in ('shape', 'short-commit', 'bad-pr', 'bad-evidence', 'bad-date'):
        change = {'shape': {'extra': 1}, 'short-commit': {'commit': 'abc'}, 'bad-pr': {'pr': True},
                  'bad-evidence': {'evidence': 'two\nlines'}, 'bad-date': {'added': 'soon'}}[case]
        mapping = {'ANYM-10': dict(good, **change)}
    elif case == 'twice':
        mapping = '{"ANYM-10": %s, "ANYM-10": %s}' % (json.dumps(good), json.dumps(good))
    write_mapping(root, mapping)
    gh, _ = github(merged, others)
    prod = Prod({A: disp('accepted', 'ANYM-10', note='kept')})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, main) == 0
    if case == 'has-delivers':  # owner 11-11: a Delivers: pull request neither delivers nor refuses an entry
        assert prod.rows[A]['status'] == 'verify_requested' and '(delivered by mapping (#7))' in capsys.readouterr().out
        return
    assert prod.writes == [] and shown(prod, A) == disp('accepted', 'ANYM-10', note='kept')
    assert f'{A} accepted -> no change (mapping refused: {why})' in capsys.readouterr().out


# spec: ANYM-764
def test_a_bad_entry_holds_only_its_own_card(tmp_path, capsys):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'ANYM-10': dict(entry(shas['one']), pr=0), 'ANYM-12': entry(shas['one'])})
    gh, _ = pull_requests({B: [(1, f'Delivers: ANYM-11\nFeedback: {B}', shas['one'])]})
    prod = Prod({A: disp('accepted', 'ANYM-10'), B: disp('accepted', 'ANYM-11'), C: disp('received', 'ANYM-13'),
                 D: disp('accepted', 'ANYM-12')})
    main = main_of(spec(10, 'Done'), spec(11, 'Done'), spec(12, 'Active'), spec(13, 'Active'))
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, main) == 0
    assert prod.rows[B]['status'] == 'verify_requested' and prod.rows[C]['status'] == 'accepted'
    out = capsys.readouterr().out
    assert f'{A} accepted -> no change (mapping refused: pr is not a number)' in out
    assert f'{D} accepted -> no change (mapping refused: the card is not Done or in Review)' in out


# spec: ANYM-764
@pytest.mark.parametrize('status', ['Review', 'Active', 'Backlog'])
def test_a_refused_entry_writes_nothing_for_a_received_item_of_a_card_not_done(tmp_path, capsys, status):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'ANYM-10': entry(shas['one'])})
    # ANYM-798: a Review card's entry is refused only by another condition; the card's status no longer refuses it.
    body, why = (('Spec: ANYM-9\nmentions ANYM-10', 'pull request #7 has no Spec: line naming the card') if status == 'Review'
                 else ('Spec: ANYM-10', 'the card is not Done or in Review'))
    gh, _ = github([(7, body, shas['one'])])
    kept = disp('received', 'ANYM-10', note='kept')
    prod = Prod({A: dict(kept)})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, main_of(spec(10, status))) == 0
    assert prod.writes == [] and shown(prod, A) == kept
    assert f'{A} received -> no change (mapping refused: {why})' in capsys.readouterr().out


# spec: ANYM-798
def test_a_review_card_follows_its_reviewed_mapping_entry_and_names_its_open_check(tmp_path, capsys):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'ANYM-10': entry(shas['one'])})
    gh, _ = github([(7, 'Spec: ANYM-9, ANYM-10', shas['one'])])
    prod = Prod({A: disp('accepted', 'ANYM-10'), B: disp('verified', 'ANYM-10'), C: disp('declined', 'ANYM-10'),
                 D: disp('duplicate', 'ANYM-10')})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, in_review()) == 0
    note = f'Delivered by ANYM-10; live in deedkit@{LIVE[:12]}; the card still waits for {REVIEW_LINE}. Please re-check.'
    assert shown(prod, A) == disp('verify_requested', 'ANYM-10', fixed='deedkit@' + LIVE, note=note)
    assert f'{A} accepted -> verify_requested ANYM-10 deedkit@{LIVE} (delivered by mapping (#7))' in capsys.readouterr().out
    assert [prod.rows[i]['status'] for i in (B, C, D)] == ['verified', 'declined', 'duplicate']


# spec: ANYM-798
def test_a_review_card_with_a_mapping_entry_merged_but_not_live_is_fixed(tmp_path, capsys):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'ANYM-10': entry(shas['one'])})
    gh, _ = github([(7, 'Spec: ANYM-10', shas['one'])])
    prod = Prod({A: disp('accepted', 'ANYM-10')})
    assert follow(tmp_path, prod, root, gh, lambda commit: None, in_review()) == 0
    assert prod.writes == [] and prod.rows[A]['status'] == 'accepted'  # no `fixed` step (owner 11-11)
    assert f'{A} accepted -> no change (not live yet)' in capsys.readouterr().out


# spec: ANYM-798
@pytest.mark.parametrize('status', ['Backlog', 'Active'])
def test_a_mapping_entry_of_a_card_neither_done_nor_in_review_is_refused(tmp_path, capsys, status):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'ANYM-10': entry(shas['one'])})
    gh, calls = github([(7, 'Spec: ANYM-10', shas['one'])])
    prod = Prod({A: disp('accepted', 'ANYM-10', note='kept')})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, main_of(spec(10, status))) == 0
    assert prod.writes == [] and calls == [('merged', A)]  # only the item's own Feedback: search
    assert f'{A} accepted -> no change (mapping refused: the card is not Done or in Review)' in capsys.readouterr().out


# spec: ANYM-798
def test_a_review_card_moved_by_its_entry_keeps_the_first_live_sha_when_it_becomes_done(tmp_path, capsys):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'ANYM-10': entry(shas['one'])})
    gh, _ = github([(7, 'Spec: ANYM-10', shas['one'])])
    prod = Prod({A: disp('accepted', 'ANYM-10')})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, in_review()) == 0
    moved = shown(prod, A)
    assert moved['status'] == 'verify_requested' and moved['fixed_in'] == 'deedkit@' + LIVE
    prod.writes.clear()
    capsys.readouterr()
    assert follow(tmp_path, prod, root, gh, lambda commit: OLD, DONE) == 0
    assert prod.writes == [] and shown(prod, A) == moved
    assert f'{A} verify_requested -> no change (already verify_requested)' in capsys.readouterr().out


def reverted_repo(tmp_path):
    """A git fixture: a delivery and a real `git revert` of it; returns (root, delivery SHA, revert SHA). origin/main
    points at the revert."""
    root, _ = repo(tmp_path, ['base'])
    who = ('-c', 'user.name=t', '-c', 'user.email=t@example.invalid')
    (root / 'delivery.txt').write_text('delivered\n')
    git(root, 'add', 'delivery.txt')
    git(root, *who, 'commit', '-q', '-m', 'delivery')
    delivery = git(root, 'rev-parse', 'HEAD')
    git(root, *who, 'revert', '--no-edit', delivery)
    undo = git(root, 'rev-parse', 'HEAD')
    git(root, 'update-ref', 'refs/remotes/origin/main', undo)
    return root, delivery, undo


# spec: ANYM-798
@pytest.mark.parametrize('status', ['Done', 'Review'])
def test_a_delivery_reverted_on_origin_main_is_refused_and_writes_nothing(tmp_path, capsys, status):
    root, delivery, undo = reverted_repo(tmp_path)
    assert f'This reverts commit {delivery}' in git(root, 'log', '-1', '--format=%B', undo)
    assert git(root, 'merge-base', '--is-ancestor', delivery, 'origin/main') == ''  # the ancestor check alone passes
    write_mapping(root, {'ANYM-10': entry(delivery)})
    gh, _ = github([(7, 'Spec: ANYM-10', delivery)])
    prod = Prod({A: disp('accepted', 'ANYM-10', note='kept')})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, main_of(spec(10, status))) == 0
    assert prod.writes == [] and shown(prod, A) == disp('accepted', 'ANYM-10', note='kept')
    assert f'{A} accepted -> no change (mapping refused: reverted)' in capsys.readouterr().out


# spec: ANYM-798
def test_a_revert_off_origin_main_or_of_another_commit_does_not_refuse(tmp_path):
    root, delivery, undo = reverted_repo(tmp_path)
    write_mapping(root, {'ANYM-10': entry(delivery)})
    gh, _ = github([(7, 'Spec: ANYM-10', delivery)])
    git(root, 'update-ref', 'refs/remotes/origin/main', delivery)  # the revert is only local
    prod = Prod({A: disp('accepted', 'ANYM-10')})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, DONE) == 0
    assert prod.rows[A]['status'] == 'verify_requested'
    other = git(root, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit-tree', '-m',
                f'other\n\nThis reverts commit {OLD}.\nThis reverts commit {delivery[:12]}.', '-p', delivery,
                git(root, 'rev-parse', delivery + '^{tree}'))
    git(root, 'update-ref', 'refs/remotes/origin/main', other)
    prod = Prod({B: disp('accepted', 'ANYM-10')})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, DONE) == 0
    assert prod.rows[B]['status'] == 'verify_requested'


# spec: ANYM-798
def test_a_failed_revert_read_stops_the_run_before_any_write(tmp_path, monkeypatch):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'ANYM-10': entry(shas['one'])})
    gh, _ = github([(7, 'Spec: ANYM-10', shas['one'])])
    prod = Prod({A: disp('accepted', 'ANYM-10')})
    plain = sync.git

    def failing(where, *argv, **kw):
        if argv[0] == 'log':
            raise sync.Refused('git log exited 128')
        return plain(where, *argv, **kw)
    monkeypatch.setattr(sync, 'git', failing)
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, DONE) == 1
    assert prod.writes == []


# spec: ANYM-798
def test_the_mapping_header_is_not_an_entry_and_a_bad_one_stops_the_run(tmp_path, capsys):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'_header': 'one sentence', 'ANYM-10': entry(shas['one'])})
    assert list(sync.mapping_load(root)[0]) == ['ANYM-10'] and sync.mapping_load(root)[1] == {}
    write_mapping(root, {'_header': {'not': 'a sentence'}, 'ANYM-10': entry(shas['one'])})
    prod = Prod({A: disp('accepted', 'ANYM-10')})
    assert follow(tmp_path, prod, root, github([(7, 'Spec: ANYM-10', shas['one'])])[0], lambda commit: LIVE, DONE) == 1
    assert prod.writes == [] and 'mapping refused' in capsys.readouterr().err


# spec: ANYM-764
@pytest.mark.parametrize('text', ['not json', '[]', '{"anym-10": {}}'], ids=['not-json', 'array', 'bad-key'])
def test_an_unreadable_mapping_file_stops_the_run_before_any_write(tmp_path, capsys, text):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, text)
    gh, _ = pull_requests({'ANYM-11': [(1, 'Delivers: ANYM-11', shas['one'])]})
    prod = Prod({A: disp('accepted', 'ANYM-11')})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE) == 1
    assert prod.writes == [] and 'mapping refused' in capsys.readouterr().err


# spec: ANYM-764
def test_two_spec_pull_requests_move_nothing_until_a_reviewed_entry_names_one(tmp_path, capsys):
    root, shas = repo(tmp_path, ['one', 'two'])
    gh, calls = github([(7, 'Spec: ANYM-10', shas['one']), (8, 'Spec: ANYM-10', shas['two'])])
    prod = Prod({A: disp('accepted', 'ANYM-10')})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, DONE) == 0
    assert prod.writes == [] and f'{A} accepted -> no change (no Feedback: pull request)' in capsys.readouterr().out
    assert calls == [('merged', A)]  # no entry: the tool asks nothing further and never derives one
    write_mapping(root, {'ANYM-10': entry(shas['two'], 8)})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE if commit == shas['two'] else None, DONE) == 0
    assert prod.rows[A]['fixed_in'] == 'deedkit@' + LIVE


# spec: ANYM-764
@pytest.mark.parametrize('fail', ['merged', 'all', 'truncated'])
def test_a_failed_or_truncated_spec_listing_ends_the_run_with_no_write(tmp_path, fail):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'ANYM-10': entry(shas['one'])})
    merged = [(7, 'Spec: ANYM-10', shas['one'])]
    prod = Prod({A: disp('accepted', 'ANYM-10')})
    assert follow(tmp_path, prod, root, github(merged, fail=fail)[0], lambda commit: None, DONE) == 1
    assert prod.writes == []
    assert follow(tmp_path, prod, root, github(merged)[0], lambda commit: LIVE, DONE) == 0
    assert prod.rows[A]['status'] == 'verify_requested'


# spec: ANYM-764
def test_the_opt_in_hold_is_kept_on_a_delivered_or_mapped_card(tmp_path):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'ANYM-10': entry(shas['one'])})
    held = disp('received', 'ANYM-10', note=f'{sync.triage.HOLD} (ANYM-10)')
    prod = Prod({A: dict(held)})
    gh, _ = github([(7, 'Spec: ANYM-10', shas['one'])])
    for main in (DONE, main_of(spec(10, 'Review')), main_of(spec(10, 'Active'))):
        assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, main) == 0
        assert prod.writes == [] and shown(prod, A) == held


# spec: ANYM-764
def test_the_hourly_plan_prints_the_new_reasons_without_writing(tmp_path, capsys):
    root, shas = repo(tmp_path, ['one'])
    write_mapping(root, {'ANYM-11': entry(shas['one'])})
    gh, _ = github([(1, f'Delivers: ANYM-10\nFeedback: {A}', shas['one']), (7, 'Spec: ANYM-11', shas['one'])])
    prod = Prod({A: disp('accepted', 'ANYM-10'), B: disp('accepted', 'ANYM-11')})
    main = main_of(dict(spec(10, 'Review'), content=REVIEW_LINE), spec(11, 'Done'))

    def read(*argv):
        return main
    assert sync.main(['auto', '--state', str(state_dir(tmp_path)), '--triage-state', str(triage_dir(tmp_path))], ssh=prod.ssh,
                     read=read, live=lambda commit: LIVE, gh=gh, run=prod.run, root=root, fetch=False) == 0
    out = capsys.readouterr().out
    assert prod.writes == [] and '(live, still in Review)' in out and '(delivered by mapping (#7))' in out


# spec: ANYM-764
def test_the_seeded_mapping_holds_only_anym_171():  # the name is a Tiden ID; ANYM-798 adds three entries beside the seed
    entries, refused = sync.mapping_load(sync.ROOT)
    assert refused == {} and 'ANYM-171' in entries
    assert entries['ANYM-171']['pr'] == 342 and entries['ANYM-171']['commit'] == 'd7ab137d5a28f3c81c15fef3cc2d2872ae1eb421'


# spec: ANYM-798
def test_the_mapping_file_holds_the_four_reviewed_entries_and_all_validate():
    entries, refused = sync.mapping_load(sync.ROOT)
    assert refused == {}  # mapping_load applies the validation: a malformed entry lands here
    assert {card: (row['pr'], row['commit']) for card, row in entries.items()} == {
        'ANYM-171': (342, 'd7ab137d5a28f3c81c15fef3cc2d2872ae1eb421'),
        'ANYM-577': (941, '15196c1a2dccab7827027832b2fba8b15211a9df'),
        'ANYM-1006': (1098, '2d4bad0c3a1f0c855a976c29f4617e926da57207'),
        'ANYM-579': (322, '9a0e6b38d383c6eb831736bd9aa1682070e2c51f'),
        'ANYM-522': (452, 'cbb894101864fbe8e67845291319c2ca7f2e5cfc'),
        'ANYM-657': (560, '89763a956eac1d3cebff6b0f3afe054dd578d971'),
        'ANYM-737': (604, 'ce6c88c0dccec20d6f8ecbd33c3968bcd0c6692a'),
        'ANYM-713': (623, '9cb75eb91cc461764e5b3c3f224d8460c3483754'),
        'ANYM-1004': (1096, '02e0b99b6914005f24df503dcea78c32811c1f01'),
        'ANYM-795': (1099, '8fe84111ce6e55383ca07d2d101b2dddd7619ee6'),
    }
    assert all(entries[card]['added'] == '2026-11-05' for card in ('ANYM-579', 'ANYM-522', 'ANYM-657'))
    assert all(entries[card]['added'] == '2026-11-06' for card in ('ANYM-737', 'ANYM-713'))
    assert 'in a reviewed pull request' in json.loads((sync.ROOT / sync.MAPPING).read_text())[sync.HEADER]


# spec: ANYM-473
@pytest.mark.parametrize('bad', ['truncated', 'export', 'head', 'gh'])
def test_a_failed_or_malformed_read_stops_follow_before_any_write(tmp_path, bad):
    root, shas = repo(tmp_path, ['one'])
    prod = Prod({A: disp('accepted', 'ANYM-10')})
    main = dict(MAIN, pagination={'nextPageToken': 'more', 'totalCount': 9}) if bad == 'truncated' else MAIN
    if bad == 'export':
        prod.rows[A]['status'] = 'nonsense'
    if bad == 'head':
        prod.rows[A]['at'] = START + timedelta(days=1)
        prod.head = START + timedelta(days=2)
        prod.ssh = lambda host, argv, ssh=prod.ssh: ssh(host, argv) if 'export-feedback' not in argv else json.dumps(
            {'untrusted_content': True, 'mode': 'changed', 'export_head': START.isoformat(), 'has_more': False,
             'next_page': None, 'dispositions': [{'id': A, 'status': 'accepted', 'spec_ref': 'ANYM-10',
                                                  'duplicate_of': None, 'fixed_in': None, 'status_note': None,
                                                  'status_changed_at': (START + timedelta(days=1)).isoformat()}]})
    gh, _ = pull_requests({A: [(1, f'Feedback: {A}', shas['one'])] * (sync.PR_LIMIT if bad == 'gh' else 1)})
    assert follow(tmp_path, prod, root, gh, lambda commit: LIVE, main) == 1
    assert prod.writes == []


# spec: ANYM-473
def test_live_that_runs_out_of_budget_refuses_and_never_reads_as_not_live(tmp_path, monkeypatch):
    root, shas = repo(tmp_path, ['delivered', 'plan'])
    snapshot = {'plan_a': {'sha': shas['plan'], 'status': 'applied'}, 'http': {'sha': shas['plan'], 'status': 'serving'},
                'deploy': None, 'pause': {'present': False, 'reason': None}, 'unresolved': [], 'served': []}
    monkeypatch.setattr(sync, 'LIVE_BUDGET', 0)
    live = sync.live_probe('deedkit-prod', root, lambda host: snapshot)
    with pytest.raises(sync.Refused, match='could not tell'):
        live(shas['delivered'])


# spec: ANYM-473
def test_an_unknown_serving_attempt_refuses_only_a_commit_it_could_change(tmp_path):
    root, shas = repo(tmp_path, ['delivered', 'plan'])
    plan, later = shas['plan'], git(root, '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', 'commit-tree', '-m',
                                    'later', '-p', shas['plan'], git(root, 'rev-parse', 'HEAD^{tree}'))
    snapshot = {'plan_a': {'sha': plan, 'status': 'applied'}, 'http': {'sha': plan, 'status': 'serving'}, 'deploy': None,
                'pause': {'present': False, 'reason': None}, 'unresolved': [], 'served': ['e' * 40]}
    live = sync.live_probe('deedkit-prod', root, lambda host: snapshot)
    assert live(later) is None  # git proves the production receipts do not contain it
    with pytest.raises(sync.Refused, match='could not tell'):
        live(shas['delivered'])


# spec: ANYM-473
def test_a_commit_git_does_not_know_refuses(tmp_path):
    root, shas = repo(tmp_path, ['plan'])
    snapshot = {'plan_a': {'sha': shas['plan'], 'status': 'applied'}, 'http': {'sha': shas['plan'], 'status': 'serving'},
                'deploy': None, 'pause': {'present': False, 'reason': None}, 'unresolved': [], 'served': []}
    with pytest.raises(sync.Refused, match='could not tell'):
        sync.live_probe('deedkit-prod', root, lambda host: snapshot)('e' * 40)


# spec: ANYM-473
def test_an_exhausted_budget_stops_the_run_before_an_accepted_item_is_written_fixed(tmp_path, monkeypatch):
    root, shas = repo(tmp_path, ['delivered', 'plan'])
    gh, _ = pull_requests({A: [(1, f'Feedback: {A}', shas['delivered'])]})
    prod = Prod({A: disp('accepted', 'ANYM-10')})
    answer = {'plan_a': {'sha': shas['plan'], 'status': 'applied'}, 'http': {'sha': shas['plan'], 'status': 'serving'},
              'deploy': None, 'pause': {'present': False, 'reason': None}, 'unresolved': [], 'served': []}
    monkeypatch.setattr(sync, 'LIVE_BUDGET', 0)
    monkeypatch.setattr(sync.receipt_watch, 'probe', lambda host: answer)
    assert sync.main(['auto', '--apply', '--state', str(state_dir(tmp_path)), '--triage-state', str(triage_dir(tmp_path))],
                     ssh=prod.ssh, read=lambda *argv: MAIN, live=None, gh=gh, run=prod.run, root=root, fetch=False) == 1
    assert prod.writes == [] and 'could not tell' in synced(tmp_path, 'last-run.json')['error']


# spec: ANYM-473
def test_the_ancestry_of_the_serving_attempts_is_asked_once_across_all_commits(tmp_path, monkeypatch):
    root, shas = repo(tmp_path, ['a', 'b', 'c', 'plan'])
    plan = shas['plan']
    snapshot = {'plan_a': {'sha': plan, 'status': 'applied'}, 'http': {'sha': plan, 'status': 'serving'}, 'deploy': None,
                'pause': {'present': False, 'reason': None}, 'unresolved': [], 'served': [shas['a'], shas['b'], plan]}
    real, asked = subprocess.run, []

    def counted(command, **kwargs):
        asked.append(tuple(command[-2:]))
        return real(command, **kwargs)
    live = sync.live_probe('deedkit-prod', root, lambda host: snapshot)
    monkeypatch.setattr(subprocess, 'run', counted)
    assert [live(shas[name]) for name in ('a', 'b', 'c', 'a')] == [plan] * 4
    assert len(asked) == len(set(asked))


# spec: ANYM-473
def test_live_follows_the_receipt_watch_verdict(tmp_path):
    root, shas = repo(tmp_path, ['old', 'delivered', 'plan'])
    old, delivered, plan = shas['old'], shas['delivered'], shas['plan']
    snapshot = {'plan_a': {'sha': plan, 'status': 'applied'}, 'http': {'sha': plan, 'status': 'serving'},
                'deploy': None, 'pause': {'present': False, 'reason': None}, 'unresolved': [], 'served': []}
    live = sync.live_probe('deedkit-prod', root, lambda host: snapshot)
    assert live(delivered) == plan and live(plan) == plan
    http_old = dict(snapshot, http={'sha': old, 'status': 'serving'})
    assert sync.live_probe('deedkit-prod', root, lambda host: http_old)(delivered) is None
    paused = dict(snapshot, pause={'present': True, 'reason': 'drill'})
    assert sync.live_probe('deedkit-prod', root, lambda host: paused)(plan) is None
    unfinished = dict(snapshot, unresolved=['attempt-7'])
    assert sync.live_probe('deedkit-prod', root, lambda host: unfinished)(plan) is None
    with pytest.raises(sync.Refused):
        sync.live_probe('deedkit-prod', root, lambda host: {'unstable': True})


# spec: ANYM-473
@pytest.mark.parametrize('pagination', [{'has_more': None, 'next_page': 'x'}, {}, {'has_more': False, 'next_page': '2'},
                                        {'has_more': True, 'next_page': None}],
                         ids=['null-with-token', 'missing', 'false-with-token', 'true-without-token'])
def test_malformed_pagination_refuses_the_inventory_before_any_write(tmp_path, pagination):
    prod = Prod({A: disp('verify_requested', 'ANYM-10', fixed='deedkit@' + LIVE), B: disp('accepted', 'ANYM-11')})
    reads = prod.ssh

    def ssh(host, argv):
        reply = reads(host, argv)
        if 'export-feedback' not in argv:
            return reply
        reply = {k: v for k, v in json.loads(reply).items() if k not in ('has_more', 'next_page')}
        return json.dumps(dict(reply, dispositions=reply['dispositions'][:1], **pagination))
    prod.ssh = ssh
    assert apply(tmp_path, prod, {B: disp('accepted', 'ANYM-11', note='n')}, '--apply') == 1
    assert prod.writes == []


class Completed:
    def __init__(self, returncode, stdout='', stderr=''):
        self.returncode, self.stdout, self.stderr = returncode, stdout, stderr


# spec: ANYM-473
@pytest.mark.parametrize('completed, outcome', [
    (Completed(0, '{"updated": 1}'), 'ok'),
    (Completed(1, stderr='Traceback (most recent call last):\nValueError: changed_since_plan: 1 of 2 IDs\n'), 'refused'),
    (Completed(1, stderr='ValueError: not_after_passed\n'), 'refused'),
    (Completed(2, stderr='usage: x\npython -m messaging_service: error: unrecognized arguments: --unchanged-since T\n'),
     'refused'),
    (Completed(1, stderr='psycopg.OperationalError: server closed the connection unexpectedly\n'), 'uncertain'),
    (Completed(255), 'uncertain'), (Completed(-15), 'uncertain'), (Completed(125), 'uncertain'),
    (Completed(2, stderr='python: error: something else\n'), 'uncertain'),
], ids=['ok', 'changed-since-plan', 'not-after', 'old-release', 'database-error', 'ssh', 'signal', 'docker', 'other-2'])
def test_only_an_explicit_setter_refusal_is_definite(monkeypatch, completed, outcome):
    monkeypatch.setattr(sync.subprocess, 'run', lambda argv, **options: completed)
    if outcome == 'ok':
        assert sync.remote_write('deedkit-prod', ['true']) == completed.stdout
        return
    with pytest.raises(sync.Uncertain if outcome == 'uncertain' else sync.Refused) as failure:
        sync.remote_write('deedkit-prod', ['true'])
    assert 'connection' not in str(failure.value)  # remote output is matched, never shown


# spec: ANYM-473
@pytest.mark.parametrize('reply', ['not json', '{"feedback_ids": []}'], ids=['unreadable', 'unexpected'])
def test_an_unconfirmed_reply_keeps_the_pending_record(tmp_path, reply):
    prod = Prod({})
    assert apply(tmp_path, prod, {A: disp('declined')}, '--apply', run=lambda host, argv: reply) == 1
    assert (state_dir(tmp_path) / 'pending.json').exists() and audited(tmp_path)[-1]['outcome'] == 'uncertain'
    assert apply(tmp_path, prod, {B: disp('declined')}, '--apply') == 1 and prod.writes == []


# spec: ANYM-473
@pytest.mark.parametrize('record', [
    {'ids': [], 'target': disp('declined')},
    {'ids': [A, A], 'target': disp('declined')},
    {'ids': ['not-a-uuid'], 'target': disp('declined')},
    {'ids': [A], 'target': {}},
    {'ids': [A], 'target': disp('verified')},
    {'ids': [A], 'target': disp('declined'), 'not_after': 'soon'},
], ids=['no-ids', 'repeated-id', 'bad-id', 'empty-target', 'agent-verdict', 'bad-bound'])
def test_a_malformed_pending_record_never_unblocks_writes(tmp_path, record):
    prod = Prod({})
    state = state_dir(tmp_path)
    state.mkdir(mode=0o700)
    bound = (START + timedelta(hours=2)).isoformat()
    (state / 'pending.json').write_text(json.dumps(dict({'unchanged_since': START.isoformat(), 'not_after': bound},
                                                        **record)))
    assert apply(tmp_path, prod, {B: disp('declined')}, '--apply') == 1
    assert prod.writes == [] and (state / 'pending.json').exists()


# --- auto, status (ANYM-536) -------------------------------------------------------------------------------------

def triage_dir(tmp_path):
    return tmp_path / 'triage-state'


def publish(tmp_path, name, rows, decided=None, legacy=False):
    """A dispositions file as triage publishes it; `legacy` is the ANYM-473 shape without `decided_at`."""
    directory = triage_dir(tmp_path) / 'dispositions'
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text(json.dumps([dict(d, id=i) if legacy else dict(d, id=i, decided_at=decided.isoformat())
                                for i, d in rows.items()]))
    return path


def main_of(*specs):
    return {'requirements': list(specs), 'pagination': {'nextPageToken': '', 'totalCount': len(specs)}}


def carded(n, content, status='Active'):
    return dict(spec(n, status), content=content)


def auto(tmp_path, prod, *extra, main=MAIN, run=None, gh=None):
    def read(*argv):
        assert argv == ('spec', 'list', '--branch', 'main')
        return main
    return sync.main(['auto', '--state', str(state_dir(tmp_path)), '--triage-state', str(triage_dir(tmp_path)), *extra],
                     ssh=prod.ssh, read=read, live=lambda commit: None, gh=gh or (lambda argv: '[]'),
                     run=run or prod.run, root=tmp_path, fetch=False)


def synced(tmp_path, name):
    return json.loads((state_dir(tmp_path) / name).read_text())


def written_ids(prod):
    return [flags(argv)['--id'] for argv in prod.writes]


def triage_state(tmp_path, ids):
    path = triage_dir(tmp_path)
    path.mkdir(parents=True, exist_ok=True)
    sync.triage.snapshot(path, lambda *argv: {'branches': []} if argv[:2] == ('branch', 'list')
                         else main_of(spec(10, 'Active')))
    sync.triage.save(path / 'inbox.json', {i: {'id': i, 'key_id': 'k1', 'principal': 'agent-a',
                                               'created_at': START.isoformat()} for i in ids})
    return path


def decision(i):
    return {'id': i, 'classification': 'reported-bug', 'reason': 'contradicts the card',
            'specs': [{'ref': 'ANYM-10', 'verdict': 'accepted'}], 'primary': 'ANYM-10'}


def crash_on_second_call(prod):
    sent = []

    def run(host, argv):
        sent.append(argv)
        if len(sent) == 2:
            raise KeyboardInterrupt  # the process dies before the second call is answered
        return prod.run(host, argv)
    return run


# spec: ANYM-536
def test_auto_lists_a_file_without_decided_at_as_legacy_and_writes_nothing(tmp_path):
    prod = Prod({A: dict(disp(), at=None)})
    path = publish(tmp_path, '2026-10-26T051125.282458Z.json', {A: disp('declined', note='hand-made')}, legacy=True)
    assert auto(tmp_path, prod, '--apply') == 0
    assert prod.writes == [] and synced(tmp_path, 'last-run.json')['files']['legacy'] == [path.name]
    assert synced(tmp_path, 'applied.json') == {'files': {}}
    # It stays a hand `apply`; `auto --retire` records it complete without a write.
    assert auto(tmp_path, prod, '--retire', str(path)) == 0
    assert auto(tmp_path, prod, '--apply') == 0
    assert prod.writes == [] and synced(tmp_path, 'last-run.json')['files']['legacy'] == []
    assert synced(tmp_path, 'applied.json')['files'][path.name]['retired'] is True


# spec: ANYM-536
def test_a_legacy_decision_republished_after_a_triage_crash_writes_nothing(tmp_path, monkeypatch):
    state = triage_state(tmp_path, [A])
    report = sync.triage.report

    def crash(*argv):
        raise KeyboardInterrupt
    monkeypatch.setattr(sync.triage, 'report', crash)
    with pytest.raises(KeyboardInterrupt):
        sync.triage.record(state, [decision(A)], now=START)  # decided 09:00, crash before publication
    monkeypatch.setattr(sync.triage, 'report', report)
    ledger = json.loads((state / 'ledger.json').read_text())
    del ledger[A]['decided_at']  # an entry written before this card
    sync.triage.save(state / 'ledger.json', ledger)
    prod = Prod({A: disp('declined', note='hand correction')})  # at 10:00
    sync.triage.record(state, [], now=START + timedelta(hours=2))  # published at 11:00
    (published,) = (state / 'dispositions').iterdir()
    assert json.loads(published.read_text())[0]['decided_at'] is None
    assert auto(tmp_path, prod, '--apply') == 0
    assert prod.writes == [] and synced(tmp_path, 'last-run.json')['files']['legacy'] == [published.name]
    assert shown(prod, A) == disp('declined', note='hand correction')


# spec: ANYM-536
def test_a_crash_after_the_first_of_two_batches_writes_only_the_second_next_run(tmp_path):
    prod = Prod({A: dict(disp(), at=None), B: dict(disp(), at=None)})
    path = publish(tmp_path, 'one.json', {A: disp('accepted', 'ANYM-12'), B: disp('declined')}, START)
    with pytest.raises(KeyboardInterrupt):
        auto(tmp_path, prod, '--apply', run=crash_on_second_call(prod))
    assert written_ids(prod) == [[A]]
    assert synced(tmp_path, 'applied.json')['files'][path.name]['rows'][A]['outcome'] == 'written'
    prod.writes.clear()
    assert auto(tmp_path, prod, '--apply') == 1 and prod.writes == []  # the unknown call blocks writes
    prod.clock += timedelta(minutes=20)  # past its not-after bound: it can no longer land
    assert auto(tmp_path, prod, '--apply') == 0
    assert written_ids(prod) == [[B]] and shown(prod, B) == disp('declined')
    assert synced(tmp_path, 'applied.json')['files'][path.name]['complete'] is True
    assert synced(tmp_path, 'last-run.json')['files']['complete'] == [path.name]


# spec: ANYM-536
def test_a_hand_correction_between_runs_is_kept(tmp_path):
    prod = Prod({A: dict(disp(), at=None), B: dict(disp(), at=None)})
    path = publish(tmp_path, 'one.json', {A: disp('accepted', 'ANYM-12'), B: disp('declined')}, START)
    with pytest.raises(KeyboardInterrupt):
        auto(tmp_path, prod, '--apply', run=crash_on_second_call(prod))
    prod.rows[B] = dict(disp('accepted', 'ANYM-11', note='hand correction'), at=prod.tick())
    prod.writes.clear()
    prod.clock += timedelta(minutes=20)
    assert auto(tmp_path, prod, '--apply') == 0
    assert prod.writes == [] and shown(prod, B) == disp('accepted', 'ANYM-11', note='hand correction')
    entry = synced(tmp_path, 'applied.json')['files'][path.name]
    assert entry['rows'][B]['outcome'] == 'superseded' and entry['complete'] is True


# spec: ANYM-536
def test_a_row_republished_after_apply_and_a_hand_correction_writes_nothing(tmp_path):
    state = triage_state(tmp_path, [A])
    sync.triage.record(state, [decision(A)], now=START)
    ledger = json.loads((state / 'ledger.json').read_text())
    ledger[A]['reported'] = False  # triage stopped after publication, before it marked the entry reported
    sync.triage.save(state / 'ledger.json', ledger)
    prod = Prod({A: dict(disp(), at=None)})
    assert auto(tmp_path, prod, '--apply') == 0
    assert shown(prod, A) == disp('accepted', 'ANYM-10', note='contradicts the card')
    prod.rows[A] = dict(disp('declined', 'ANYM-10', note='hand correction'), at=prod.tick())
    sync.triage.record(state, [], now=START + timedelta(hours=2))  # the same row under a newer file name
    first, second = sorted((state / 'dispositions').iterdir())
    assert json.loads(second.read_text())[0]['decided_at'] == START.isoformat()
    prod.writes.clear()
    assert auto(tmp_path, prod, '--apply') == 0
    assert prod.writes == [] and shown(prod, A) == disp('declined', 'ANYM-10', note='hand correction')
    files = synced(tmp_path, 'applied.json')['files']
    assert files[second.name]['rows'][A]['outcome'] == 'superseded' and files[second.name]['complete'] is True


# spec: ANYM-536
def test_a_guard_window_skip_completes_on_the_next_run(tmp_path, capsys):
    prod = Prod({A: disp('received', note='earlier')})
    prod.rows[A]['at'] = START + timedelta(hours=1, minutes=1) - timedelta(seconds=5)  # 5 s before the head
    path = publish(tmp_path, 'one.json', {A: disp('declined')}, START + timedelta(hours=1, minutes=1))
    assert auto(tmp_path, prod, '--apply') == 0
    assert prod.writes == [] and f'{A} received -> no change (changed during read)' in capsys.readouterr().out
    assert synced(tmp_path, 'last-run.json')['files']['open'] == [path.name]
    assert auto(tmp_path, prod, '--apply') == 0
    assert written_ids(prod) == [[A]] and shown(prod, A) == disp('declined')
    assert synced(tmp_path, 'last-run.json')['files']['complete'] == [path.name]


# spec: ANYM-536
def test_an_edited_ledgered_file_is_refused_while_a_second_file_applies(tmp_path, capsys):
    prod = Prod({A: dict(disp(), at=None), B: dict(disp(), at=None)})
    first = publish(tmp_path, 'one.json', {A: disp('declined')}, START)
    assert auto(tmp_path, prod, '--apply') == 0 and written_ids(prod) == [[A]]
    publish(tmp_path, 'one.json', {A: disp('declined', note='edited later')}, START)
    publish(tmp_path, 'two.json', {B: disp('accepted', 'ANYM-12')}, START)
    prod.writes.clear()
    assert auto(tmp_path, prod, '--apply') == 1
    assert written_ids(prod) == [[B]] and shown(prod, A) == disp('declined')
    report = synced(tmp_path, 'last-run.json')
    assert list(report['files']['refused']) == [first.name] and f'REFUSED {first.name}' in capsys.readouterr().err
    assert report['exit'] == 1 and report['files']['complete'] == ['two.json']


# spec: ANYM-536
def test_an_auto_dry_run_records_nothing_and_hand_apply_takes_a_timed_file(tmp_path, capsys):
    prod = Prod({A: dict(disp(), at=None)})
    path = publish(tmp_path, 'one.json', {A: disp('declined')}, START)
    assert auto(tmp_path, prod) == 0
    assert prod.writes == [] and 'dry run' in capsys.readouterr().out
    assert sorted(p.name for p in state_dir(tmp_path).iterdir()) == ['lock']
    assert sync.main(['apply', '--dispositions', str(path), '--state', str(state_dir(tmp_path)), '--apply'],
                     ssh=prod.ssh, run=prod.run) == 0
    assert shown(prod, A) == disp('declined')


LINK = main_of(carded(30, f'Problem: x\nFeedback: {A}, {B}\nHistory: owner 10-26'),
               carded(31, f'History: carded from {C}\n> Feedback: {E}\nFeedback: {D}'),
               carded(32, f'Feedback: {D}'))


# spec: ANYM-536
def test_a_feedback_line_on_exactly_one_card_links_and_other_mentions_do_not(tmp_path):
    prod = Prod({i: disp('received', note='proposed new card agent-platform') for i in (A, B, C, D, E)})
    assert auto(tmp_path, prod, '--apply', main=LINK) == 0
    note = 'Carded as ANYM-30; it follows that card.'
    assert written_ids(prod) == [[A, B]]
    assert shown(prod, A) == shown(prod, B) == disp('accepted', 'ANYM-30', note=note)
    for unlinked in (C, D, E):  # an ID in History or a quote, and an ID on two cards
        assert prod.rows[unlinked]['status'] == 'received'
    report = synced(tmp_path, 'last-run.json')
    assert report['reasons']['several cards'] == [{'feedback': D, 'card': None, 'cards': ['ANYM-31', 'ANYM-32']}]
    assert [row['feedback'] for row in report['waiting_for_card']] == [C, E]
    assert 'proposed new card' not in (state_dir(tmp_path) / 'last-run.json').read_text()  # no note text


# spec: ANYM-536
def test_hourly_report_distinguishes_closed_feedback_without_a_card_from_pending_feedback(tmp_path):
    prod = Prod({A: disp('declined'), B: disp('duplicate', dup=A), C: disp()})
    assert auto(tmp_path, prod, '--apply', main=main_of()) == 0

    report = synced(tmp_path, 'last-run.json')
    assert report['reasons'] == {
        'declined kept': [{'feedback': A, 'card': None}],
        'duplicate kept': [{'feedback': B, 'card': None}],
        'waiting for a card': [{'feedback': C, 'card': None}],
    }
    assert [row['feedback'] for row in report['waiting_for_card']] == [C]
    assert prod.writes == []


# spec: ANYM-570
def test_an_enable_only_hold_is_never_linked_or_followed_even_when_a_card_names_it(tmp_path):
    hold = disp('received', note='waits for the owner: opt-in (ANYM-12)')
    prod = Prod({A: hold, C: hold})  # ANYM-30 in LINK names A and B; no card names C
    assert auto(tmp_path, prod, '--apply', main=LINK) == 0
    assert written_ids(prod) == [[B]]  # B, never set, still links; the held A beside it does not
    assert shown(prod, A) == shown(prod, C) == hold
    report = synced(tmp_path, 'last-run.json')
    assert report['reasons']['opt-in hold'] == [{'feedback': A, 'card': None}, {'feedback': C, 'card': None}]
    assert report['waiting_for_card'] == []


# spec: ANYM-536
def test_a_card_seen_then_absent_is_missing_and_a_never_seen_card_waits_for_main(tmp_path):
    prod = Prod({A: disp('accepted', 'ANYM-40'), B: disp('accepted', 'ANYM-41')})
    assert auto(tmp_path, prod, '--apply', main=main_of(spec(40, 'Active'))) == 0
    assert set(synced(tmp_path, 'cards.json')['seen']) == {'ANYM-40'}
    assert auto(tmp_path, prod, '--apply', main=main_of(spec(39, 'Active'))) == 0
    report = synced(tmp_path, 'last-run.json')
    assert report['reasons']['card missing'] == [{'feedback': A, 'card': 'ANYM-40'}]
    assert report['waiting_for_main'] == [{'feedback': B, 'card': 'ANYM-41', 'age_hours': 1.0}]
    assert prod.writes == [] and prod.rows[A]['status'] == prod.rows[B]['status'] == 'accepted'


# spec: ANYM-536
@pytest.mark.parametrize('bad', ['truncated', 'not-json'])
def test_a_failed_tiden_read_with_a_queued_disposition_writes_and_records_nothing(tmp_path, bad):
    prod = Prod({A: dict(disp(), at=None)})
    publish(tmp_path, 'one.json', {A: disp('declined')}, START)
    if bad == 'truncated':
        main = {'requirements': [spec(10, 'Done')], 'pagination': {'nextPageToken': 'more', 'totalCount': 2}}
        assert auto(tmp_path, prod, '--apply', main=main) == 1
    else:
        def read(*argv):
            raise sync.Refused('tiden spec list: not JSON')
        assert sync.main(['auto', '--apply', '--state', str(state_dir(tmp_path)), '--triage-state',
                          str(triage_dir(tmp_path))], ssh=prod.ssh, read=read, run=prod.run) == 1
    assert prod.writes == [] and not (state_dir(tmp_path) / 'applied.json').exists()
    assert not (state_dir(tmp_path) / 'cards.json').exists()
    report = synced(tmp_path, 'last-run.json')
    assert report['exit'] == 1 and report['error'] and report['last_ok'] is None


# spec: ANYM-536
def test_status_exits_1_when_the_last_good_run_is_stale_or_a_call_blocks_writes(tmp_path, capsys):
    prod = Prod({})
    state = str(state_dir(tmp_path))
    assert sync.main(['status', '--state', state]) == 1  # no run yet
    assert auto(tmp_path, prod, '--apply') == 0
    assert sync.main(['status', '--state', state]) == 0
    report = synced(tmp_path, 'last-run.json')
    later = datetime.fromisoformat(report['last_ok']) + timedelta(hours=3, minutes=1)
    capsys.readouterr()
    assert sync.status_report(state_dir(tmp_path), now=later) == 1
    assert 'ATTENTION no exit-0' in capsys.readouterr().err
    # A failed run keeps the last good time; a call with an unknown outcome blocks writes.
    publish(tmp_path, 'one.json', {A: disp('declined')}, START)

    def timeout(host, argv):
        raise sync.Uncertain('TimeoutExpired')
    assert auto(tmp_path, prod, '--apply', run=timeout) == 1
    blocked = synced(tmp_path, 'last-run.json')
    assert blocked['last_ok'] == report['last_ok'] and blocked['pending']['ids'] == [A]
    assert sync.main(['status', '--state', state]) == 1
    assert 'ATTENTION a call with an unknown outcome blocks writes' in capsys.readouterr().err
    assert oct((state_dir(tmp_path) / 'last-run.json').stat().st_mode & 0o777) == '0o600'


# spec: ANYM-536
def test_a_decision_time_outlives_its_refused_file_after_an_uncertain_call(tmp_path):
    prod = Prod({A: dict(disp(), at=None)})
    publish(tmp_path, 'one.json', {A: disp('declined')}, START)  # decided 09:00

    def timeout(host, argv):
        raise sync.Uncertain('TimeoutExpired')
    assert auto(tmp_path, prod, '--apply', run=timeout) == 1
    prod.rows[A] = dict(disp('accepted', 'ANYM-11', note='hand correction'), at=prod.tick())  # 10:02
    publish(tmp_path, 'one.json', {A: disp('declined', note='edited later')}, START)  # refused from now on
    publish(tmp_path, 'two.json', {A: disp('declined')}, START + timedelta(hours=2))  # an equal row, decided 11:00
    prod.clock += timedelta(minutes=20)  # the uncertain call can no longer land
    assert auto(tmp_path, prod, '--apply') == 1
    assert prod.writes == [] and shown(prod, A) == disp('accepted', 'ANYM-11', note='hand correction')
    assert synced(tmp_path, 'applied.json')['files']['two.json']['rows'][A]['outcome'] == 'superseded'


# spec: ANYM-536
def test_a_never_set_item_links_and_an_unknown_id_refuses_only_its_own_call(tmp_path):
    unknown = IDS[20]
    prod = Prod({A: dict(disp(), at=None)})

    def run(host, argv):
        if unknown in flags(argv)['--id']:
            raise sync.Refused('set-feedback-status refused: unknown_feedback')
        return prod.run(host, argv)
    main = main_of(carded(30, f'Feedback: {A}'), carded(31, f'Feedback: {unknown}'))
    assert auto(tmp_path, prod, '--apply', main=main, run=run) == 0
    assert shown(prod, A) == disp('accepted', 'ANYM-30', note='Carded as ANYM-30; it follows that card.')
    report = synced(tmp_path, 'last-run.json')
    assert report['reasons']['not linked'] == [{'feedback': unknown, 'card': 'ANYM-31'}] and report['written'] == 1
    assert not (state_dir(tmp_path) / 'pending.json').exists()


# spec: ANYM-536
def test_a_feedback_line_in_a_fence_a_comment_or_a_quote_is_not_a_link(tmp_path):
    prod = Prod({i: disp('received') for i in (A, B, C, D)})
    main = main_of(carded(33, f'History: example\n```text\nFeedback: {A}\n```\n<!-- Feedback: {B} -->\n'
                              f'~~~\nFeedback: {C}\n~~~\nFeedback: {D}'),
                   carded(34, f'> Feedback: {D}\n```\nFeedback: {D}\n```'))
    assert auto(tmp_path, prod, '--apply', main=main) == 0
    assert written_ids(prod) == [[D]] and prod.rows[D]['spec_ref'] == 'ANYM-33'
    assert [prod.rows[i]['status'] for i in (A, B, C)] == ['received'] * 3


# spec: ANYM-536
@pytest.mark.parametrize('bad', ['pending', 'tiden'])
def test_a_malformed_pending_record_or_tiden_reply_still_replaces_the_report(tmp_path, bad):
    prod = Prod({})
    assert auto(tmp_path, prod, '--apply') == 0
    good = synced(tmp_path, 'last-run.json')
    if bad == 'pending':
        (state_dir(tmp_path) / 'pending.json').write_text('{')
        assert auto(tmp_path, prod, '--apply') == 1
    else:
        main = {'requirements': [None], 'pagination': {'nextPageToken': '', 'totalCount': 1}}
        assert auto(tmp_path, prod, '--apply', main=main) == 1
    report = synced(tmp_path, 'last-run.json')
    assert report['at'] != good['at'] and report['exit'] == 1 and report['error']
    assert report['last_ok'] == good['last_ok']
    assert report['pending'] == ({'malformed': True} if bad == 'pending' else None)


# spec: ANYM-536
def test_a_superseded_queue_row_stays_superseded_when_follow_moves_the_item(tmp_path):
    root, shas = repo(tmp_path, ['one'])
    gh, _ = pull_requests({A: [(1, f'Feedback: {A}', shas['one'])]})
    prod = Prod({A: disp('accepted', 'ANYM-10')})  # a hand decision at 09:00
    path = publish(tmp_path, 'one.json', {A: disp('declined')}, START - timedelta(hours=1))
    assert sync.main(['auto', '--apply', '--state', str(state_dir(tmp_path)), '--triage-state', str(triage_dir(tmp_path))],
                     ssh=prod.ssh, read=lambda *argv: MAIN, live=lambda commit: LIVE, gh=gh, run=prod.run, root=root,
                     fetch=False) == 0
    assert prod.rows[A]['status'] == 'verify_requested' and flags(prod.writes[0])['--status'] == 'verify_requested'
    assert synced(tmp_path, 'applied.json')['files'][path.name]['rows'][A]['outcome'] == 'superseded'


# spec: ANYM-536
def test_an_unreadable_release_receipt_stops_the_hourly_run_with_its_name_before_any_write(tmp_path, monkeypatch):
    root, shas = repo(tmp_path, ['one'])
    gh, _ = pull_requests({'ANYM-10': [(1, 'Delivers: ANYM-10', shas['one'])]})
    prod = Prod({A: disp('accepted', 'ANYM-10')})
    answer = {'plan_a': None, 'http': None, 'deploy': None, 'pause': {'present': False, 'reason': None},
              'unresolved': ['http-current.json:receipt-unreadable'], 'served': []}
    real = subprocess.run

    def host_answers(command, **kwargs):
        if command[0] == 'ssh':
            return subprocess.CompletedProcess(command, 0, json.dumps(answer), '')
        return real(command, **kwargs)
    monkeypatch.setattr(subprocess, 'run', host_answers)
    assert sync.main(['auto', '--apply', '--state', str(state_dir(tmp_path)), '--triage-state', str(triage_dir(tmp_path))],
                     ssh=prod.ssh, read=lambda *argv: MAIN, live=None, gh=gh, run=prod.run, root=root, fetch=False) == 1
    report = synced(tmp_path, 'last-run.json')
    assert prod.writes == [] and report['exit'] == 1 and 'http-current.json' in report['error']


def launch_agent(tmp_path, checkout=None, **exits):
    """Runs the script of the bb automation the document tells the operator to create (it replaced the macOS
    LaunchAgent's command, with the same steps), with a stub uv that records what ran, and with a stub git (exit
    codes by subcommand) unless a real `checkout` is given. The first result holds the job's environment variables."""
    text = (Path(sync.__file__).parents[1] / 'docs/operations/feedback-triage.md').read_text()
    block = re.search(r'```bash\n(#!/usr/bin/env bash\n.*?)```', text, re.S)
    variables = re.search(r"--name deedkit-feedback-follow .*?--env-json '([^']*)'", text, re.S)
    assert block and variables
    agent = {'EnvironmentVariables': json.loads(variables[1])}
    bin_, log = tmp_path / 'bin', tmp_path / 'ran.log'
    bin_.mkdir(exist_ok=True)
    log.write_text('')
    stubs = {'uv': f'echo "uv $*" >> {log}; exit 7', 'timeout': f'echo "timeout $1" >> {log}; shift; exec "$@"'}
    if checkout is None:
        cases = ' '.join(f'{name}) code={code};;' for name, code in exits.items())
        stubs['git'] = (f'echo "git $*" >> {log}; code=0; case "$1" in {cases} esac; '
                        'if [ "$1" = rev-parse ]; then echo .git/index.lock; fi; exit $code')
    for name, body in stubs.items():
        (bin_ / name).write_text(f'#!/bin/sh\n{body}\n')
        (bin_ / name).chmod(0o755)
    script = tmp_path / 'feedback-follow.sh'
    script.write_text(block[1])
    real_git = shutil.which('git')
    assert real_git
    path = f'{bin_}:{Path(real_git).parent}:/usr/bin:/bin'
    env = {**agent['EnvironmentVariables'], 'PATH': path}
    done = subprocess.run(['bash', str(script)], cwd=checkout or tmp_path, env=env, capture_output=True, text=True,
                          timeout=60)
    return agent, done, log.read_text().splitlines()


SYNC_RUN = 'uv run --no-project --python 3.13 python scripts/feedback_sync.py auto --apply'
PULL = ['timeout 120', 'git fetch -q origin main', 'git merge --ff-only origin/main']
CLEAN = ['git status --porcelain', 'git rev-parse --git-path index.lock']


# spec: ANYM-536
def test_the_launch_agent_pulls_the_checkout_before_the_sync_and_never_waits_on_a_prompt(tmp_path):
    agent, done, ran = launch_agent(tmp_path)
    assert ran == [*PULL, *CLEAN, SYNC_RUN]
    assert done.returncode == 7 and done.stderr == ''  # the sync's own exit code is the automation's
    assert agent['EnvironmentVariables']['GIT_TERMINAL_PROMPT'] == '0'


# spec: ANYM-536
@pytest.mark.parametrize('failure,code,steps', [('fetch', 124, PULL[:2]), ('merge', 3, PULL)])
def test_a_failed_pull_is_logged_with_its_exit_code_and_the_sync_of_the_current_code_still_runs(tmp_path, failure, code, steps):
    _, done, ran = launch_agent(tmp_path, **{failure: code})
    assert ran == [*steps, *CLEAN, SYNC_RUN]
    assert done.returncode == 7 and f'git pull failed (exit {code})' in done.stderr


def checkout_of_a_moving_main(tmp_path):
    """A bare origin, a publisher clone and the job's clone; returns a commit function and the job's clone."""
    origin, publisher, job = tmp_path / 'origin.git', tmp_path / 'publisher', tmp_path / 'job'

    def git(*argv, cwd=tmp_path):
        return subprocess.run(['git', *argv], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()
    git('init', '-q', '--bare', '-b', 'main', str(origin))
    git('clone', '-q', str(origin), str(publisher))

    def publish(content):
        (publisher / 'f.py').write_text(content)
        git('add', 'f.py', cwd=publisher)
        git('-c', 'user.name=T', '-c', 'user.email=t@example.invalid', '-c', 'commit.gpgsign=false', 'commit', '-q', '-m',
            content, cwd=publisher)
        git('push', '-q', 'origin', 'HEAD:main', cwd=publisher)
        return git('rev-parse', 'HEAD', cwd=publisher)
    publish('one')
    git('clone', '-q', str(origin), str(job))
    return publish, job, lambda: git('rev-parse', 'HEAD', cwd=job)


# spec: ANYM-536
def test_the_launch_agent_moves_a_clean_checkout_to_main_before_the_sync_with_real_git(tmp_path):
    publish, job, head = checkout_of_a_moving_main(tmp_path)
    latest = publish('two')
    _, done, ran = launch_agent(tmp_path, checkout=job)
    assert head() == latest and (job / 'f.py').read_text() == 'two'
    assert ran == ['timeout 120', SYNC_RUN] and done.returncode == 7 and done.stderr == ''


# spec: ANYM-536
@pytest.mark.parametrize('leftover', ['f.py', 'new_module.py', '.git/index.lock'])
def test_a_checkout_left_partly_updated_never_reaches_the_sync(tmp_path, leftover):
    publish, job, _ = checkout_of_a_moving_main(tmp_path)
    (job / leftover).write_text('left by an interrupted update')
    publish('two')
    _, done, ran = launch_agent(tmp_path, checkout=job)
    assert SYNC_RUN not in ran and done.returncode == 1 and 'the checkout is not clean' in done.stderr


# spec: ANYM-536
def test_a_nested_fence_hides_its_lines_and_a_comment_opener_in_code_hides_nothing(tmp_path):
    prod = Prod({i: disp('received') for i in (A, B, C, D, E)})
    main = main_of(carded(35, f'````markdown\n```text\nFeedback: {A}\n```\n````\n'
                              f'~~~~\n~~~\nFeedback: {B}\n~~~ not a close\n~~~~\n'
                              f'```html\n<!-- example\n```\nFeedback: {D}'),
                   carded(36, f'<!--\nFeedback: {C}\n-->\n<!-- unclosed\nFeedback: {E}'))
    assert auto(tmp_path, prod, '--apply', main=main) == 0
    assert written_ids(prod) == [[D]] and prod.rows[D]['spec_ref'] == 'ANYM-35'
    assert [prod.rows[i]['status'] for i in (A, B, C, E)] == ['received'] * 4
