"""Consistent online cut of native session files, queues and the exported PG snapshot.

Bracket the PG export with file inventory and SQLite commit counters. Pin the
matching SQLite views only for the local copy, never during checksum, dump or
delivery. No provider client or service lifecycle here.
"""
from contextlib import ExitStack, closing
import hashlib
import os
from pathlib import Path
import shutil
import sqlite3
import stat
import tempfile
import time

from .spool import fsync_dir
from .recovery_state import MAX_BYTES, MAX_FILES, private_path, recovery_sources, snapshot_sources, source_stamp

ATTEMPTS = 8
MAX_SECONDS = 120
READ_WINDOW = 0.75


class Changed(Exception):
    """Only a local capture may be retried, never a delivery or provider action."""


class Unstable(RuntimeError):
    """Keep the existing failure code and the last reason for discarding the cut."""
    def __init__(self, detail):
        super().__init__('online_capture_unstable')
        self.detail = detail


def fingerprint(path):
    info = path.lstat()
    if not (stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
        raise ValueError('recovery_special_file')
    return source_stamp(info)


def inventory(sources, readers):
    result = {}
    total = 0

    def visit(path):
        nonlocal total
        if len(result) >= MAX_FILES:
            raise ValueError('recovery_file_limit')
        result[path] = fingerprint(path)
        if stat.S_ISDIR(result[path].mode):
            with os.scandir(path) as entries:
                for entry in entries:
                    visit(Path(entry.path))
        else:
            total += result[path].size
            if total > MAX_BYTES:
                raise ValueError('recovery_size_limit')
            if path.name.endswith(('-journal', '-wal', '-shm')):
                raise Changed('online_journal_present')
    for source in sources.values():
        root = source['path']
        visit(root)
        # A session file can itself be the configured root. Its journal is a sibling.
        if root in readers and os.path.lexists(root.with_name(root.name + '-journal')):
            raise Changed('online_journal_present')
    return result


def databases(accounts):
    if not accounts:
        raise ValueError('recovery_account_coverage')
    platforms, files = {}, []
    for account, path in accounts.items():
        if path.is_file() and path.suffix == '.session':
            platforms[account] = 'telegram'
            files.append(path)
        elif path.is_dir():
            platforms[account] = 'whatsapp'
            files.extend(path / name for name in ('auth.sqlite', 'capture.sqlite'))
        else:
            raise ValueError('unsupported_online_session')
    return platforms, files


def version(db):
    return db.execute('PRAGMA data_version').fetchone()[0]


def wait_for_writer(paths, deadline):
    """A session writer can batch a minute of changes. Wait without pinning a read view."""
    journals = [path.with_name(path.name + '-journal') for path in paths]
    while any(os.path.lexists(journal) for journal in journals):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Unstable('online_journal_timeout')
        time.sleep(min(0.1, remaining))


def copy_views(readers, versions, cache, deadline):
    """A DELETE-mode SQLite reader may briefly delay commits. Never wait on PG with it held."""
    until = min(deadline, time.monotonic() + READ_WINDOW)

    def progress(status, remaining, pages):
        if time.monotonic() >= until:
            raise Changed('online_read_deadline')

    with ExitStack() as views:
        for path, db in readers.items():
            db.execute('BEGIN')
            views.callback(db.rollback)
            db.execute('SELECT count(*) FROM sqlite_schema').fetchone()
            if version(db) != versions[path]:
                raise Changed('online_sqlite_changed')
        for index, db in enumerate(readers.values()):
            target = cache / str(index)
            with closing(sqlite3.connect(target)) as out:
                db.backup(out, pages=128, progress=progress, sleep=0.005)
            db.rollback()


def seal(recovery, deferred, cache, destination):
    for index, entry in enumerate(deferred.values()):
        if entry is None:
            raise ValueError('online_database_missing')
        target = cache / str(index)
        with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            if db.execute('PRAGMA quick_check(1)').fetchone() != ('ok',):
                raise ValueError('invalid_online_database')
        size = target.stat().st_size
        recovery['logical_bytes'] += size
        if recovery['logical_bytes'] > MAX_BYTES:
            raise ValueError('recovery_size_limit')
        with target.open('rb') as stream:
            os.fsync(stream.fileno())
            digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        obj = destination / digest
        if obj.exists():
            if obj.stat().st_size != size:
                raise RuntimeError('recovery_digest_conflict')
        else:
            target.rename(obj)
        entry.update(bytes=size, sha256=digest)
    fsync_dir(destination)


def online_capture(connection, config, temporary, export):
    accounts, sources = recovery_sources(config, temporary)
    platforms, paths = databases(accounts)
    destination = temporary / 'recovery'
    deadline = time.monotonic() + MAX_SECONDS
    reason = 'online_capture_deadline'
    with ExitStack() as stack:
        readers, identities = {}, {}
        for path in paths:
            private_path(path)
            identities[path] = fingerprint(path).identity
            if not path.is_file() or not path.stat().st_size:
                raise ValueError('invalid_online_database')
            db = stack.enter_context(closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.025)))
            db.execute('PRAGMA trusted_schema=OFF')
            readers[path] = db
        for attempt in range(ATTEMPTS):
            if time.monotonic() >= deadline:
                break
            try:
                versions = {path: version(db) for path, db in readers.items()}
                if any(db.execute('PRAGMA journal_mode').fetchone() != ('delete',) for db in readers.values()):
                    raise ValueError('unsupported_online_database')
                before = inventory(sources, readers)
                if any(path not in before or before[path].identity != identity for path, identity in identities.items()):
                    raise ValueError('online_database_replaced')
                if any(path.suffix in ('.sqlite', '.session', '.db') and path not in readers for path in before):
                    raise ValueError('unsupported_online_database')
                if shutil.disk_usage(temporary).free - sum(before[p].size for p in paths) < 1024**3:
                    raise RuntimeError('backup_disk_reserve')
                cut = export(connection)
                if before != inventory(sources, readers):
                    raise Changed('online_source_changed')
                rows = connection.execute('SELECT id,platform FROM accounts WHERE NOT synthetic').fetchall()
                if {r['id']:r['platform'] for r in rows} != platforms:
                    raise ValueError('recovery_account_coverage')
                with tempfile.TemporaryDirectory(dir=temporary) as cache:
                    copy_views(readers, versions, Path(cache), deadline)
                    # Per-file fsync may outlast the entire gap between two writes.
                    # Materialize only the agreed inventory after releasing all readers.
                    deferred = dict.fromkeys(paths)
                    try:
                        recovery = snapshot_sources(sources, destination, deferred=deferred, inventory=before)
                    except (FileNotFoundError, ValueError) as exc:
                        if isinstance(exc, ValueError) and str(exc) != 'recovery_source_changed':
                            raise
                        raise Changed('online_materialization_changed') from exc
                    if time.monotonic() >= deadline:
                        raise Changed('online_capture_deadline')
                    seal(recovery, deferred, Path(cache), destination)
                return recovery, cut
            except (Changed, FileNotFoundError, ValueError, sqlite3.OperationalError) as exc:
                if isinstance(exc, ValueError) and str(exc) != 'recovery_source_changed':
                    raise
                if isinstance(exc, sqlite3.OperationalError) and getattr(exc, 'sqlite_errorcode', None) not in (
                        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                if isinstance(exc, Changed):
                    reason = exc.args[0]
                elif isinstance(exc, sqlite3.OperationalError):
                    reason = 'online_sqlite_busy'
                else:
                    reason = 'online_source_changed'
                connection.rollback()
                if destination.exists():
                    shutil.rmtree(destination)
                if attempt + 1 < ATTEMPTS:
                    time.sleep(min(0.05 * (attempt + 1), max(0, deadline - time.monotonic())))
                    # An exclusive writer can block data_version before inventory sees the journal.
                    if reason in ('online_journal_present', 'online_sqlite_busy'):
                        # Absence only permits another full attempt, never acceptance of this cut.
                        wait_for_writer(paths, deadline)
    raise Unstable(reason)
