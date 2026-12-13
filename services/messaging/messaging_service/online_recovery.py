"""Consistent online cut of native session files, queues and the exported PG snapshot.

SQLite backup() makes a private, committed copy. Keep its read-only connection
open so data_version can invalidate that copy on the next commit. Reuse stable
copies while retrying a busy spool. No provider client or service lifecycle here.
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

from .recovery_state import MAX_BYTES, MAX_FILES, private_path, recovery_sources, snapshot_sources

ATTEMPTS = 8
MAX_SECONDS = 120


class Changed(Exception):
    """Only a local capture may be retried, never a delivery or provider action."""


def fingerprint(path):
    info = path.lstat()
    if not (stat.S_ISDIR(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
        raise ValueError('recovery_special_file')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def inventory(sources):
    result = {}
    total = 0

    def visit(path):
        nonlocal total
        if len(result) >= MAX_FILES:
            raise ValueError('recovery_file_limit')
        result[path] = fingerprint(path)
        if path.is_dir():
            with os.scandir(path) as entries:
                for entry in entries:
                    visit(Path(entry.path))
        else:
            total += result[path][2]
            if total > MAX_BYTES:
                raise ValueError('recovery_size_limit')
            if path.name.endswith(('-journal', '-wal', '-shm')):
                raise Changed()
    for source in sources.values():
        visit(source['path'])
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


def copy_database(source, db, target, deadline):
    def progress(status, remaining, pages):
        if time.monotonic() >= deadline:
            raise RuntimeError('online_capture_timeout')
    size = source.stat().st_size
    if not 0 < size <= MAX_BYTES:
        raise ValueError('invalid_online_database')
    target.unlink(missing_ok=True)
    if shutil.disk_usage(target.parent).free - size < 1024**3:
        raise RuntimeError('backup_disk_reserve')
    with closing(sqlite3.connect(target)) as out:
        out.execute('PRAGMA trusted_schema=OFF')
        db.backup(out, pages=128, progress=progress, sleep=0.01)
        if out.execute('PRAGMA quick_check(1)').fetchone() != ('ok',):
            raise ValueError('invalid_online_database')
    with target.open('rb') as stream:
        os.fsync(stream.fileno())
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    return target, target.stat().st_size, digest


def online_capture(connection, config, temporary, export):
    accounts, sources = recovery_sources(config, temporary)
    platforms, paths = databases(accounts)
    destination = temporary / 'recovery'
    deadline = time.monotonic() + MAX_SECONDS
    if sum(fingerprint(path)[2] for path in paths) > MAX_BYTES:
        raise ValueError('recovery_size_limit')
    with ExitStack() as stack:
        cache = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=temporary)))
        readers, copies, versions, identities = {}, {}, {}, {}
        for path in paths:
            private_path(path)
            identities[path] = fingerprint(path)[:2]
            if not path.is_file():
                raise ValueError('invalid_online_database')
            db = stack.enter_context(closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=0.25)))
            db.execute('PRAGMA trusted_schema=OFF')
            readers[path] = db
        for attempt in range(ATTEMPTS):
            if time.monotonic() >= deadline:
                break
            try:
                for index, (path, db) in enumerate(readers.items()):
                    current = version(db)
                    if versions.get(path) != current:
                        if db.execute('PRAGMA journal_mode').fetchone() != ('delete',):
                            raise ValueError('unsupported_online_database')
                        copies[path] = copy_database(path, db, cache / str(index), deadline)
                        versions[path] = current
                before = inventory(sources)
                if any(before.get(path, ())[:2] != identity for path, identity in identities.items()):
                    raise ValueError('online_database_replaced')
                if any(path.suffix in ('.sqlite', '.session', '.db') and path not in copies for path in before):
                    raise ValueError('unsupported_online_database')
                # The immutable recovery objects have to agree with the same instant.
                # Check the tree again after PG establishes its repeatable-read view.
                recovery = snapshot_sources(sources, destination, sealed=copies)
                cut = export(connection)
                if before != inventory(sources) or any(version(db) != versions[p] for p, db in readers.items()):
                    raise Changed()
                rows = connection.execute('SELECT id,platform FROM accounts WHERE NOT synthetic').fetchall()
                if {r['id']:r['platform'] for r in rows} != platforms:
                    raise ValueError('recovery_account_coverage')
                return recovery, cut
            except (Changed, FileNotFoundError, ValueError, sqlite3.OperationalError) as exc:
                if isinstance(exc, ValueError) and str(exc) != 'recovery_source_changed':
                    raise
                if isinstance(exc, sqlite3.OperationalError) and getattr(exc, 'sqlite_errorcode', None) not in (
                        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                connection.rollback()
                if destination.exists():
                    shutil.rmtree(destination)
                if attempt + 1 < ATTEMPTS:
                    time.sleep(0.05 * (attempt + 1))
    raise RuntimeError('online_capture_unstable')
