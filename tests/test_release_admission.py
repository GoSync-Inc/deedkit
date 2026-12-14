"""ANYM-913. All Docker state and calls are synthetic."""
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import time

import pytest

from scripts import production as p
from test_production import no_apply_settle, no_host_state, no_unconfirmed_probes  # noqa: F401

SHA = "a" * 40
PROJECT = {"name": "edge", "services": {"tg": "runtime", "web": "runtime", "holder": "telegram-holder",
                                        "gw": "gateway"}, "sessions": {"holder": {"collector": "tg"}}}
VOICE = {"name": "voice", "services": {"phone": "calls"}}
DOCUMENT = {"services": {"tg": {"stop_grace_period": "40s"}}}


@pytest.fixture
def host(tmp_path, monkeypatch):
    settings = {"projects": [PROJECT, VOICE], "state_directory": str(tmp_path), "call_signaling": ["tg"]}
    (tmp_path / "admission.lock").touch()
    block = tmp_path / "admission-block.json"
    state = {"label": True, "readback": True, "status": "running", "events": []}

    def run(args, **kwargs):
        if args[1] == "ps":
            return "phone-id" if "label=com.docker.compose.project=voice" in args else "signal-id"
        if args[1] == "inspect":
            return json.dumps([{"Id": args[2], "Config": {"Labels": {
                "io.deedkit.calls.admission-block": "1" if state["label"] else "0"}},
                "State": {"Running": True, "Status": state["status"]},
                "Mounts": [{"Destination": "/data", "Type": "bind", "Source": str(tmp_path)}]}])
        if args[1] == "exec":
            assert args[2:] == ["phone-id", "python", "-m", "admission", "--check"]
            return json.dumps({"held": state["readback"], "block": p.read(block)})
        if args[1] == "events":
            return "\n".join(json.dumps({"Action": event, "Actor": {"ID": "signal-id"}}) for event in state["events"])
        pytest.fail("unexpected command " + str(args))

    monkeypatch.setattr(p, "run", run)
    monkeypatch.setattr(p, "active_calls", lambda _: [])
    return settings, block, state


# spec: ANYM-913, ANYM-443
def test_call_admission_enrollment_preserves_applied_digest_and_bootstraps_all_tool_files(host):
    settings, _, _ = host
    previous = {k: v for k, v in settings.items() if k != "call_signaling"}
    assert p.settings_digest(settings) == p.settings_digest(previous)
    assert p.settings_digest({**settings, "projects": [VOICE]}) != p.settings_digest(previous)

    # The manual bootstrap copies the modules, then records each path and its matching blob.
    docs = (Path(__file__).resolve().parents[1] / "docs/operations/production.md").read_text()
    block = docs.split("Bootstrap, once, by hand", 1)[1].split("sudo chmod 0644", 1)[0]
    copied = block.split("for f in ", 1)[1].split("; do", 1)[0].split()
    recorded = re.findall(r'"(scripts/[^"]+\.py)": "%s"', block)
    resolved = re.findall(r'rev-parse \$sha:(scripts/[^)]+\.py)\)', block)
    assert sorted(copied) == sorted(p.TOOL_FILES.values())
    assert recorded == resolved and sorted(recorded) == sorted(p.TOOL_FILES)


# spec: ANYM-913
def test_call_signaling_default_explicit_and_holder(host):
    settings, _, _ = host
    for services, expected in ((["gw"], False), (["tg"], True), (["web"], False), (["holder"], True)):
        assert p.admission.guarded(settings, PROJECT, services) == expected
    assert p.admission.guarded(settings, VOICE, ["phone"])
    del settings["call_signaling"]
    assert p.admission.guarded(settings, PROJECT, ["web"])
    assert p.admission.guarded(settings, PROJECT, ["holder"])
    assert not p.admission.guarded(settings, PROJECT, ["gw"])
    settings["call_signaling"] = ["absent"]
    with pytest.raises(p.Refused, match="call_signaling"):
        p.admission.validate(settings)


# spec: ANYM-913
def test_release_checks_actor_before_stop_and_reopens_after_check(host, tmp_path):
    settings, block, state = host
    stopped = tmp_path / "stopped"

    def stop():
        assert p.read(block)["release"] == SHA and block.stat().st_mode & 0o777 == 0o644
        with (tmp_path / "admission.lock").open("rb") as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        stopped.touch()
        return "ready"

    receipts = []
    state["readback"] = False
    with pytest.raises(p.Refused, match="admission_unverified"):
        p.admission.protect(settings, SHA, PROJECT, ["tg"], DOCUMENT, receipts, stop)
    assert not stopped.exists() and not block.exists()
    state["readback"] = True
    assert p.admission.protect(settings, SHA, PROJECT, ["tg"], DOCUMENT, receipts, stop) == "ready"
    assert stopped.exists() and not block.exists()
    assert receipts[-1]["project"] == "edge" and receipts[-1]["held_seconds"] >= 0


