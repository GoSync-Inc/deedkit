"""Module choice must not advertise operations missing from this key's live catalog."""
import json

import pytest
from starlette.testclient import TestClient

from test_android_capability_projection import backend_catalog
from test_module_selection import call, listed

pytest_plugins = ("test_module_selection",)


# spec: ANYM-271, ANYM-964, ANYM-1008
@pytest.mark.parametrize("path", ["/mcp", "/mcp/modules/android", "/mcp/compact"])
def test_phone_summary_follows_the_manifest_even_with_a_broad_policy(tmp_path, path):
    app, calls, extra = backend_catalog(tmp_path, native=False)
    policy = tmp_path / "policy.json"
    doc = json.loads(policy.read_text())
    doc["profiles"]["reader"]["tools"].extend(["platform_search_tools", "platform_call_tool"])
    doc["revision"] += 1
    policy.write_text(json.dumps(doc))
    extra["bb_conversation"] = {"enabled": True, "images": True}
    with TestClient(app) as client:
        def summary():
            data = call(client, "platform_capabilities", {"module": "android"}, path=path)["structuredContent"]
            return next(row["purpose"] for row in data["modules_available"] if row["id"] == "android")

        assert "ADB" in summary()
        extra["tool_manifest"] = {"version": 1, "names": ["task", "agent", "capabilities"]}
        names, _ = listed(client, path)
        assert "android_session" not in names and "android_execute" not in names
        text = summary()
        assert "android_task" in text and "images" in text
        assert not any(word in text for word in ("ADB", "screen observation", "file transfer"))
        extra["bb_conversation"]["images"] = False
        assert "images" not in summary() and "android_task" in summary()
        extra["tool_manifest"]["names"] = ["capabilities"]
        assert "android_task" not in summary() and "ADB" not in summary()
        assert not calls


# spec: ANYM-271, ANYM-964
def test_summary_respects_read_only_messaging_and_narrowed_calendar(gateway):
    app, _, write, requests = gateway
    write(lambda doc: doc["principals"][0]["grants"].update(calendar=["agenda:read"]))
    with TestClient(app) as client:
        data = call(client, "platform_capabilities", path="/mcp/modules/calendar")["structuredContent"]
    rows = {row["id"]: row for row in data["modules_available"]}
    assert not rows["messaging"]["selected"]
    messaging = rows["messaging"]["purpose"]
    assert "search" in messaging and "send" not in messaging and "files" not in messaging
    assert "free" not in rows["calendar"]["purpose"] and "changes" not in rows["calendar"]["purpose"]
    assert "briefs" not in rows["calls"]["purpose"]
    assert all(path == "/v1/capabilities" for _, path in requests)


# spec: ANYM-271, ANYM-964
def test_purpose_examples_belong_to_their_module_and_fit_one_line():
    from agent_gateway.catalog import CATALOG
    from agent_gateway.dispatch import MODULE_PURPOSES
    from agent_gateway.recipes import MODULE_EXAMPLES, module_purpose

    assert MODULE_EXAMPLES.keys() == MODULE_PURPOSES.keys()
    for module, label in MODULE_PURPOSES.items():
        assert module_purpose(module, label, set(), {"enabled", "images"}) == label
        assert all(CATALOG[name]["module"] == module for name in MODULE_EXAMPLES[module])
        line = module_purpose(module, label, set(CATALOG), {"enabled", "images"})
        assert len(line) <= 120 and not any(s in line for s in ("\n", ", ", ": "))
