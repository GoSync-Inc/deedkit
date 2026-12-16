"""Private command receipts, device reservations, and bounded file storage."""

import base64
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import time
import uuid

from . import bb_images
from .bb_conversation import Progress
from .config import Refused

MAX_FILE = 256 * 1024 * 1024
MAX_STORAGE = 512 * 1024 * 1024
# What a refused session call says to do next, by holder (ANYM-1001).
NEXT_ACTIONS = {
    "free": "acquire_a_new_session",
    "own": "another_session_of_this_key_holds_the_phone_wait_for_expires_at_or_its_release",
    "other": "another_principal_holds_the_phone_try_again_later",
}


def identifier(value):
    try:
        return str(uuid.UUID(value))
    except (ValueError, TypeError, AttributeError):
        raise Refused("invalid_identifier", 422) from None


class Store:
    def __init__(self, directory):
        self.bb_progress = Progress()
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.directory.chmod(0o700)
        self.files = self.directory / "files"
        self.files.mkdir(mode=0o700, exist_ok=True)
        self.lock_fd = os.open(self.directory / "service.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(self.lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(self.lock_fd)
            raise ValueError("state_directory_already_in_use") from None
        self.bb_uploads = self.directory.absolute() / "bb-uploads"
        bb_images.recover_uploads(self.bb_uploads)
        self.db = sqlite3.connect(self.directory / "state.sqlite3")
        (self.directory / "state.sqlite3").chmod(0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS operations (
                owner TEXT, id TEXT, fingerprint TEXT, state TEXT, result TEXT,
                PRIMARY KEY(owner, id));
            CREATE TABLE IF NOT EXISTS operation_requests (
                owner TEXT, id TEXT, identity TEXT, PRIMARY KEY(owner,id));
            CREATE TABLE IF NOT EXISTS files (
                owner TEXT, id TEXT, complete INTEGER, PRIMARY KEY(owner, id));
            CREATE TABLE IF NOT EXISTS reservations (
                device TEXT PRIMARY KEY, owner TEXT, token TEXT, expires REAL);
            CREATE TABLE IF NOT EXISTS reservation_options (device TEXT PRIMARY KEY, seconds INTEGER);
            CREATE TABLE IF NOT EXISTS flows (owner TEXT, name TEXT, version TEXT, source TEXT,
                PRIMARY KEY(owner, name));
        """)
        # A crashed process may already have acted on the phone. Never replay it.
        self.db.execute("UPDATE operations SET state='unknown' WHERE state='running'")
        self.db.commit()
        from .library import Library
        self.library = Library(self)
        from .courier_goal import Goals  # ANYM-978
        self.goals = Goals(self.db)

    def close(self):
        self.db.close()
        os.close(self.lock_fd)

    def reserve(self, owner, device, action, token=None, seconds=300):
        row = self.db.execute("SELECT * FROM reservations WHERE device=?", (device,)).fetchone()
        active = row and row["expires"] > time.time()
        if action == "acquire":
            if active:
                raise self.refusal("device_reserved", owner, device)
            token = str(uuid.uuid4())
        elif not active or row["owner"] != owner or row["token"] != token:
            raise self.refusal("reservation_expired_or_forbidden", owner, device)
        if action == "release":
            self.db.execute("DELETE FROM reservations WHERE device=?", (device,))
            self.db.execute("DELETE FROM reservation_options WHERE device=?", (device,))
            self.db.commit()
            return {"device_id": device, "released": True}
        self.db.execute("INSERT OR REPLACE INTO reservation_options VALUES(?,?)", (device, seconds))
        expires = time.time() + seconds
        self.db.execute("INSERT OR REPLACE INTO reservations VALUES(?,?,?,?)", (device, owner, token, expires))
        self.db.commit()
        return {"device_id": device, "session_id": token, "expires_at": expires}

    def session_state(self, owner, device):
        """`free`, `own` or `other` for one device (ANYM-985): a live reservation is the caller's or another's.

        An expired reservation reads free, as `reserve` treats it. Neither the token nor the other owner leaves.
        """
        row = self.db.execute("SELECT owner, expires FROM reservations WHERE device=?", (device,)).fetchone()
        if not row or row["expires"] <= time.time():
            return "free"
        return "own" if row["owner"] == owner else "other"

    def refusal(self, code, owner, device):
        """`code` naming who holds the phone (ANYM-1001): `free`, `own` or `other` as `session_state` reads it.

        Only a lease of the caller's own key shows its end; no session id or principal name ever leaves."""
        holder = self.session_state(owner, device)
        error = Refused(code)
        error.extra = {"holder": holder, "next_action": NEXT_ACTIONS[holder]}
        if holder == "own":
            row = self.db.execute("SELECT expires FROM reservations WHERE device=?", (device,)).fetchone()
            error.extra["expires_at"] = row["expires"]
        return error

    def check_reservation(self, owner, device, token):
        row = self.db.execute("SELECT * FROM reservations WHERE device=?", (device,)).fetchone()
        if not row or row["expires"] <= time.time() or row["owner"] != owner or row["token"] != token:
            raise self.refusal("reservation_expired_or_forbidden", owner, device)

    def reservation_window(self, owner, device, token):
        self.check_reservation(owner, device, token)
        row = self.db.execute('SELECT seconds FROM reservation_options WHERE device=?', (device,)).fetchone()
        return min(900, row['seconds'] if row else 300)

    def touch(self, owner, device, token, *, until=None):
        self.check_reservation(owner, device, token)
        row = self.db.execute("SELECT seconds FROM reservation_options WHERE device=?", (device,)).fetchone()
        seconds = row["seconds"] if row else 300
        expires = time.time() + seconds
        if until is not None:
            expires = min(expires, until)
            if expires <= time.time():
                raise Refused('supervision_expired')
            # A bounded renewal cannot shorten an existing owner/other-task reservation.
            previous = self.db.execute('SELECT expires FROM reservations WHERE device=?', (device,)).fetchone()
            expires = max(previous['expires'], expires)
        self.db.execute("UPDATE reservations SET expires=? WHERE device=?", (expires, device))
        self.db.commit()
        return expires

    def flow(self, owner, action, name, source, version):
        if action == 'list':
            rows = self.db.execute('SELECT name,version FROM flows WHERE owner=? ORDER BY name', (owner,))
            return {'flows': [dict(row) for row in rows]}
        return self.library.manage(owner, action=action, name=name, source=source, version=version)

    def replay(self, owner, request_id, identity):
        row = self.db.execute('SELECT identity FROM operation_requests WHERE owner=? AND id=?', (owner, request_id)).fetchone()
        if row is None:
            return None
        if row['identity'] != hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest():
            raise Refused('request_id_conflict')
        return self.operation(owner, request_id)

    def operation(self, owner, request_id):
        row = self.db.execute("SELECT * FROM operations WHERE owner=? AND id=?", (owner, request_id)).fetchone()
        if row is None:
            raise Refused("not_found", 404)
        return {"request_id": request_id, "state": row["state"], **json.loads(row["result"] or "{}")}

    def admit(self, owner, request_id, payload, identity=None, metadata=None):
        fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
        row = self.db.execute("SELECT * FROM operations WHERE owner=? AND id=?", (owner, request_id)).fetchone()
        if row:
            if row["fingerprint"] != fingerprint:
                raise Refused("request_id_conflict")
            return False
        with self.db:
            self.db.execute("INSERT INTO operations VALUES(?,?,?,'running',?)",
                            (owner, request_id, fingerprint, json.dumps(metadata or {})))
            if identity is not None:
                self.db.execute('INSERT INTO operation_requests VALUES(?,?,?)',
                                (owner, request_id, hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()))
        return True

    def progress(self, owner, request_id, progress, data):
        """Step progress and the keys read so far of a running operation. A finished or unknown row is left alone,
        and finish() never carries either into the final receipt."""
        row = self.db.execute("SELECT result FROM operations WHERE owner=? AND id=? AND state='running'",
                              (owner, request_id)).fetchone()
        if row is None:
            return
        result = {**json.loads(row["result"] or "{}"), "progress": progress, "data": data}
        self.db.execute("UPDATE operations SET result=? WHERE owner=? AND id=? AND state='running'",
                        (json.dumps(result), owner, request_id))
        self.db.commit()

    def finish(self, owner, request_id, state, result):
        previous = self.operation(owner, request_id)
        metadata = {'library': previous['library']} if 'library' in previous else {}
        self.db.execute("UPDATE operations SET state=?, result=? WHERE owner=? AND id=?",
                        (state, json.dumps({**metadata, **result}), owner, request_id))
        self.db.commit()

    def path(self, owner, file_id):
        owner_dir = self.files / hashlib.sha256(owner.encode()).hexdigest()
        owner_dir.mkdir(mode=0o700, exist_ok=True)
        return owner_dir / identifier(file_id)

    def file(self, owner, file_id, complete=True):
        file_id = identifier(file_id)
        row = self.db.execute("SELECT complete FROM files WHERE owner=? AND id=?", (owner, file_id)).fetchone()
        if row is None or (complete and not row["complete"]):
            raise Refused("file_not_found_or_incomplete", 404)
        return self.path(owner, file_id)

    def quota(self, additional):
        used = sum(p.stat().st_size for p in self.files.glob("*/*") if p.is_file())
        if used + additional > MAX_STORAGE:
            raise Refused("storage_full", 507)

    def upload(self, owner, file_id, offset, data, final):
        try:
            content = base64.b64decode(data, validate=True)
        except ValueError:
            raise Refused("invalid_base64", 422) from None
        if len(content) > 32768 or offset + len(content) > MAX_FILE:
            raise Refused("file_too_large", 413)
        path = self.path(owner, file_id)
        row = self.db.execute("SELECT complete FROM files WHERE owner=? AND id=?", (owner, file_id)).fetchone()
        if row is None:
            if offset != 0:
                raise Refused("invalid_offset")
            self.db.execute("INSERT INTO files VALUES(?,?,0)", (owner, file_id))
            self.db.commit()
        size = path.stat().st_size if path.exists() else 0
        complete = bool(row and row["complete"])
        if offset > size or (final and offset + len(content) < size):
            raise Refused("invalid_offset")
        existing = b""
        if path.exists():
            with path.open("rb") as stream:
                stream.seek(offset)
                existing = stream.read(len(content))
        if existing != content[:len(existing)] or (complete and offset + len(content) > size):
            raise Refused("file_content_conflict")
        # Resume an identical chunk even if a crash left only its prefix on disk.
        remaining = content[len(existing):]
        self.quota(len(remaining))
        with path.open("ab") as stream:
            stream.write(remaining)
            stream.flush()
            os.fsync(stream.fileno())
        path.chmod(0o600)
        self.db.execute("UPDATE files SET complete=? WHERE owner=? AND id=?",
                        (int(final or complete), owner, file_id))
        self.db.commit()
        return {"file_id": file_id, "size": path.stat().st_size, "complete": final or complete}

    def save(self, owner, content):
        self.quota(len(content))
        file_id = str(uuid.uuid4())
        path = self.path(owner, file_id)
        with path.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        path.chmod(0o600)
        self.db.execute("INSERT INTO files VALUES(?,?,1)", (owner, file_id))
        self.db.commit()
        return {"file_id": file_id, "size": len(content), "sha256": hashlib.sha256(content).hexdigest()}

    def save_path(self, owner, source):
        size = source.stat().st_size
        self.quota(size)
        digest = hashlib.sha256()
        with source.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
        file_id = str(uuid.uuid4())
        target = self.path(owner, file_id)
        os.replace(source, target)
        target.chmod(0o600)
        self.db.execute("INSERT INTO files VALUES(?,?,1)", (owner, file_id))
        self.db.commit()
        return {"file_id": file_id, "size": size, "sha256": digest.hexdigest()}

    def delete_file(self, owner, file_id):
        # Repeating a cleanup after a lost response is safe.
        self.path(owner, file_id).unlink(missing_ok=True)
        self.db.execute("DELETE FROM files WHERE owner=? AND id=?", (owner, file_id))
        self.db.commit()
        return {"file_id": file_id, "deleted": True}
