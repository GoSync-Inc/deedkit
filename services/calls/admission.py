"""Non-blocking dial interlock shared with the release operator (ANYM-913)."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import stat
import time

REFUSALS = {"maintenance", "maintenance_recovery"}


def initialize(directory):
    """Create once, even with a restrictive umask. Never replace a locked inode."""
    path = directory / "admission.lock"
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDONLY, 0o644)
    except FileExistsError:
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("invalid admission.lock") from None
        return
    try:
        os.fchmod(fd, 0o644)
    finally:
        os.close(fd)


def _record(directory):
    """None means absent. An empty record means unreadable, never absent."""
    try:
        fd = os.open(directory / "admission-block.json", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > 8192:
                return {}
            block = json.loads(os.read(fd, 8192))
        finally:
            os.close(fd)
        if (isinstance(block, dict)
                and all(type(block[k]) is int and block[k] > 0 for k in ("owner_pid", "since", "expected_until"))
                and block["since"] <= block["expected_until"] < 2**63
                and isinstance(block["release"], str) and block["release"]
                and isinstance(block["projects"], list) and block["projects"]
                and all(isinstance(p, str) and p for p in block["projects"])):
            return block
    except FileNotFoundError:
        return None
    except (ValueError, KeyError, OSError, RecursionError):
        pass
    return {}


@contextmanager
def _probe(directory):
    try:
        lock = (directory / "admission.lock").open("rb")
    except OSError:
        yield False, {}
        return
    with lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            held = True
        except OSError:
            yield False, {}
            return
        else:
            held = False
        yield held, _record(directory)


def _status(held, block):
    state, retry = "open", None
    if held:
        state = "maintenance"
        retry = max(15, block["expected_until"] - int(time.time())) if block else 60
    elif block is not None:
        state = "maintenance_recovery"
    return {"state": state, "blocked": state != "open", "since": (block or {}).get("since"),
            "retry_after_seconds": retry}


def status(directory):
    with _probe(directory) as snapshot:
        return _status(*snapshot)


@contextmanager
def permit(directory, error):
    with _probe(directory) as snapshot:
        current = _status(*snapshot)
        if current["blocked"]:
            retry = current["retry_after_seconds"]
            detail = {"since": current["since"], "retryable": retry is not None}
            if retry is None:
                detail["message"] = "No call created. Report interrupted maintenance. Do not retry."
            else:
                detail.update(retry_after_seconds=retry, message=(
                    "No call created. Wait, then retry the same request at most twice. Report continued maintenance."))
            refusal = error(current["state"], 409, detail)
            # The minimum retry hint must not push the authorization deadline forward.
            _, block = snapshot
            if block:
                refusal.expected_until = block["expected_until"]
            raise refusal
        yield


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", required=True, action="store_true")
    parser.parse_args()
    with _probe(Path(os.environ["VOICE_DATA_DIR"])) as (held, block):
        print(json.dumps({"held": held, "block": block}))
        raise SystemExit(0 if held and block else 1)
