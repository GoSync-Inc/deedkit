"""Scheduled Messaging capture must keep every provider connection in its original process."""
import sqlite3
from contextlib import closing
import pytest


from messaging_service import backup, backup_runner
from messaging_service.collector_state import session_lock
from messaging_service.recovery_state import materialize_recovery
from messaging_service.archive import Archive
from test_backup_streaming import streaming_runner
from test_recovery import DUMP, recovery_fixture


# spec: ANYM-1009
def test_online_stream_never_cycles_collectors_even_on_recreation(tmp_path):
    async def send(path, metadata, transfer, timeout, start, completed, stopped=None):
        start(True)
        return {**await completed(), 'status': 'stored', 'duplicate': False}

    runner, docker = streaming_runner(tmp_path, send)
    runner.cfg['online_sqlite'] = True
    runner.prepare()
    job = runner.journal["id"]
    assert runner.journal['stopped'] == []
    runner.run()
    assert not [args for args in docker.calls if args[0] in ('start', 'stop') and args[-1] in ('tg-id', 'wa-id')]
    assert backup_runner.read_json(tmp_path / job / 'worker.json')['online_sqlite'] is True


def database_file(path):
    with closing(sqlite3.connect(path)) as db:
        db.executescript('CREATE TABLE example(seq); INSERT INTO example VALUES(1);')


# spec: ANYM-1009
def test_online_cut_restores_original_sessions_while_owners_keep_writing(seeded, tmp_path, monkeypatch):
    store, *_ = seeded
    config = recovery_fixture(store, tmp_path)
    telegram = tmp_path / 'session/example.session'
    telegram.unlink()
    database_file(telegram)
    directory = tmp_path / 'wa'
    directory.mkdir()
    for name in ('auth.sqlite', 'capture.sqlite'):
        database_file(directory / name)
    archive = Archive(store)
    archive.register('wa', 'whatsapp', 'fixture', synthetic=False, include_chats=['1@c.us'])
    config['accounts'].append({'account': 'wa', 'session_path': str(directory)})
    spool = tmp_path / 'wa-spool'
    spool.mkdir()
    (spool / 'event.json').write_text('before')
    for name, path, kind in [('wa', directory, 'session'), ('wa-spool', spool, 'spool')]:
        config['sources'].append(dict(account='wa', kind=kind, path=str(path), name=name))
    original = backup.database_manifest

    def while_dumping(connection):
        with closing(sqlite3.connect(telegram, timeout=0)) as writer:
            writer.executescript('INSERT INTO example VALUES(2);')
        (spool / 'event.json').unlink()
        return original(connection)

    monkeypatch.setattr(backup, 'database_manifest', while_dumping)
    with session_lock(telegram), session_lock(directory):
        archive.acquire('recovery-fixture', 'owner', 60)
        archive.acquire('wa', 'owner', 60)
        backup.create_snapshot(store, tmp_path / 'snap', DUMP, config, online_sqlite=True)
        materialize_recovery(tmp_path / 'snap', tmp_path / 'quarantine')
        for path in ('telegram-session/root/example.session', 'wa/root/auth.sqlite', 'wa/root/capture.sqlite'):
            with closing(sqlite3.connect(tmp_path / 'quarantine' / path)) as restored:
                assert restored.execute('pragma integrity_check').fetchone() == ('ok',)
                assert restored.execute('SELECT * FROM example').fetchall() == [(1,)]
        assert (tmp_path / 'quarantine/wa-spool/root/event.json').read_text() == 'before'