# spec: ANYM-913
def test_unsupported_bootstrap_reassessed_after_each_project(host):
    settings, block, state = host
    receipts = []
    for supported in (False, True, False):
        state["label"] = supported
        assert p.admission.protect(settings, SHA, PROJECT, ["tg"], DOCUMENT, receipts, block.exists) is supported
        assert (receipts[-1]["admission_block"] == "held") is supported


# spec: ANYM-913
def test_stalled_commit_blocks_the_stop_and_active_call_releases_during_wait(host, tmp_path, monkeypatch):
    settings, block, _ = host
    monkeypatch.setattr(p.admission, "LOCK_WAIT", 0.05)
    with (tmp_path / "admission.lock").open("rb") as lock:
        fcntl.flock(lock, fcntl.LOCK_SH)
        with pytest.raises(p.Refused, match="admission_lock_busy"):
            p.admission.protect(settings, SHA, PROJECT, ["tg"], DOCUMENT, [], lambda: pytest.fail("stop"))
    assert not block.exists()
    active = tmp_path / "active"
    active.touch()

    def wait(config, deadline):
        assert active.exists() and not block.exists()
        with (tmp_path / "admission.lock").open("rb") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        active.unlink()

    monkeypatch.setattr(p, "wait_for_calls", wait)
    monkeypatch.setattr(p, "active_calls", lambda _: ["in flight"] if active.exists() else [])
    assert p.admission.protect(settings, SHA, PROJECT, ["tg"], DOCUMENT, [], lambda: not active.exists())


# spec: ANYM-913
def test_failure_after_clean_step_does_not_strand_admission(host):
    settings, block, _ = host

    def fail():
        raise p.Refused("failed check")

    with pytest.raises(p.Refused, match="failed check"):
        p.admission.protect(settings, SHA, PROJECT, ["tg"], DOCUMENT, [], fail)
    assert not block.exists()


# spec: ANYM-913
def test_watchdog_kills_suspended_step_and_clear_needs_completed_stop(host, monkeypatch):
    settings, block, state = host
    assert p.admission.bound(PROJECT, ["tg"], DOCUMENT) > p.admission.bound(PROJECT, ["tg"], {"services": {}})
    monkeypatch.setattr(p.admission, "bound", lambda *a: 1)
    with pytest.raises(p.Refused, match="admission_block_left"):
        p.admission.protect(settings, SHA, PROJECT, ["tg"], DOCUMENT, [], lambda: os.kill(os.getpid(), signal.SIGSTOP))
    original = block.read_bytes()
    assert p.admission.status(settings)[0]["owner_pid"] == p.read(block)["owner_pid"]
    with pytest.raises(p.Refused, match="admission_block_left"):
        p.admission.ensure_open(settings)
    for state["status"], state["events"] in [("restarting", []), ("running", ["kill"]), ("running", ["stop", "die"])]:
        with pytest.raises(p.Refused, match="admission_clear_unproven.*signal-id"):
            p.admission.clear(settings)
        assert block.read_bytes() == original
    state["events"] = ["kill", "die", "start"]
    assert p.admission.clear(settings)["status"] == "cleared"
    assert not block.exists()


# spec: ANYM-913
def test_stale_release_never_overwrites_or_clears_a_live_owner(host):
    settings, block, _ = host
    block.write_text(json.dumps({"owner_pid": os.getpid(), "since": int(time.time()) - 86400, "expected_until": 1,
                                 "release": SHA, "projects": ["edge"]}))
    before = block.read_bytes()
    with pytest.raises(p.Refused, match="admission_block_left"):
        p.admission.protect(settings, SHA, PROJECT, ["tg"], DOCUMENT, [], lambda: None)
    with pytest.raises(p.Refused, match="admission_clear_unproven"):
        p.admission.clear(settings)
    assert block.read_bytes() == before


# spec: ANYM-913
def test_dead_owner_before_attempt_routes_autodeploy_to_incident_recovery(tmp_path, monkeypatch):
    from test_production import Deployer

    host = Deployer(tmp_path, monkeypatch)
    dead = tmp_path / "admission-block.json"
    dead.write_text(json.dumps({"owner_pid": 2147483647, "release": SHA, "projects": ["synthetic"],
                                "since": 1, "expected_until": 2}))
    before = dead.read_bytes()
    monkeypatch.setattr(p.admission, "_paths", lambda settings: [tmp_path])
    outcome = host.deploy(auto=True)
    assert outcome["code"] == "admission_block_left" and host.paused()
    assert not host.steps and dead.read_bytes() == before
    assert not p.unfinished(host.state)


