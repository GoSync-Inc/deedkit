"""Check the handoff while the provider container stays up. Synthetic Docker only."""
import json

import pytest

from scripts import production as p
from test_production_session import COLLECTOR, HOLDER, SHAS, first, no_host_state, released, wita  # noqa: F401
from test_telegram_release_interlock import OWNER, install_calls, transition


def events(*names, generation=4):
    return [json.dumps({"event": "holder." + name, "generation": generation}) for name in names]


# spec: ANYM-896, ANYM-937
@pytest.mark.parametrize("log", [[], ["attached", "detached"], ["attached", "provider_disconnected"]])
def test_reader_only_release_refuses_an_unattached_whatsapp_and_undo_keeps_the_owner(tmp_path, monkeypatch, log):
    host = first(tmp_path, monkeypatch)
    identity = host.ids()[HOLDER]
    host.change_collector("2")
    monkeypatch.setattr(p, "HOLDER_ATTACH_S", 0)
    monkeypatch.setattr(p, "holder_log", lambda *args: events(*log))
    with pytest.raises(p.Refused, match="rollback --sha"):
        released(host, SHAS[1], wita(11, 4))
    assert HOLDER not in host.stopped() and host.ids()[HOLDER] == identity
    assert p.read(host.state / SHAS[1] / "result.json")["status"] == "unhealthy"
    host.order.clear()
    seen = []

    def attached(container, since):
        seen.append(container)
        return events("attached")

    monkeypatch.setattr(p, "holder_log", attached)
    p.rollback(host.settings, SHAS[1])
    assert seen == [identity]
    assert host.ids()[HOLDER] == identity and HOLDER not in host.stopped()
    assert COLLECTOR in host.stopped()


# spec: ANYM-896, ANYM-937
def test_each_retained_whatsapp_reports_its_own_generation_after_reader_change(tmp_path, monkeypatch):
    host = first(tmp_path, monkeypatch, holders=("1", "2"))
    owners = {name: host.ids()[name] for name in (HOLDER, "whatsapp2-holder")}
    host.change_collector("2")
    start = wita(11, 4)

    def attached(container, since):
        assert since == start.isoformat(timespec="microseconds")
        if container == owners[HOLDER]:
            return events("attached", generation=5)
        assert container == owners["whatsapp2-holder"]
        return events("provider_connected", "attached", generation=6)

    monkeypatch.setattr(p, "holder_log", attached)
    result = released(host, SHAS[1], start)
    assert result["reader_attachments"][host.project["name"]] == {
        HOLDER: {"generation": 5, "provider_connected_seen": False},
        "whatsapp2-holder": {"generation": 6, "provider_connected_seen": True},
    }
    assert all(host.ids()[name] == cid and name not in host.stopped() for name, cid in owners.items())


# spec: ANYM-896, ANYM-940, ANYM-913
def test_telegram_reader_rollback_also_requires_a_fresh_attachment(tmp_path, monkeypatch):
    host = transition(tmp_path, monkeypatch)
    block = install_calls(tmp_path, monkeypatch, host)
    p.apply(host.settings, host.main)
    owner = host.containers[OWNER]["Id"]
    host.files["services/messaging/messaging_service/app.py"] = ("100644", "READER = 2\n")

    def attached(container, since):
        assert block.exists() and container == owner
        return events("attached", generation=7)

    monkeypatch.setattr(p, "holder_log", attached)
    released(host, SHAS[2], wita(10, 13))
    monkeypatch.setattr(p, "holder_log", lambda *args: [])
    with pytest.raises(p.Refused, match="no collector attached"):
        p.rollback(host.settings, SHAS[2])
    assert not block.exists()
    assert host.containers[OWNER]["Id"] == owner and OWNER not in host.stopped()
    assert not (host.state / SHAS[2] / "rollback.json").exists()


# spec: ANYM-896, ANYM-937
def test_a_first_reader_lost_while_waiting_for_the_other_does_not_pass(tmp_path, monkeypatch):
    host = first(tmp_path, monkeypatch, holders=("1", "2"))
    ids = host.ids()
    host.change_collector("2")
    round_one = True

    def attached(container, since):
        nonlocal round_one
        if container == ids[HOLDER]:
            return events("attached") if round_one else events("attached", "detached")
        assert container == ids["whatsapp2-holder"]
        if round_one:
            round_one = False
            return []
        return events("attached")

    monkeypatch.setattr(p, "holder_log", attached)
    monkeypatch.setattr(p, "HOLDER_ATTACH_S", p.HOLDER_ATTACH_POLL)
    with pytest.raises(p.Refused, match="rollback --sha"):
        released(host, SHAS[1], wita(11, 4))
    assert HOLDER not in host.stopped() and "whatsapp2-holder" not in host.stopped()


