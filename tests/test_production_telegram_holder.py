"""Only a wire-compatible Telethon reader can replace the collector beside a running holder."""
import json
from pathlib import Path

from telethon import __version__
from telethon.tl.alltlobjects import LAYER

from scripts import production as p

ROOT = Path(__file__).resolve().parents[1]


# reads: services/messaging/Dockerfile
# spec: ANYM-938
def test_telegram_holder_is_independent_of_collector_and_archive_changes():
    entries = p.tree_entries(ROOT)
    target = "telegram-holder"
    assert p.BUILDS[target][2] == target
    assert target not in p.PUBLISHED and target not in p.MESSAGING_TARGETS
    original = p.build_inputs(ROOT, target, entries)
    for path in ("telegram_collector.py", "archive.py"):
        entries[p.MESSAGING_PACKAGE + "/" + path] = "new collector"
    previous_reader = p.build_inputs(ROOT, "runtime", entries)
    for path in ("remote.py", "attachment.py"):
        entries["services/telegram_holder/" + path] = "new reader"
    assert p.build_inputs(ROOT, target, entries) == original
    assert p.build_inputs(ROOT, "runtime", entries)["code"] != previous_reader["code"]
    for path in ("services/telegram_holder/lifecycle.py", "services/messaging/requirements.lock",
                 p.MESSAGING_PACKAGE + "/session_claim.py"):
        assert p.build_inputs(ROOT, target, {**entries, path: "changed"})["code"] != original["code"]


# reads: services/messaging/Dockerfile
# spec: ANYM-938
def test_both_telegram_stages_label_the_pinned_telethon_and_layer():
    recipe = (ROOT / "services/messaging/Dockerfile").read_text()
    for role, stage in (("collector", "runtime"), ("holder", "telegram-holder")):
        lines = recipe.split(" AS " + stage + "\n", 1)[1].split("\nFROM ", 1)[0].splitlines()
        labels = " ".join(line for line in lines if line.startswith("LABEL "))
        assert f'io.deedkit.telegram.telethon="{__version__}"' in labels
        assert f'io.deedkit.telegram.layer="{LAYER}"' in labels
        for end in ("min", "max"):
            assert f'io.deedkit.{role}.protocol.{end}="1"' in labels


# spec: ANYM-938
def test_telegram_pair_requires_layer_and_telethon_even_on_protocol_one(monkeypatch):
    project = {"services": {"client": "telegram-holder", "reader": "runtime"}}
    running = {"client": {"image": "old-h"}, "reader": {"image": "old-c"}}
    images = {"telegram-holder": "new-h", "runtime": "new-c"}
    changed = {}
    def inspect(command):
        image = command[-1]
        role = "holder" if image.endswith("-h") else "collector"
        labels = {f"io.deedkit.{role}.protocol.min": "1", f"io.deedkit.{role}.protocol.max": "1",
                  "io.deedkit.telegram.telethon": "1.45.0", "io.deedkit.telegram.layer": "229"}
        return json.dumps([{"Config": {"Labels": {**labels, **changed.get(image, {})}}}])
    monkeypatch.setattr(p, "run", inspect)
    def speaks(*members):
        return p.holder_speaks(project, running, images, "client", "reader", list(members))
    assert speaks("reader") and speaks("client")
    for change in ({"io.deedkit.telegram.telethon": "1.46.0"}, {"io.deedkit.telegram.layer": "230"}):
        changed.update({"new-c": change, "new-h": change})
        assert not speaks("reader") and not speaks("client")
        assert speaks("client", "reader")
        changed.pop("new-h")
        assert not speaks("client", "reader")
    for value in ("", None, "unknown"):
        changed.update({"new-c": {"io.deedkit.telegram.layer": value}, "new-h": {"io.deedkit.telegram.layer": value}})
        assert not speaks("client", "reader")