# spec: ANYM-913
def test_supported_apply_and_rollback_hold_through_post_up(tmp_path, monkeypatch):
    from test_production import CallHost, RELEASES

    host = CallHost(tmp_path, monkeypatch)
    path = tmp_path / "voice-data"
    path.mkdir()
    (path / "admission.lock").touch()
    marker = path / "admission-block.json"
    events = []
    run = p.run

    def docker(argv, **kwargs):
        if argv[:2] == ["docker", "exec"]:
            return json.dumps({"held": True, "block": p.read(marker)})
        if argv[:2] == ["docker", "compose"] and ("stop" in argv or "up" in argv):
            events.append((p.read(marker)["projects"][0], "stop" if "stop" in argv else "up"))
        return run(argv, **kwargs)

    # Docker in this fake is an in-process dictionary. The watchdog has a separate SIGSTOP test.
    monkeypatch.setattr(p.admission, "_supervise", lambda seconds, execute: execute())
    monkeypatch.setattr(p.admission, "_stores", lambda settings: [("voice", path, True, True)])
    monkeypatch.setattr(p, "run", docker)
    for sha in RELEASES[:2]:
        host.prepared(sha)
        assert len(p.apply(host.settings, sha)["call_admission"]) == 2
    assert len(p.rollback(host.settings, RELEASES[1])["call_admission"]) == 2
    assert events == [(project, action) for project in ("synthetic", "personal-os-voice")
                      for action in ("stop", "up")] * 3
    assert not marker.exists()


# spec: ANYM-913
@pytest.mark.parametrize("refusal", ["admission_lock_busy", "admission_unverified"])
def test_rollback_never_falls_back_to_an_unlocked_stop(tmp_path, monkeypatch, refusal):
    from test_production import CallHost, RELEASES

    host = CallHost(tmp_path, monkeypatch)
    for sha in RELEASES[:2]:
        host.prepared(sha)
        p.apply(host.settings, sha)
    host.events.clear()
    lock = tmp_path / "admission.lock"
    lock.touch()
    monkeypatch.setattr(p.admission, "_stores", lambda settings: [("voice", tmp_path, True, True)])
    monkeypatch.setattr(p.admission, "LOCK_WAIT", 0.05)
    with lock.open("rb") as handle:
        if refusal == "admission_lock_busy":
            fcntl.flock(handle, fcntl.LOCK_SH)
        with pytest.raises(p.Refused, match=refusal):
            p.rollback(host.settings, RELEASES[1])
    assert not host.stops() and not (tmp_path / "admission-block.json").exists()


# spec: ANYM-913
def test_session_pass_interlocks_the_marked_collectors_holder(tmp_path, monkeypatch):
    from test_production_session import COLLECTOR, HOLDER, deferred_host, wita

    host = deferred_host(tmp_path, monkeypatch)
    host.now, host.order = wita(11, 3, 45), []
    host.settings["call_signaling"] = [COLLECTOR]
    path = tmp_path / "admission.lock"
    path.touch()
    marker = tmp_path / "admission-block.json"
    run = p.run

    def docker(argv, **kwargs):
        if argv[:2] == ["docker", "exec"]:
            return json.dumps({"held": True, "block": p.read(marker)})
        if "stop" in argv or "up" in argv:
            assert marker.exists()
        return run(argv, **kwargs)

    monkeypatch.setattr(p.admission, "_supervise", lambda seconds, execute: execute())
    monkeypatch.setattr(p.admission, "_stores", lambda settings: [("voice", tmp_path, True, True)])
    monkeypatch.setattr(p, "run", docker)
    result = p.holder_pass(host.settings, None)
    assert result["status"] == "applied" and not marker.exists()
    assert result["outcomes"]["synthetic/" + HOLDER]["call_admission"][0]["admission_block"] == "held"


# spec: ANYM-913
def test_runtime_admission_policy_does_not_invalidate_prepared_images(host):
    settings, _, _ = host
    previous = p.settings_digest(settings)
    del settings["call_signaling"]
    assert p.settings_digest(settings) == previous


# spec: ANYM-913
def test_during_deploy_a_killed_admission_owner_pages_the_recovery_path(tmp_path, monkeypatch):
    from test_production import Deployer

    host = Deployer(tmp_path, monkeypatch)

    def killed(settings, sha):
        raise p.Refused("admission_block_left: watchdog expired")

    monkeypatch.setattr(p, "apply", killed)
    outcome = host.deploy(auto=True)
    assert outcome["code"] == "admission_block_left" and host.paused()