# spec: ANYM-896, ANYM-937
def test_whatsapp_attach_before_provider_start_needs_the_provider_event(tmp_path, monkeypatch):
    host = first(tmp_path, monkeypatch)
    host.change_collector("2")
    monkeypatch.setattr(p, "HOLDER_ATTACH_S", 0)
    monkeypatch.setattr(p, "holder_log", lambda *args: events("attached", generation=0))
    with pytest.raises(p.Refused, match="rollback --sha"):
        released(host, SHAS[1], wita(11, 4))
    assert HOLDER not in host.stopped()
    monkeypatch.setattr(p, "holder_log", lambda *args: events("attached", generation=0) + events("provider_connected"))
    p.rollback(host.settings, SHAS[1])
    assert HOLDER not in host.stopped()


def unfinished_rollback(tmp_path, monkeypatch):
    """A Telegram reader release that failed its attach wait, and its rollback that ran out of the same wait."""
    host = transition(tmp_path, monkeypatch)
    install_calls(tmp_path, monkeypatch, host)
    p.apply(host.settings, host.main)
    host.files["services/messaging/messaging_service/app.py"] = ("100644", "READER = 2\n")
    monkeypatch.setattr(p, "holder_log", lambda *args: [])
    with pytest.raises(p.Refused, match="rollback --sha"):
        released(host, SHAS[2], wita(10, 13))
    with pytest.raises(p.Refused, match="no collector attached"):
        p.rollback(host.settings, SHAS[2])
    release = host.state / SHAS[2]
    for item in p.read(release / "result.json")["rollback"]["projects"]:  # as on a real host: receipts hold short IDs, inspect full ones
        for service, identity in item["running"].items():
            if service in (item.get("kept") or {}):
                assert identity["container"] == host.containers[service]["Id"]
                host.containers[service]["Id"] += "f" * 52
    return host, release


# spec: ANYM-896, ANYM-940
def test_a_late_attach_settles_the_rollback_without_touching_a_container_or_an_earlier_receipt(tmp_path, monkeypatch):
    host, release = unfinished_rollback(tmp_path, monkeypatch)
    assert p.unfinished(host.state) == [SHAS[2]]
    receipts = {path: path.read_bytes() for path in host.state.rglob("*.json")}
    ids, host.order = host.ids(), []
    since = p.read(release / "rollback-attempted.json")["started_at"]
    monkeypatch.setattr(p, "holder_log", lambda container, start: events("detached", "attached") if start == since else [])
    outcome = p.rollback_settle(host.settings, SHAS[2])
    assert outcome["status"] == "rolled-back" and outcome["previous_images"] and outcome["settled"]
    assert p.read(release / "rollback.json") == outcome and p.unfinished(host.state) == []
    assert host.ids() == ids and host.stopped() == []
    assert {path: path.read_bytes() for path in receipts} == receipts
    with pytest.raises(p.Refused, match="no unfinished rollback"):
        p.rollback_settle(host.settings, SHAS[2])


# spec: ANYM-896, ANYM-940
@pytest.mark.parametrize("case,reason", [
    ("detached", "no collector attached"), ("stopped", "telegram does not run steadily"),
    ("other_image", "telegram does not run steadily"), ("not_replaced", "telegram does not run steadily"),
    ("configuration", "configuration or the current release changed"), ("another", "another apply or rollback")])
def test_an_unproven_rollback_stays_unfinished(tmp_path, monkeypatch, case, reason):
    host, release = unfinished_rollback(tmp_path, monkeypatch)
    monkeypatch.setattr(p, "holder_log", lambda *args: events("attached", *(["detached"] if case == "detached" else [])))
    reader = host.containers["telegram"]
    if case == "stopped":
        reader["State"]["Running"] = False
    elif case == "other_image":
        reader["Image"] = p.read(release / "result.json")["images"]["runtime"]
    elif case == "not_replaced":
        item, = p.read(release / "result.json")["rollback"]["projects"]
        reader["Id"] = item["running"]["telegram"]["container"]
    elif case == "configuration":
        monkeypatch.setattr(p, "settings_digest", lambda settings: "changed")
    elif case == "another":
        p.write(host.state / SHAS[1] / "rollback-attempted.json", {"sha": SHAS[1]})
    with pytest.raises(p.Refused, match=reason):
        p.rollback_settle(host.settings, SHAS[2])
    assert not (release / "rollback.json").exists()