# spec: ANYM-1009
@pytest.mark.parametrize('race', ['queue', 'commit', 'always'])
def test_online_cut_discards_a_race_before_dumping(seeded, tmp_path, monkeypatch, race):
    from messaging_service import online_recovery
    store, *_ = seeded
    config = recovery_fixture(store, tmp_path)
    telegram = tmp_path / 'session/example.session'
    telegram.unlink()
    database_file(telegram)
    spool = tmp_path / 'spool/pending.json'
    original = backup.export_snapshot
    cuts = []

    def race_export(connection):
        cut = original(connection)
        cuts.append(cut['id'])
        if len(cuts) == 1 or race == 'always':
            if race == 'commit':
                with closing(sqlite3.connect(telegram, timeout=0)) as db:
                    db.executescript('INSERT INTO example VALUES(2);')
            else:
                spool.write_text('later-' + str(len(cuts)))
        return cut

    monkeypatch.setattr(backup, 'export_snapshot', race_export)
    monkeypatch.setattr(online_recovery, 'ATTEMPTS', 2)
    with session_lock(telegram):
        if race == 'always':
            with pytest.raises(RuntimeError, match='online_capture_unstable'):
                backup.create_snapshot(store, tmp_path / 'snap', DUMP, config, online_sqlite=True)
            assert not (tmp_path / 'snap').exists() and not list(tmp_path.glob('.backup-*'))
        else:
            backup.create_snapshot(store, tmp_path / 'snap', DUMP, config, online_sqlite=True)
            materialize_recovery(tmp_path / 'snap', tmp_path / 'restored')
            if race == 'commit':
                with closing(sqlite3.connect(tmp_path / 'restored/telegram-session/root/example.session')) as db:
                    assert db.execute('SELECT * FROM example ORDER BY seq').fetchall() == [(1,), (2,)]
            else:
                assert (tmp_path / 'restored/telegram-spool/root/pending.json').read_text() == 'later-1'
    assert len(cuts) == 2


# spec: ANYM-1009
@pytest.mark.parametrize('damage', ['wal', 'extra', 'link', 'incomplete', 'wrong_provider'])
def test_online_capture_refuses_unsafe_or_unknown_shapes(seeded, tmp_path, damage):
    store, *_ = seeded
    config = recovery_fixture(store, tmp_path)
    telegram = tmp_path / 'session/example.session'
    telegram.unlink()
    database_file(telegram)
    if damage == 'wal':
        with closing(sqlite3.connect(telegram)) as db:
            db.execute('PRAGMA journal_mode=WAL')
    if damage == 'extra':
        database_file(tmp_path / 'session/other.sqlite')
    if damage == 'link':
        (tmp_path / 'session/other').symlink_to(telegram)
    if damage == 'incomplete':
        config['sources'].pop(1)
    if damage == 'wrong_provider':
        config['accounts'][0]['session_path'] = str(telegram.parent)
        telegram.unlink()
        database_file(telegram.parent / 'capture.sqlite')
        database_file(telegram.parent / 'auth.sqlite')
    with pytest.raises(ValueError, match='unsupported_online|special_file|spool_required|account_coverage'):
        backup.create_snapshot(store, tmp_path / 'snap', DUMP, config, online_sqlite=True)
    assert not (tmp_path / 'snap').exists() and not list(tmp_path.glob('.backup-*'))


# spec: ANYM-1009
def test_online_mode_is_explicit_and_cannot_change_mid_capture(tmp_path):
    from test_backup_streaming import dump_timeout_config
    from messaging_service.backup_worker import run

    for wrong in [1, 'true', False, None]:
        with pytest.raises(ValueError, match='invalid_backup_config'):
            dump_timeout_config(tmp_path, delivery_mode='stream_v2', online_sqlite=wrong)
    with pytest.raises(ValueError, match='invalid_backup_config'):
        dump_timeout_config(tmp_path, delivery_mode='staged_v1', online_sqlite=True)
    runner, docker = streaming_runner(tmp_path, None)
    runner.cfg.update(online_sqlite=True)
    runner.prepare()
    runner.cfg.pop('online_sqlite')
    with pytest.raises(ValueError, match='invalid_backup_journal'):
        runner.prepare()
    assert not docker.calls
    with pytest.raises(ValueError, match='invalid_backup_worker_config'):
        run(dict.fromkeys(('id', 'dsn_file', 'files_directory', 'recovery_config_file',
                           'recipient_file', 'work_directory'), 'unused') | {'online_sqlite': True})


