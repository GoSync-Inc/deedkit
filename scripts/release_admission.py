"""Bounded interlock between calls and Plan A stops (ANYM-913). Loaded by production.py."""
from contextlib import ExitStack
import fcntl
import json
import math
import os
from pathlib import Path
import signal
import stat
import subprocess
import tempfile
import time

p = globals().get("p")
if p is None:
    raise ImportError("release_admission.py is loaded by production.py (tool_module)")

LOCK_WAIT = 30
LABEL = "io.deedkit.calls.admission-block"
MARK = "admission-block.json"
LOCK = "admission.lock"


def validate(settings):
    if "call_signaling" in settings:
        names = settings["call_signaling"]
        known = {name for project in settings["projects"] for name in project["services"]}
        if not isinstance(names, list) or any(not isinstance(name, str) or name not in known for name in names):
            raise p.Refused("call_signaling must list configured services")


def guarded(settings, project, services):
    targets = project["services"]
    signaling = settings.get("call_signaling", [s for s, t in targets.items() if t == "runtime"])
    sessions = project.get("sessions", {})
    return any(targets[s] == "calls" or s in signaling or sessions.get(s, {}).get("collector") in signaling
               for s in services)


def bound(project, services, document):
    # Each group has an up --wait 180. A pair can need both groups again for in-step recovery.
    grace = sum(p.grace_seconds(document["services"].get(s, {}).get("stop_grace_period")) or 10 for s in services)
    groups = 2 if p.holder_collectors(project, services) else 1
    checks = p.CALL_PROBE + 60 + groups * p.APPLY_SETTLE_SECONDS
    if p.retained_holders(project, services):
        checks += p.HOLDER_ATTACH_S
    if set(services).intersection(project.get("sessions", {})):
        return math.ceil(checks + 2 * (grace + groups * 180 + p.HOLDER_ATTACH_S + groups * p.APPLY_SETTLE_SECONDS))
    return math.ceil(checks + grace + 180)


def _ids(project, service=None):
    args = ["docker", "ps", "-q", "--all", "--no-trunc", "--filter", "label=com.docker.compose.project=" + project]
    if service:
        args += ["--filter", "label=com.docker.compose.service=" + service]
    return p.run(args, timeout=15).split()


def _stores(settings):
    """Re-discover mounts, even on a stopped container after an interrupted stop."""
    for project in settings.get("projects", []):
        for name, target in project["services"].items():
            if target != "calls":
                continue
            for cid in _ids(project["name"], name):
                info = json.loads(p.run(["docker", "inspect", cid], timeout=15))[0]
                config = info["Config"]
                env = dict(s.partition("=")[::2] for s in config.get("Env") or [])
                mounts = [m for m in info.get("Mounts", []) if m["Destination"] == env.get("VOICE_DATA_DIR", "/data")]
                path = Path(mounts[0]["Source"]) if len(mounts) == 1 and mounts[0]["Type"] == "bind" else None
                yield cid, path, info["State"]["Running"], (config.get("Labels") or {}).get(LABEL) == "1"