def telegram_pair(tmp_path):
    session = tmp_path / "telegram-session"
    session.mkdir()
    (session / "one.session").touch()
    old = {"account": "one", "session_file": "/sessions/one.session",
           "credentials_file": "/run/secrets/telegram_credentials", "permit_file": "/run/secrets/telegram_permit"}
    new = {"account": "one", "session_holder": True, "permit_file": old["permit_file"],
           "holder_socket_directory": p.HOLDER_SOCKETS}
    config = "/run/secrets/telegram_config"
    (tmp_path / "old").write_text(json.dumps(old))
    (tmp_path / "new").write_text(json.dumps(new))
    source = {config: str(tmp_path / "old"), old["credentials_file"]: "original", old["permit_file"]: "permit",
              "/sessions": str(session), p.SESSION_LOCKS: "locks"}
    owner = {k: v for k, v in source.items() if k != config}
    owner[p.HOLDER_SOCKETS] = "socket"
    reader = {config: str(tmp_path / "new"), p.HOLDER_SOCKETS: "socket", old["permit_file"]: "permit"}
    command = ["python", "-m", "telegram_session_holder", "--session", old["session_file"], "--account", "one",
               "--credentials-file", old["credentials_file"], "--permit-file", old["permit_file"],
               "--socket-directory", p.HOLDER_SOCKETS, "--lock-directory", p.SESSION_LOCKS,
               "--database-url-file", "/run/secrets/holder_dsn", "--mutations", "--capture-updates"]
    return source, owner, reader, command


# spec: ANYM-940
def test_telegram_undo_binds_session_identity_and_exclusive_opener(tmp_path):
    import pytest
    source, owner, reader, command = telegram_pair(tmp_path)
    p.check_telegram_child(source, owner, reader, command)
    for mount in ("/sessions", p.SESSION_LOCKS, "/run/secrets/telegram_credentials", "/run/secrets/telegram_permit"):
        with pytest.raises(p.Refused):
            p.check_telegram_child(source, {**owner, mount: "other"}, reader, command)
    for mount in ("/sessions", p.SESSION_LOCKS, "/run/secrets/telegram_credentials", "/run/secrets/holder_dsn"):
        with pytest.raises(p.Refused):
            p.check_telegram_child(source, owner, {**reader, mount: "original"}, command)
    for value in ("--session", "--account", "--socket-directory", "--lock-directory"):
        altered = command.copy()
        altered[altered.index(value) + 1] = "other"
        with pytest.raises(p.Refused):
            p.check_telegram_child(source, owner, reader, altered)
    with pytest.raises(p.Refused):
        p.check_telegram_child(source, owner, reader, [*command, "--session", "/sessions/other.session"])
    (tmp_path / "telegram-session" / ".holder-terminal").touch()
    with pytest.raises(p.Refused, match="terminal"):
        p.check_telegram_child(source, owner, reader, command)


# spec: ANYM-940
def test_fresh_telegram_requires_connection_and_registration_after_the_last_detach(monkeypatch):
    monkeypatch.setattr(p, "run", lambda *a: "container")
    monkeypatch.setattr(p, "HOLDER_ATTACH_S", 0)
    project = {"name": "test", "services": {"holder": "telegram-holder"}}
    events = []
    monkeypatch.setattr(p, "holder_log", lambda *_: [json.dumps({"event": "holder."+e, "generation": 1}) for e in events])
    def check():
        return p.holder_attached([], project, ["holder"], "now", fresh=["holder"])
    events.extend(["provider_connected", "attached", "detached"])
    assert check()
    events.append("attached")
    assert check() is None
    events.append("provider_disconnected")
    assert check()


# spec: ANYM-940
def test_telegram_pair_retains_the_broker_and_other_collector_binds(tmp_path):
    import pytest
    source, owner, reader, command = telegram_pair(tmp_path)
    source["/run/telegram-broker"] = "broker"
    with pytest.raises(p.Refused, match="previous Telegram session"):
        p.check_telegram_child(source, owner, reader, command)
    reader["/run/telegram-broker"] = "broker"
    p.check_telegram_child(source, owner, reader, command)
    owner["/run/secrets/holder_dsn"] = "holder-login"
    reader["/run/secrets/database_url"] = "holder-login"
    with pytest.raises(p.Refused, match="previous Telegram session"):
        p.check_telegram_child(source, owner, reader, command)


