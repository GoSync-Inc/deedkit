"""Shared session-directory validation and provider flock, independent of the archive."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat


def trusted(info):
    return info.st_uid in {0,os.geteuid()}


def trusted_real_path(path):
    """Resolve path, refusing any component another non-root user could change.

    As OpenSSH StrictModes: each directory used, including those that resolve a
    symlink (like macOS /tmp), is owned by root or this uid and not group/other
    writable unless sticky; each symlink is owned by root or this uid. Returns the
    real path and the missing tail."""
    real=Path('/'); pending=list(Path(os.getcwd(),path).parts[1:]); links=0
    info=os.lstat(real)
    if not trusted(info) or info.st_mode&0o022: raise RuntimeError('private_session_required')
    while pending:
        name=pending.pop(0)
        if name=='..': real=real.parent; continue  # real holds no symlink, so this is the kernel's parent.
        candidate=real/name
        try: info=os.lstat(candidate)
        except FileNotFoundError: return real,[name,*pending]
        if not trusted(info): raise RuntimeError('private_session_required')
        if stat.S_ISLNK(info.st_mode):
            links+=1
            if links>32: raise RuntimeError('private_session_required')
            target=Path(os.readlink(candidate))
            if target.is_absolute(): real=Path('/')
            pending=[*target.parts[1 if target.is_absolute() else 0:],*pending]; continue
        # A sticky directory protects the entries it does not own.
        if not stat.S_ISDIR(info.st_mode) or info.st_mode&0o022 and not info.st_mode&stat.S_ISVTX:
            raise RuntimeError('private_session_required')
        real=candidate
    return real,[]


def private_session_directory(session):
    """Open the directory that holds a session, its SQLite side files and its lock.

    A file's own 0600 mode does not stop another user from replacing it, so the
    directory must be private, and no other non-root user may change the path to
    it, so the provider's later access by name reaches the checked directory.
    Never repaired."""
    session=Path(session)
    try:
        if session.is_symlink() or session.parent.is_symlink(): raise ValueError('session_symlink')
        real,missing=trusted_real_path(session.parent)
        if '..' in missing: raise RuntimeError('private_session_required')
        if missing:
            real.joinpath(*missing).mkdir(mode=0o700,parents=True,exist_ok=True)
            # Another user may create a missing name first in a sticky directory.
            real,missing=trusted_real_path(session.parent)
            if missing: raise RuntimeError('private_session_required')
        fd=os.open(real,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
    except OSError: raise RuntimeError('private_session_required') from None
    info=os.fstat(fd)
    if info.st_mode&0o077 or not trusted(info):
        os.close(fd); raise RuntimeError('private_session_required')
    return fd


@contextmanager
def session_lock(session):
    """Hold for the whole provider lifetime, including authorization. Never unlink lock."""
    session=Path(session)
    directory=private_session_directory(session)
    try: fd=os.open(session.name+'.owner.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600,dir_fd=directory)
    finally: os.close(directory)
    try:
        try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise RuntimeError('session_already_owned') from None
        yield fd
    finally: os.close(fd)