def _marker(path):
    try:
        fd = os.open(path / MARK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise p.Refused("admission_block_left: invalid block file")
        value = json.loads(os.read(fd, 8193))
        if not isinstance(value, dict):
            raise ValueError
        return value
    except (ValueError, RecursionError):
        raise p.Refused("admission_block_left: unreadable marker") from None
    finally:
        os.close(fd)


def _paths(settings):
    paths = {path for _, path, _, _ in _stores(settings) if path}
    # During a Docker recreation there may briefly be no container referring to this bind.
    note = Path(settings["state_directory"]) / "admission-active.json"
    if note.exists():
        paths.update(map(Path, p.read(note)["binds"]))
    return sorted(paths)


def ensure_open(settings):
    if any(_marker(path) is not None for path in _paths(settings)):
        raise p.Refused("admission_block_left: inspect status and use admission-clear")


def _open(path):
    fd = os.open(path / LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise p.Refused("admission_unverified: invalid lock")
    return os.fdopen(fd, "rb")


def status(settings):
    records = []
    for path in _paths(settings):
        held = False
        try:
            with _open(path) as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    held = True
                value = _marker(path)
        except FileNotFoundError:
            value = _marker(path)
        if held or value is not None:
            since = (value or {}).get("since")
            records.append({**(value or {}), "held": held,
                            "age_seconds": int(time.time()) - since if type(since) is int else None})
    return records


def _publish(path, record):
    fd, name = tempfile.mkstemp(dir=path, prefix=".admission-")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(record, handle)
            handle.flush()
            os.fchmod(handle.fileno(), 0o644)
            os.fsync(handle.fileno())
        if _marker(path) is not None:
            raise p.Refused("admission_block_left")
        tmp.replace(path / MARK)
    finally:
        tmp.unlink(missing_ok=True)


def _exclusive(stack, paths):
    end = time.monotonic() + LOCK_WAIT
    for path in paths:
        handle = stack.enter_context(_open(path))
        while True:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= end:
                    raise p.Refused("admission_lock_busy") from None
                time.sleep(0.05)


def _remove(path, record):
    if _marker(path) != record:
        raise p.Refused("admission_block_left: marker changed")
    (path / MARK).unlink()


def _step(settings, paths, sha, project, seconds, work):
    start = time.monotonic()
    now = int(time.time())
    record = {"owner_pid": os.getpid(), "release": sha, "projects": [project["name"]],
              "since": now, "expected_until": now + seconds}
    note = Path(settings["state_directory"]) / "admission-active.json"
    p.write(note, {"binds": list(map(str, paths))})
    published = []
    try:
        for path in paths:
            _publish(path, record)
            published.append(path)
        for cid in paths.values():
            try:
                checked = json.loads(p.run(["docker", "exec", cid, "python", "-m", "admission", "--check"],
                                           timeout=15))
                if checked != {"held": True, "block": record}:
                    raise ValueError
            except Exception:
                raise p.Refused("admission_unverified: " + cid) from None
        if p.active_calls(settings):
            return {"busy": True}
        try:
            value = work()
        except subprocess.TimeoutExpired:
            # A daemon may still be stopping a container after the client times out.
            published.clear()
            raise p.Refused("admission_block_left: command timed out") from None
    finally:
        for path in published:
            _remove(path, record)
        if published:
            note.unlink()
    return {"value": value, "held_seconds": round(time.monotonic() - start, 3)}


def _supervise(seconds, step):
    """The CLI is single-threaded. The child inherits the locks and runs Compose in its own group."""
    with tempfile.TemporaryFile() as reply:
        pid = os.fork()
        if pid == 0:
            try:
                os.setpgid(0, 0)
                try:
                    message = step()
                except Exception as exc:
                    message = {"error": str(exc) if isinstance(exc, p.Refused) else type(exc).__name__}
                reply.write(json.dumps(message).encode())
                reply.flush()
                os._exit(0)
            finally:
                os._exit(1)
        deadline = time.monotonic() + seconds
        try:
            while True:
                done, code = os.waitpid(pid, os.WNOHANG)
                if done:
                    break
                if time.monotonic() >= deadline:
                    raise p.Refused("admission_block_left: watchdog expired")
                time.sleep(0.02)
        except BaseException:
            try:
                os.killpg(pid, signal.SIGKILL)
            except ProcessLookupError:
                os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            raise
        if code:
            raise p.Refused("admission_block_left: child exited unexpectedly")
        reply.seek(0)
        result = json.load(reply)
        if "error" in result:
            raise p.Refused(result["error"])
        return result


def voice_paths(settings, *, required):
    def unsupported(reason):
        if required:
            raise p.Refused("admission_unverified: first Telegram transition requires protected Calls: " + reason)
        return {}, reason

    paths = {}
    for cid, path, running, capable in _stores(settings):
        if not running:
            continue
        if not capable or not path or not (path / LOCK).exists():
            reason = "old image" if not capable else "no data bind" if not path else "no lock"
            return unsupported(reason)
        if path in paths:
            raise p.Refused("admission_unverified: multiple owners of the same calls bind")
        paths[path] = cid
    if not paths:
        return unsupported("no calls service")
    return paths, None


def protect(settings, sha, project, services, document, receipts, work, *, deadline=None, required=False):
    if not required and not guarded(settings, project, services):
        return work()
    ensure_open(settings)
    paths, reason = voice_paths(settings, required=required)
    if reason:
        receipts.append({"project": project["name"], "admission_block": "unsupported", "reason": reason})
        return work()
    seconds = bound(project, services, document)
    deadline = deadline or time.monotonic() + p.CALL_WAIT
    while True:
        with ExitStack() as locks:
            _exclusive(locks, paths)
            result = _supervise(seconds, lambda: _step(settings, paths, sha, project, seconds, work))
        if not result.get("busy"):
            receipts.append({"project": project["name"], "admission_block": "held",
                             "held_seconds": result["held_seconds"]})
            return result["value"]
        p.wait_for_calls(settings, deadline)


def _proof(project, since):
    ids = _ids(project)
    if not ids:
        raise p.Refused("admission_clear_unproven: no containers for " + project)
    log = p.run(["docker", "events", "--since", str(since), "--until", str(time.time()),
                 "--filter", "type=container", "--filter", "label=com.docker.compose.project=" + project,
                 "--format", "{{json .}}"], timeout=20)
    pending = {}
    for line in log.splitlines():
        event = json.loads(line)
        cid, action = event["Actor"]["ID"], event["Action"]
        if action in {"kill", "stop"}:
            pending[cid] = "die"
        elif pending.get(cid) == action:
            pending[cid] = "start"
            if action == "start":
                del pending[cid]
    for cid in ids:
        state = json.loads(p.run(["docker", "inspect", cid], timeout=15))[0]["State"]
        if not state["Running"] or state["Status"] != "running" or state.get("Restarting") or state.get("Paused"):
            raise p.Refused("admission_clear_unproven: " + cid + " is not steady")
    if pending:
        raise p.Refused("admission_clear_unproven: " + next(iter(pending)) + " incomplete stop")
    return {"project": project, "checked": ids}


def clear(settings):
    """Called only under the host deploy lock. Never infer completion from elapsed time."""
    known = {project["name"] for project in settings["projects"]}
    blocks = {path: marker for path in _paths(settings) if (marker := _marker(path)) is not None}
    if not blocks:
        raise p.Refused("admission_clear_unproven: no block")
    proofs = []
    with ExitStack() as stack:
        _exclusive(stack, blocks)
        for record in blocks.values():
            pid = record.get("owner_pid")
            projects = record.get("projects")
            if not (type(pid) is int and pid > 0 and type(record.get("since")) is int and record["since"] > 0
                    and isinstance(projects, list) and projects and all(name in known for name in projects)):
                raise p.Refused("admission_clear_unproven: invalid owner record")
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                pass
            else:
                raise p.Refused("admission_clear_unproven: owner still alive")
            proofs.extend(_proof(name, record["since"]) for name in projects)
        receipt = {"status": "cleared", "before": list(blocks.values()), "proofs": proofs, "at": p.now()}
        state = Path(settings["state_directory"])
        p.write(state / f"admission-clear-{time.time_ns()}.json", receipt)
        for path, record in blocks.items():
            _remove(path, record)
        (state / "admission-active.json").unlink(missing_ok=True)
        return receipt


def check_image(image):
    """Exercise the real CLI as the image user, with an isolated fixture bind and no provider network."""
    with tempfile.TemporaryDirectory(prefix="admission-") as root:
        path = Path(root) / "calls"
        path.mkdir()
        # The 0700 parent isolates this synthetic bind. The runner, UID 10001 and the writer share only this child.
        path.chmod(0o777)
        cid = p.run(["docker", "run", "-d", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
                     "--security-opt", "no-new-privileges", "--mount", f"type=bind,source={path},target=/data",
                     "--entrypoint", "python", image, "-c", "import time; time.sleep(90)"], timeout=30).strip()
        try:
            p.run(["docker", "exec", cid, "python", "-c", "import admission, os, pathlib; "
                   "assert os.getuid() == 10001; admission.initialize(pathlib.Path('/data'))"], timeout=15)
            if (path / LOCK).stat().st_mode & 0o777 != 0o644:
                raise p.Refused("calls image created an unreadable lock")
            with _open(path) as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                for release in ("a", "b"):
                    record = {"release": release * 40, "projects": ["fixture"], "owner_pid": 1,
                              "since": 100, "expected_until": 200}
                    p.run(["docker", "exec", "--user", "0", cid, "python", "-c",
                           "import os, sys, pathlib; path=pathlib.Path('/data/marker.tmp'); "
                           "path.write_text(sys.argv[1]); path.chmod(0o644); path.replace('/data/" + MARK + "')",
                           json.dumps(record)], timeout=15)
                    proof = json.loads(p.run(["docker", "exec", cid, "python", "-m", "admission", "--check"], timeout=15))
                    if proof != {"held": True, "block": record} or (path / MARK).stat().st_mode & 0o777 != 0o644:
                        raise p.Refused("calls image did not see the locked bind and replaced marker")
        finally:
            p.run(["docker", "stop", "--time", "1", cid], timeout=15)
