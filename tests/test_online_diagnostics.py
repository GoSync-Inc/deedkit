"""No provider or Docker calls. Only the private capture reason crosses the host boundary."""
from contextlib import closing
import errno
import json
import sqlite3
import subprocess
import sys

import psycopg
import pytest

from messaging_service import backup_runner, backup_worker, online_recovery
from test_backup_operations import runner_fixture
from test_coverage_backup import _worker_setup


# spec: ANYM-1009, ANYM-125
@pytest.mark.parametrize('error,detail', [
    (RuntimeError('backup_disk_reserve'), 'backup_disk_reserve'),
    (ValueError('recovery_account_coverage'), 'recovery_account_coverage'),
    (RuntimeError('pg_dump_failed'), 'pg_dump_failed'),
    (subprocess.TimeoutExpired(['PRIVATE_CANARY'], 10), 'pg_dump_timeout'),
    (sqlite3.OperationalError('PRIVATE_CANARY'), 'online_sqlite_error'),
    (psycopg.OperationalError('PRIVATE_CANARY'), 'online_postgres_error'),
    (OSError(errno.ENOSPC, 'PRIVATE_CANARY'), 'online_disk_full'),
    (RuntimeError('PRIVATE_CANARY'), None),
])
def test_worker_keeps_its_public_error_generic(tmp_path, monkeypatch, capsys, error, detail):
    cfg, work, _ = _worker_setup(tmp_path, monkeypatch, 'stream_v2')
    cfg['online_sqlite'] = True

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(backup_worker, 'create_snapshot', fail)
    backup_worker.write_json(work / 'worker.json', cfg)
    monkeypatch.setattr(sys, 'argv', ['worker', '--config', str(work / 'worker.json')])
    monkeypatch.setattr(backup_worker.os, 'umask', lambda _: None)
    with pytest.raises(SystemExit) as failure:
        backup_worker.main()
    assert failure.value.code == 1
    assert json.loads(capsys.readouterr().out) == {'status': 'error', 'code': 'backup_worker_failed'}
    marker = work / 'capture-error.json'
    if detail:
        assert backup_runner.read_json(marker) == {'id': cfg['id'], 'detail': detail}
    else:
        assert not marker.exists()


# spec: ANYM-1009, ANYM-126
@pytest.mark.parametrize('mode', ['current', 'previous', 'foreign', 'arbitrary', 'broken', 'absent'])
def test_only_a_current_capture_reason_survives_job_cleanup(tmp_path, monkeypatch, capsys, mode):
    runner, docker = runner_fixture(tmp_path)
    runner.cfg["delivery_mode"] = "stream_v2"
    runner.cfg['online_sqlite'] = True
    runner.prepare()
    job = runner.journal['id']
    image = 'sha256:' + 'a' * 64
    path = tmp_path / job / 'capture-error.json'
    receipt = {'id': job, 'detail': 'online_journal_present'}
    if mode == 'previous':
        backup_runner.write_json(path, receipt)
    original = docker.call

    def start(*args):
        if args != ('start', runner.journal['container']):
            return original(*args)
        if mode == 'broken':
            path.write_bytes(b'{')
            path.chmod(0o600)
        if mode in ('current', 'foreign', 'arbitrary'):
            if mode == 'foreign':
                receipt['id'] = 'other-job'
            if mode == 'arbitrary':
                receipt['detail'] = 'PRIVATE_CANARY'
            backup_runner.write_json(path, receipt)
        docker.containers[args[1]]['Image'] = image
        docker.containers[args[1]]['State'].update(Running=False, Status='exited', ExitCode=1)
        return ''

    monkeypatch.setattr(docker, 'call', start)
    monkeypatch.setattr(backup_runner, 'config', lambda _: runner.cfg)
    monkeypatch.setattr(backup_runner, 'Runner', lambda _: runner)
    monkeypatch.setattr(backup_runner.os, 'umask', lambda _: None)
    monkeypatch.setattr(backup_runner.signal, "signal", lambda *_: None)
    monkeypatch.setattr(sys, 'argv', ['runner', '--config', 'fixture'])
    with pytest.raises(SystemExit) as failure:
        backup_runner.main()
    assert failure.value.code == 1
    expected = {'status': 'error', 'code': 'backup_job_failed'}
    if mode == 'current':
        expected['detail'] = 'online_journal_present'
    assert json.loads(capsys.readouterr().out) == expected
    status = backup_runner.read_json(tmp_path / 'status.json')
    assert status['abandoned_id'] == job and status['abandoned_fence'] == 'fence_absent'
    assert status['error_code'] == 'backup_capture_failed'
    assert status.get('error_detail') == expected.get('detail')
    assert status.get('error_image') == (image if mode == 'current' else None)
    assert not (tmp_path / job).exists() and not (tmp_path / 'journal.json').exists()
    assert not any(args[-1] in ('tg-id', 'wa-id') for args in docker.calls)
    runner.status('capturing')
    assert 'error_image' not in backup_runner.read_json(tmp_path / 'status.json')