# spec: ANYM-1009
def test_active_writer_can_commit_during_copy_verification_without_invalidating_the_cut(seeded, tmp_path, monkeypatch):
    """A steady writer used to starve all attempts while hashing the copied database."""
    from messaging_service import online_recovery
    store, *_ = seeded
    config = recovery_fixture(store, tmp_path)
    path = tmp_path / 'session/example.session'
    path.unlink()
    database_file(path)
    original = online_recovery.hashlib.file_digest
    commits = []

    def commit_while_hashing(stream, *args, **kwargs):
        if str(stream.name).endswith('/0'):
            with closing(sqlite3.connect(path, timeout=0)) as db:
                db.executescript('INSERT INTO example VALUES(2);')
            commits.append(True)
        return original(stream, *args, **kwargs)

    monkeypatch.setattr(online_recovery.hashlib, 'file_digest', commit_while_hashing)
    monkeypatch.setattr(online_recovery, 'ATTEMPTS', 2)
    with session_lock(path):
        backup.create_snapshot(store, tmp_path / 'snap', DUMP, config, online_sqlite=True)
        materialize_recovery(tmp_path / 'snap', tmp_path / 'restore')
    assert commits == [True]
    with closing(sqlite3.connect(tmp_path / 'restore/telegram-session/root/example.session')) as db:
        assert db.execute('SELECT seq FROM example').fetchall() == [(1,)]


# spec: ANYM-1009
@pytest.mark.parametrize('hold_seconds,budget', [(2, 120), (60, 120), (2, 1)])
def test_online_cut_waits_for_a_short_journal_but_never_copies_it(seeded, tmp_path, monkeypatch, hold_seconds, budget):
    from types import SimpleNamespace
    from messaging_service import online_recovery
    store, *_ = seeded
    config = recovery_fixture(store, tmp_path)
    session = tmp_path / 'session/example.session'
    session.unlink()
    database_file(session)
    delays, cuts = [], []
    export = backup.export_snapshot

    def capture(connection):
        cuts.append(export(connection))
        return cuts[-1]

    def wait(seconds):
        delays.append(seconds)
        if sum(delays) >= hold_seconds:
            writer.commit()

    monkeypatch.setattr(online_recovery, 'time', SimpleNamespace(monotonic=lambda: sum(delays), sleep=wait))
    monkeypatch.setattr(online_recovery, 'MAX_SECONDS', budget)
    monkeypatch.setattr(backup, 'export_snapshot', capture)
    snap = tmp_path / 'snap'
    with session_lock(session), closing(sqlite3.connect(session, timeout=0)) as writer:
        writer.execute('INSERT INTO example VALUES(2)')
        assert session.with_name(session.name + '-journal').is_file()
        if hold_seconds >= budget:
            with pytest.raises(online_recovery.Unstable) as failure:
                backup.create_snapshot(store, snap, DUMP, config, online_sqlite=True)
            assert failure.value.detail == 'online_journal_timeout'
            assert writer.in_transaction and not cuts and not snap.exists()
            assert sum(delays) == pytest.approx(budget)
            return
        backup.create_snapshot(store, snap, DUMP, config, online_sqlite=True)
        assert len(cuts) == 1 and not writer.in_transaction
        materialize_recovery(snap, tmp_path / 'restored')
        restored = tmp_path / 'restored/telegram-session/root/example.session'
        assert not restored.with_name(restored.name + '-journal').exists()
        with closing(sqlite3.connect(restored)) as db:
            assert db.execute('SELECT seq FROM example ORDER BY seq').fetchall() == [(1,), (2,)]


