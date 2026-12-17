"""Local writers may start their next batch while the recovery tree is being copied."""
from contextlib import closing
import sqlite3

import pytest

from messaging_service import backup, online_recovery
from messaging_service.collector_state import session_lock
from messaging_service.recovery_state import materialize_recovery
from test_online_backup import database_file
from test_recovery import DUMP, recovery_fixture


# spec: ANYM-1009
def test_next_batch_during_spool_copy_cannot_starve_or_enter_the_cut(seeded, tmp_path, monkeypatch):
    store, *_ = seeded
    config = recovery_fixture(store, tmp_path)
    path = tmp_path / 'session/example.session'
    path.unlink()
    database_file(path)
    sidecar = path.with_name(path.name + '-journal')
    pending = path.parent / 'updates'
    pending.mkdir()
    for i in range(32):
        (pending / str(i)).write_text(str(i))
    copy = online_recovery.snapshot_sources
    snapshot = tmp_path / 'snapshot'
    monkeypatch.setattr(online_recovery, 'ATTEMPTS', 1)

    def resume(*args, **kwargs):
        # Simulate the gap ending at the first expensive filesystem operation.
        writer.execute('INSERT INTO example VALUES(2)')
        assert sidecar.exists()
        (pending / 'next').write_text('later')
        return copy(*args, **kwargs)

    monkeypatch.setattr(online_recovery, 'snapshot_sources', resume)
    with session_lock(path), closing(sqlite3.connect(path, timeout=0)) as writer:
        backup.create_snapshot(store, snapshot, DUMP, config, online_sqlite=True)
        assert sidecar.exists() and writer.in_transaction
        writer.commit()
    materialize_recovery(snapshot, tmp_path / 'restore')
    root = tmp_path / 'restore/telegram-session/root'
    assert not (root / sidecar.name).exists()
    assert {f.name: f.read_text() for f in (root / 'updates').iterdir()} == {str(i): str(i) for i in range(32)}
    with closing(sqlite3.connect(root / path.name)) as db:
        assert db.execute('SELECT seq FROM example').fetchall() == [(1,)]


# spec: ANYM-1009
@pytest.mark.parametrize('race', ['rewrite', 'replace', 'remove'])
def test_file_changed_before_materialization_discards_the_whole_export(seeded, tmp_path, monkeypatch, race):
    store, *_ = seeded
    config = recovery_fixture(store, tmp_path)
    path = tmp_path / 'session/example.session'
    path.unlink()
    database_file(path)
    spool = tmp_path / 'spool/pending.json'
    spool.write_bytes(b'first')
    views = online_recovery.copy_views
    cuts = []

    def mutate(*args):
        views(*args)
        cuts.append(1)
        if len(cuts) == 1:
            if race == 'rewrite':
                spool.write_bytes(b'later')
            elif race == 'replace':
                other = tmp_path / 'other'
                other.write_bytes(b'later')
                other.replace(spool)
            else:
                spool.unlink()
            with closing(sqlite3.connect(path, timeout=0)) as writer:
                writer.executescript('INSERT INTO example VALUES(2);')

    monkeypatch.setattr(online_recovery, 'copy_views', mutate)
    with session_lock(path):
        backup.create_snapshot(store, tmp_path / 'snapshot', DUMP, config, online_sqlite=True)
    assert len(cuts) == 2
    materialize_recovery(tmp_path / 'snapshot', tmp_path / 'restore')
    saved = tmp_path / 'restore/telegram-spool/root/pending.json'
    if race == 'remove':
        assert not saved.exists()
    else:
        assert saved.read_bytes() == b'later'
    with closing(sqlite3.connect(tmp_path / 'restore/telegram-session/root/example.session')) as db:
        assert db.execute('SELECT seq FROM example ORDER BY seq').fetchall() == [(1,), (2,)]


# spec: ANYM-1009
@pytest.mark.parametrize('first_gap,expected', [(0.45, 2), (0.12, 3)])
def test_batched_writer_only_needs_a_gap_for_the_cut(seeded, tmp_path, monkeypatch, first_gap, expected):
    """Use real inventories, PG exports and fsyncs. Charge I/O on a deterministic clock."""
    import os
    from types import SimpleNamespace

    store, *_ = seeded
    config = recovery_fixture(store, tmp_path)
    path = tmp_path / 'session/example.session'
    path.unlink()
    database_file(path)
    for i in range(256):
        (tmp_path / 'spool' / str(i)).write_text(str(i))
    elapsed = 0
    events = iter([(10, None), (10 + first_gap, 3), (70, None), (71.7, 4)])
    event = next(events)
    sync = os.fsync
    walk = online_recovery.inventory
    copy = online_recovery.snapshot_sources
    export = backup.export_snapshot
    cuts = []

    def advance(seconds):
        nonlocal elapsed, event
        elapsed += seconds
        while event and elapsed >= event[0]:
            if event[1] is None:
                writer.commit()
            else:
                writer.execute('INSERT INTO example VALUES(?)', (event[1],))
            event = next(events, None)

    def scan(*args):
        advance(0.08)
        return walk(*args)

    def record_cut(connection):
        cut = export(connection)
        cuts.append(cut['id'])
        return cut

    def flush(fd):
        sync(fd)
        advance(0.008)

    def copy_files(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(os, 'fsync', flush)
            return copy(*args, **kwargs)

    monkeypatch.setattr(online_recovery, 'time', SimpleNamespace(monotonic=lambda: elapsed, sleep=advance))
    monkeypatch.setattr(online_recovery, 'inventory', scan)
    monkeypatch.setattr(online_recovery, 'snapshot_sources', copy_files)
    monkeypatch.setattr(backup, 'export_snapshot', record_cut)
    with session_lock(path), closing(sqlite3.connect(path, timeout=0)) as writer:
        writer.execute('INSERT INTO example VALUES(2)')
        backup.create_snapshot(store, tmp_path / 'snapshot', DUMP, config, online_sqlite=True)
        assert writer.in_transaction and path.with_name(path.name + '-journal').exists()
        writer.commit()
    assert cuts and len(cuts) == len(set(cuts))
    materialize_recovery(tmp_path / 'snapshot', tmp_path / 'restore')
    with closing(sqlite3.connect(tmp_path / 'restore/telegram-session/root/example.session')) as db:
        assert db.execute('SELECT max(seq) FROM example').fetchone() == (expected,)


# spec: ANYM-1009, ANYM-125, ANYM-126
def test_late_file_change_is_reported_without_paths(seeded, tmp_path, monkeypatch):
    from messaging_service import backup_runner, backup_worker

    store, *_ = seeded
    config = recovery_fixture(store, tmp_path)
    path = tmp_path / 'session/example.session'
    path.unlink()
    database_file(path)
    views = online_recovery.copy_views

    def remove(*args):
        views(*args)
        (tmp_path / 'spool/pending.json').unlink()

    monkeypatch.setattr(online_recovery, 'copy_views', remove)
    monkeypatch.setattr(online_recovery, 'ATTEMPTS', 1)
    snapshot = tmp_path / 'snapshot'
    with session_lock(path), pytest.raises(online_recovery.Unstable) as error:
        backup.create_snapshot(store, snapshot, DUMP, config, online_sqlite=True)
    assert not snapshot.exists()
    assert error.value.detail == 'online_materialization_changed'
    work = tmp_path / 'job'
    work.mkdir()
    backup_worker.write_json(work / 'capture-error.json', {'id': work.name, 'detail': error.value.detail})
    assert backup_runner._profiles.capture_failure(work, True).detail == error.value.detail