# reads: deploy/compose.collectors.yaml
# reads: deploy/compose.telegram-holder.yaml
# reads: deploy/telegram.example.json
# reads: deploy/telegram-reader.example.json
# spec: ANYM-938, ANYM-940
def test_telegram_compose_cutover_and_removal_do_not_move_the_identity(tmp_path):
    import os
    import shutil
    import pytest
    from messaging_service import telegram_collector
    from test_compose_runtime import Stack

    if not shutil.which("docker") and not os.environ.get("DEEDKIT_TEST_PYTHON_IMAGE"):
        pytest.skip("Compose is required to render the holder pair")
    stack = Stack(tmp_path, "")
    stack.new_project()
    files = ["compose.yaml", "compose.collectors.yaml"]
    private = stack.deploy / "private"
    for name, example in (("telegram", "telegram"), ("telegram-reader", "telegram-reader")):
        config = json.loads((stack.deploy / (example + ".example.json")).read_text())
        assert not config["enabled"]
        (private / (name + ".json")).write_text(json.dumps({**config, "enabled": True}))
    (private / "telegram-session" / "telegram.session").touch()
    original = stack.render(files)
    switched = stack.render([*files, "compose.telegram-holder.yaml"])
    assert stack.render(files) == original
    assert switched["services"].keys() - original["services"].keys() == {"telegram-holder"}
    for name in original["services"].keys() - {"telegram"}:
        assert original["services"][name] == switched["services"][name]
    reader, holder = (switched["services"][name] for name in ("telegram", "telegram-holder"))
    p.validate_runtime(holder)
    p.validate_runtime(reader)

    def binds(unit):
        return {target: source for source, target in p.binds(unit)}

    source = original["services"]["telegram"]
    p.check_telegram_child(binds(source), binds(holder), binds(reader), holder["command"])
    assert holder["user"] == reader["user"] == "10001:10001"
    assert holder["read_only"] and reader["read_only"]
    assert "/run/secrets/holder_dsn" in binds(holder)
    assert "/run/secrets/database_url" not in binds(holder)
    assert "/run/secrets/telegram_credentials" not in binds(reader)
    for unit in (holder, reader):
        for mount in unit["volumes"]:
            if mount["target"].startswith("/run/secrets/"):
                assert mount["read_only"]
    assert [v for v in reader["volumes"] if v["type"] == "volume"] == [
        v for v in source["volumes"] if v["type"] == "volume"]
    synthetic = json.loads((private / "telegram-reader.json").read_text())
    synthetic["permit_file"] = str(private / "telegram.permit.json")
    Path(synthetic["permit_file"]).write_text(json.dumps(
        {"prior_clients_stopped": True, "expected_user_id": 123, "account": synthetic["account"]}))
    path = private / "telegram-reader.json"
    path.write_text(json.dumps(synthetic))
    path.chmod(0o600)
    Path(synthetic["permit_file"]).chmod(0o600)
    cfg, auth = telegram_collector.configuration(path)
    assert cfg["session_holder"] is True and auth == {"expected_user_id": 123}


# spec: ANYM-938
def test_only_the_telegram_holder_entry_point_can_name_its_data_flags():
    import pytest
    prefix = ["python", "-m", "telegram_session_holder"]
    p.validate_argv([*prefix, "--session", "/sessions/one.session"])
    for command in (["python", "-m", "other", "--session", "/sessions/one.session"],
                    [*prefix, "--credentials-file", "/run/secrets/wrong"],
                    [*prefix, "--session", "/sessions/../data/one.session"],
                    [*prefix, "--session", "/sessions/injection.py"]):
        with pytest.raises(p.Refused):
            p.validate_argv(command)