# spec: ANYM-1009, ANYM-125, ANYM-126
def test_busy_session_does_not_export_or_exhaust_local_cuts_while_waiting(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from messaging_service import backup_worker, online_recovery
    session = tmp_path / 'busy.session'
    database_file(session)
    source = {'session': {'path': tmp_path}}
    monkeypatch.setattr(online_recovery, 'recovery_sources', lambda *_: ({'example': session}, source))
    elapsed = 0
    rollbacks = []

    def wait(seconds):
        nonlocal elapsed
        assert 0 < seconds <= 1
        elapsed += seconds

    monkeypatch.setattr(online_recovery, 'time', SimpleNamespace(monotonic=lambda: elapsed, sleep=wait))
    connection = SimpleNamespace(rollback=lambda: rollbacks.append(elapsed))
    with closing(sqlite3.connect(session, timeout=0)) as writer:
        writer.execute('INSERT INTO example VALUES(2)')
        with pytest.raises(online_recovery.Unstable) as failure:
            online_recovery.online_capture(connection, {}, tmp_path, lambda _: pytest.fail('unexpected export'))
        work = tmp_path / '20260101T000000Z-1234567890abcdef'
        work.mkdir()
        backup_worker.record_capture_error(work, work.name, failure.value)
        reason = backup_runner._profiles.capture_failure(work, True, 'private-tag')
        assert reason.detail == 'online_journal_timeout' and reason.image is None
        assert not hasattr(backup_runner._profiles.capture_failure(work, False), 'detail')
        assert elapsed == pytest.approx(online_recovery.MAX_SECONDS)
        assert rollbacks == [0]
        assert writer.in_transaction and session.with_name(session.name + '-journal').is_file()
        writer.commit()


# spec: ANYM-1009
def test_journal_after_export_discards_snapshot_before_waiting(seeded, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from messaging_service import online_recovery
    store, *_ = seeded
    config = recovery_fixture(store, tmp_path)
    session = tmp_path / 'session/example.session'
    session.unlink()
    database_file(session)
    spool = tmp_path / 'spool/pending.json'
    export = backup.export_snapshot
    cuts = []
    elapsed = 0

    def race(connection):
        cut = export(connection)
        cuts.append(connection)
        if len(cuts) == 1:
            writer.execute('INSERT INTO example VALUES(2)')
        return cut

    def wait(seconds):
        nonlocal elapsed
        assert cuts[0].info.transaction_status.name == 'IDLE'
        elapsed += seconds
        if elapsed >= 36 and writer.in_transaction:
            spool.write_text('changed during wait')
            writer.commit()

    monkeypatch.setattr(online_recovery, 'time', SimpleNamespace(monotonic=lambda: elapsed, sleep=wait))
    monkeypatch.setattr(backup, 'export_snapshot', race)
    with session_lock(session), closing(sqlite3.connect(session, timeout=0)) as writer:
        backup.create_snapshot(store, tmp_path / 'snap', DUMP, config, online_sqlite=True)
        assert len(cuts) == 2 and not writer.in_transaction
    materialize_recovery(tmp_path / 'snap', tmp_path / 'restored')
    assert (tmp_path / 'restored/telegram-spool/root/pending.json').read_text() == 'changed during wait'
    with closing(sqlite3.connect(tmp_path / 'restored/telegram-session/root/example.session')) as db:
        assert db.execute('SELECT seq FROM example ORDER BY seq').fetchall() == [(1,), (2,)]


# spec: ANYM-1009
@pytest.mark.parametrize('writer_mode', ['exclusive', 'file_root'])
def test_online_cut_waits_when_inventory_cannot_see_the_journal(seeded, tmp_path, monkeypatch, writer_mode):
    from types import SimpleNamespace
    from messaging_service import online_recovery
    store, *_ = seeded
    config = recovery_fixture(store, tmp_path)
    session = tmp_path / 'session/example.session'
    session.unlink()
    database_file(session)
    if writer_mode == 'file_root':
        config['sources'][0]['path'] = str(session)
    elapsed = 0

    def wait(seconds):
        nonlocal elapsed
        elapsed += seconds
        if elapsed >= 3:
            writer.commit()

    monkeypatch.setattr(online_recovery, 'time', SimpleNamespace(monotonic=lambda: elapsed, sleep=wait))
    snap = tmp_path / 'snap'
    with session_lock(session), closing(sqlite3.connect(session, timeout=0)) as writer:
        if writer_mode == 'exclusive':
            # A writer may already hold an exclusive lock when the worker reads data_version.
            writer.execute('BEGIN EXCLUSIVE')
        writer.execute('INSERT INTO example VALUES(2)')
        assert session.with_name(session.name + '-journal').is_file()
        backup.create_snapshot(store, snap, DUMP, config, online_sqlite=True)
        assert not writer.in_transaction
    materialize_recovery(snap, tmp_path / 'restore')
    root = tmp_path / 'restore/telegram-session/root'
    restored = root if writer_mode == 'file_root' else root / session.name
    with closing(sqlite3.connect(restored.as_uri() + '?mode=ro', uri=True)) as db:
        assert db.execute('SELECT seq FROM example ORDER BY seq').fetchall() == [(1,), (2,)]