# spec: ANYM-1009
def test_exhausted_capture_identifies_a_journal_without_the_private_path(tmp_path, monkeypatch):
    session = tmp_path / 'private.session'
    with closing(sqlite3.connect(session)) as db:
        db.execute('CREATE TABLE fixture(x)')
    (tmp_path / 'PRIVATE_CANARY-journal').touch()
    monkeypatch.setattr(online_recovery, 'recovery_sources', lambda *_: (
        {'fixture': session}, {'tree': {'path': tmp_path}}))
    monkeypatch.setattr(online_recovery, 'ATTEMPTS', 1)
    with pytest.raises(RuntimeError, match='^online_capture_unstable$') as failure:
        online_recovery.online_capture(type('Connection', (), {'rollback': lambda _: None})(), {}, tmp_path, None)
    assert failure.value.detail == 'online_journal_present'


# spec: ANYM-1009, ANYM-125, ANYM-126
def test_repeated_spool_changes_reach_the_host_as_one_reason(seeded, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from messaging_service import backup
    from test_recovery import recovery_fixture

    store, *_ = seeded
    recovery = recovery_fixture(store, tmp_path)
    session = tmp_path / 'session/example.session'
    session.unlink()
    with closing(sqlite3.connect(session)) as db:
        db.execute('CREATE TABLE fixture(x)')
    cfg, work, _ = _worker_setup(tmp_path, monkeypatch, 'stream_v2')
    work = work.rename(tmp_path / cfg['id'])
    cfg.update(online_sqlite=True, work_directory=str(work))
    backup_worker.write_json(tmp_path / 'recovery.json', recovery)
    monkeypatch.setattr(backup_worker, 'create_snapshot', backup.create_snapshot)
    monkeypatch.setattr(backup_worker, 'Store', lambda *_: SimpleNamespace(pool=store.pool, close=lambda: None))
    export = backup.export_snapshot
    cuts = []

    def race(connection):
        cuts.append(export(connection))
        with (tmp_path / 'spool/pending.json').open('a') as f:
            f.write(' ')
        return cuts[-1]

    monkeypatch.setattr(backup, 'export_snapshot', race)
    monkeypatch.setattr(online_recovery, 'ATTEMPTS', 2)
    with pytest.raises(RuntimeError, match='^online_capture_unstable$'):
        backup_worker.run(cfg)
    assert len(cuts) == 2 and not (work / 'captured.json').exists()
    assert backup_runner._profiles.capture_failure(work, True).detail == 'online_source_changed'
    assert not hasattr(backup_runner._profiles.capture_failure(work, False), 'detail')


# spec: ANYM-1009, ANYM-125
def test_diagnostic_write_failure_preserves_the_capture_exception(tmp_path, monkeypatch):
    cfg, _, _ = _worker_setup(tmp_path, monkeypatch, 'stream_v2')
    cfg['online_sqlite'] = True
    error = RuntimeError('pg_dump_failed')

    def fail(*args, **kwargs):
        raise error

    def unwritable(path, data):
        assert path.name == 'capture-error.json'
        raise OSError(errno.ENOSPC, 'PRIVATE_CANARY')

    monkeypatch.setattr(backup_worker, 'create_snapshot', fail)
    monkeypatch.setattr(backup_worker, 'write_json', unwritable)
    with pytest.raises(RuntimeError) as raised:
        backup_worker.run(cfg)
    assert raised.value is error
