"""From a real prepared child receipt through a simulated Docker replacement. No provider."""
import json
from pathlib import Path

import pytest

from scripts import production as p
from test_production_session import FirstCutoverHost, HOLDER, SHAS, no_host_state, released, wita  # noqa: F401
from test_production_telegram_holder import telegram_pair


OWNER = "telegram-holder"


def transition(tmp_path, monkeypatch):
    class Host(FirstCutoverHost):
        def build(self, source, sha, target, **kwargs):
            image = super().build(source, sha, "whatsapp-holder" if target == OWNER else target, **kwargs)
            self.images[image]["Config"]["Labels"].update({
                "io.deedkit.telegram.telethon": "1.45.0", "io.deedkit.telegram.layer": "229"})
            return image

    host = Host(tmp_path, monkeypatch)
    holder = host.units.pop(HOLDER)
    del host.project["sessions"], host.project["services"][HOLDER]
    host.sockets[OWNER] = host.sockets.pop(HOLDER)
    host.containers["whatsapp1"].pop("Mounts")
    source, owner, reader, command = telegram_pair(tmp_path)
    for mounts in [source, owner, reader]:
        for key, value in mounts.items():
            if key == p.SESSION_LOCKS:
                mounts[key] = str(tmp_path / "private" / "session-locks")
            elif key == p.HOLDER_SOCKETS:
                mounts[key] = str(host.sockets[OWNER])
            elif not value.startswith("/"):
                mounts[key] = str(tmp_path / value)
                (tmp_path / value).write_text("fixture")
    owner["/run/secrets/holder_dsn"] = str(tmp_path / "dsn")
    (tmp_path / "dsn").write_text("fixture")

    def volumes(entries):
        return [{"type": "bind", "source": value, "target": key, "read_only": key.startswith("/run/secrets/")}
                for key, value in entries.items()]

    dockerfile = "services/messaging/Dockerfile"
    host.files[dockerfile] = ("100644", host.files[dockerfile][1] +
                              "FROM python-dependencies AS telegram-holder\nCOPY services/telegram_holder ./owner\n")
    host.files["services/telegram_holder/owner.py"] = ("100644", "OWNER = 1\n")
    child = host.units["telegram"]
    child.update(stop_grace_period="25s", volumes=volumes(source))
    host.write_compose()
    released(host, SHAS[0], wita(10, 12))
    host.project["sessions"] = {OWNER: {"collector": "telegram"}}
    host.project["services"][OWNER] = OWNER
    host.settings["call_signaling"] = ["telegram", OWNER]
    host.units[OWNER] = {**holder, "volumes": volumes(owner), "command": command}
    child["volumes"] = volumes(reader)
    host.write_compose()
    host.main, host.order = SHAS[1], []
    p.create_holder(host.settings, OWNER, host.main)
    p.prepare(host.settings, host.main)
    return host


def install_calls(tmp_path, monkeypatch, host):
    lock = tmp_path / "admission.lock"
    lock.touch()
    block = tmp_path / "admission-block.json"
    run = p.run

    def docker(argv, **kwargs):
        if argv[:2] == ["docker", "exec"]:
            return json.dumps({"held": True, "block": p.read(block)})
        if argv[:2] == ["docker", "compose"] and ("stop" in argv or "up" in argv):
            if "telegram" in argv or OWNER in argv:
                assert block.exists()
        return run(argv, **kwargs)

    monkeypatch.setattr(p, "run", docker)
    monkeypatch.setattr(p.admission, "_supervise", lambda seconds, execute: execute())
    monkeypatch.setattr(p.admission, "_stores", lambda settings: [("voice", tmp_path, True, True)])
    monkeypatch.setattr(p, "HOLDER_ATTACH_S", 0)
    return block


# spec: ANYM-940, ANYM-913
def test_telegram_transition_cannot_use_the_legacy_call_wait(tmp_path, monkeypatch):
    host = transition(tmp_path, monkeypatch)
    with pytest.raises(p.Refused, match="admission_unverified"):
        p.apply(host.settings, host.main)
    assert not host.order


# spec: ANYM-940, ANYM-913
def test_telegram_transition_restores_only_the_previous_child_on_failed_attach(tmp_path, monkeypatch):
    host = transition(tmp_path, monkeypatch)
    block = install_calls(tmp_path, monkeypatch, host)
    prior = host.containers["telegram"]["Image"]
    host.silent.add(OWNER)
    with pytest.raises(p.Refused, match="rollback --sha"):
        p.apply(host.settings, host.main)
    assert not block.exists() and not host.containers[OWNER]["State"]["Running"]
    assert host.order[-3:] == [("stop", "telegram"), ("stop", OWNER), ("up", "telegram")]
    assert host.containers["telegram"]["Image"] == prior
    host.order.clear()
    p.rollback(host.settings, host.main)
    assert not any(name in {OWNER, "telegram"} for action, name in host.order)


# spec: ANYM-940, ANYM-913
def test_update_after_telegram_transition_replaces_reader_only(tmp_path, monkeypatch):
    host = transition(tmp_path, monkeypatch)
    block = install_calls(tmp_path, monkeypatch, host)
    first = p.apply(host.settings, host.main)
    assert first["call_admission"][0]["admission_block"] == "held"
    assert not block.exists()
    assert host.order.index(("stop", "telegram")) < host.order.index(("up", OWNER)) < host.order.index(("up", "telegram"))
    identity = host.containers[OWNER]["Id"]
    host.files["services/messaging/messaging_service/app.py"] = ("100644", "READER = 2\n")
    result = released(host, SHAS[2], wita(10, 13))
    assert host.containers[OWNER]["Id"] == identity
    assert ("up", "telegram") in host.order and not any(name == OWNER for _, name in host.order)
    assert result["call_admission"][0]["admission_block"] == "held" and not block.exists()


# spec: ANYM-940, ANYM-913
def test_telegram_cutover_requires_both_signaling_services_before_attempt(tmp_path, monkeypatch):
    host = transition(tmp_path, monkeypatch)
    block = install_calls(tmp_path, monkeypatch, host)
    for names in (["telegram"], [OWNER], []):
        host.settings["call_signaling"] = names
        with pytest.raises(p.Refused, match="call_signaling"):
            p.apply(host.settings, host.main)
        assert not host.order and not block.exists()
        assert not (Path(host.settings["state_directory"]) / host.main / "attempted.json").exists()


# spec: ANYM-940, ANYM-913
def test_telegram_cutover_refuses_a_legacy_voice_container(tmp_path, monkeypatch):
    host = transition(tmp_path, monkeypatch)
    block = install_calls(tmp_path, monkeypatch, host)
    monkeypatch.setattr(p.admission, "_stores", lambda settings: [("voice", tmp_path, True, False)])
    with pytest.raises(p.Refused, match="admission_unverified.*old image"):
        p.apply(host.settings, host.main)
    assert not host.order and not block.exists()
    assert not (Path(host.settings["state_directory"]) / host.main / "attempted.json").exists()
