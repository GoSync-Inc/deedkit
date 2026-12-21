"""Exercise the documented controller wrappers without a network, repository or live driver."""
from pathlib import Path
import re
import shutil
import subprocess

import pytest


def wrapper(tmp_path, job, fault):
    text = (Path(__file__).resolve().parents[2] / 'docs/operations/feedback-triage.md').read_text()
    follow, tick = re.findall(r'```bash\n(#!/usr/bin/env bash\n.*?)```', text, re.S)
    if fault == 'locked':
        (tmp_path / 'index.lock').touch()
    stubs = r'''
timeout() { shift; "$@"; }
git() {
  if [[ $1 == "$FAULT" ]]; then echo private-diagnostic >&2; return 72; fi
  if [[ $1 == status && $FAULT == dirty ]]; then echo '?? private-filename'; fi
  if [[ $1 == rev-parse && $FAULT != empty ]]; then echo index.lock; fi
  return 0
}
uv() { echo "${!#}" >> calls; }
'''
    done = subprocess.run([shutil.which('bash')], input=stubs + (tick if job == 'tick' else follow),
                          cwd=tmp_path, env={'PATH': '/nonexistent', 'FAULT': fault},
                          capture_output=True, text=True, timeout=5)
    calls = tmp_path / 'calls'
    return done.returncode, done.stdout + done.stderr, calls.read_text().splitlines() if calls.exists() else []


# spec: ANYM-569
@pytest.mark.parametrize('fault,stage', [
    ('fetch', 'fetch'), ('merge', 'ff-only'), ('status', 'status'), ('dirty', 'dirty'),
    ('rev-parse', 'lock-path'), ('empty', 'lock-path'), ('locked', 'index.lock'), ('none', ''),
])
def test_tick_identifies_checkout_stage_and_keeps_fence_and_status(tmp_path, fault, stage):
    code, output, calls = wrapper(tmp_path, 'tick', fault)
    if not stage:
        assert (code, output, calls) == (0, '', ['fence', 'tick', 'status'])
        return
    assert calls == ['fence', 'status'] and code == 1
    assert f'checkout {stage} ' in output and 'no tick' in output and 'private-' not in output
    if fault in ('fetch', 'merge', 'status', 'rev-parse'):
        assert 'exit 72' in output


# spec: ANYM-536
@pytest.mark.parametrize('fault', ['rev-parse', 'empty'])
def test_follow_does_not_sync_when_the_lock_path_is_unknown(tmp_path, fault):
    code, output, calls = wrapper(tmp_path, 'follow', fault)
    assert code == 1 and calls == []
    assert 'no sync' in output and 'private-' not in output
