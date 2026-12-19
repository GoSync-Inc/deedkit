"""Check the output of the offline personal installation helper with the actual gateway."""
import json
from pathlib import Path
import subprocess
import sys

from agent_gateway.catalog import ACTIONS, CATALOG
from agent_gateway.policy import Policy
from test_policy import config


def personal(tmp_path, *options):
    script = Path(__file__).resolve().parents[3] / "scripts/personal_access.py"
    result = json.loads(subprocess.check_output([sys.executable, str(script), *options]))
    doc = config()
    doc["profiles"]["reader"] = result["profile"]
    agent = doc["principals"][0]
    agent["actions"] = result["profile"]["actions"]
    agent["grants"] = result["grants"]
    modules = list(agent["grants"])
    doc["deployment"] = {"modules": modules, "backends": {m: {"url": f"http://{m}"} for m in modules}}
    agent["credentials"] = {m: {"key_file": f"/private/{m}.key", "key_sha256": "a" * 64} for m in modules}
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(doc))
    path.chmod(0o600)
    return Policy(path).authenticate("gateway-a")


# spec: ANYM-1015
def test_personal_owner_matches_connected_tools_and_nested_actions(tmp_path):
    doc, agent = personal(tmp_path, "--calendar", "--calls")
    visible = set(Policy.visible(doc, agent))
    expected = {name for name, tool in CATALOG.items()
                if tool["module"] in {"gateway", "messaging", "calendar", "calls"}}
    assert visible == expected - {"messages_export_feedback_metadata", "messages_set_feedback_triage"}
    assert set(Policy.actions(doc, agent)) == set(ACTIONS)
    assert "create_group" not in Policy.actions(doc, agent, ["read", "download"])
    doc, agent = personal(tmp_path)
    assert {CATALOG[t]["module"] for t in Policy.visible(doc, agent)} == {"gateway", "messaging"}


# spec: ANYM-1015
def test_personal_reader_keeps_writes_and_calls_out(tmp_path):
    doc, agent = personal(tmp_path, "--mode", "reader", "--calendar")
    visible = set(Policy.visible(doc, agent))
    assert {"messages_search", "messages_get_attachment", "calendar_find_time"} <= visible
    assert not visible.intersection({"messages_register_delivery_endpoint", "messages_send", "messages_manage_chat",
                                     "calendar_schedule", "calendar_apply"})
    assert all(CATALOG[t]["annotations"]["readOnlyHint"] for t in visible)
    assert not Policy.actions(doc, agent)
