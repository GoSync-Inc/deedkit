"""Exercise the guide from an ordinary MCP connection, including narrower backend grants."""
import json

import pytest
from starlette.testclient import TestClient

from agent_gateway.recipes import RECIPES, recipes_for
from test_android_capability_projection import backend_catalog
from test_module_selection import call, mcp

pytest_plugins = ("test_module_selection",)


# spec: ANYM-964, ANYM-1008
@pytest.mark.parametrize("path", ["/mcp", "/mcp/modules/android", "/mcp/compact"])
def test_new_caller_can_find_the_phone_guide_and_upgrade_without_hidden_tools(tmp_path, path):
    app, calls, extra = backend_catalog(tmp_path)
    extra["bb_conversation"] = {"enabled": True, "images": True, "relay_messages": True}
    policy = tmp_path / "policy.json"
    doc = json.loads(policy.read_text())
    doc["profiles"]["reader"]["tools"] = [
        "android_task", "android_agent", "android_capabilities",
        "platform_capabilities", "platform_call_tool", "platform_search_tools",
    ]
    doc["revision"] += 1
    policy.write_text(json.dumps(doc))
    with TestClient(app) as client:
        init = mcp(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                   "clientInfo": {"name": "guide", "version": "1"}}, path=path).json()["result"]
        listed = mcp(client, "tools/list", path=path).json()["result"]
        guide = call(client, "platform_capabilities", {"module": "android", "since": 26},
                     path=path)["structuredContent"]
        assert guide["discovery"]["catalog"] == listed["_meta"]["deedkit.discovery"]["catalog"]
        assert 27 in [row["revision"] for row in guide["whats_new"]]
        assert any(row["revision"] == 28 and "platform_capabilities" in row["changed"]
                   for row in guide["whats_new"])
        assert f"changelog_revision={guide['changelog_revision']}" in init["instructions"]
        tools = {t["name"]: t for t in listed["tools"]}
        if path != "/mcp/compact":
            caps = call(client, "android_capabilities", path=path)["structuredContent"]
            assert caps["input_schemas"]["task"] == tools["android_task"]["inputSchema"]
            assert set(tools["android_agent"]["inputSchema"]["properties"]["action"]["enum"]) == {"fetch", "read_receipt"}
        text = json.dumps(guide["recipes"])
        assert not calls and "android_session" not in text
        for term in ("image_attachment_id", "image_base64", "image_id", "one hour", "receipt", "request_id", "wake_digest"):
            assert term in text
        assert all(term in init["instructions"] for term in ("module", "recipes", "since", "changelog_revision", "tools/list"))

        extra["bb_conversation"] = {"enabled": True, "images": False}
        limited = call(client, "platform_capabilities", {"module": "android"}, path=path)["structuredContent"]
        assert [row["id"] for row in limited["recipes"]] == ["delegate_phone_task"]
        assert next(m["recipe_ids"] for m in limited["modules_available"] if m["id"] == "android") == ["delegate_phone_task"]
        extra["bb_conversation"] = {"enabled": False}
        assert not call(client, "platform_capabilities", {"module": "android"}, path=path)["structuredContent"]["recipes"]


# spec: ANYM-964
def test_recipe_requires_backend_support_even_when_profile_allows_every_step(gateway):
    app, _, write, requests = gateway
    def permit(value):
        value["profiles"]["reader"]["tools"] += ["messages_get_messages", "messages_send"]
        value["principals"][0]["grants"]["messaging"] = ["read", "send"]
    write(permit)
    with TestClient(app) as client:
        args = {"module": "messaging"}
        data = call(client, "platform_capabilities", args)["structuredContent"]
        assert "messages_send" not in data["tools"]
        assert "read_a_chat" in {r["id"] for r in data["recipes"]}
        assert "messages_send" not in json.dumps(data["recipes"])
        assert "send_safely" not in next(m for m in data["modules_available"] if m["id"] == "messaging")["recipe_ids"]
        write.down.add("messaging")
        assert call(client, "platform_capabilities", args)["structuredContent"]["recipes"] == []
    assert all(path == "/v1/capabilities" for _, path in requests)


# spec: ANYM-964
def test_guides_cover_each_module_and_do_not_require_unrelated_tools():
    from agent_gateway.dispatch import MODULE_PURPOSES

    assert set(RECIPES) == set(MODULE_PURPOSES)
    phone = json.dumps(recipes_for("android", {"android_task"}))
    assert "image_id" in phone and "android_agent" not in phone and "android_session" not in phone
    subscription = json.dumps(recipes_for("messaging", {"messages_create_subscription", "messages_get_subscription_events"}))
    assert "text_predicate" in subscription and "file.transcript.ready" in subscription
