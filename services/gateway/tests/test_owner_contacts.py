"""One discovery call for the owner's own contact details, using synthetic accounts only."""
import json

import httpx
import pytest
from starlette.testclient import TestClient
from test_module_selection import call, mcp

from agent_gateway.app import create_app

pytest_plugins = ("test_module_selection",)


@pytest.fixture
def contacts(gateway):
    app, _, write, _ = gateway
    write(lambda doc: doc["profiles"]["reader"]["tools"].extend(["platform_search_tools", "platform_call_tool"]))
    accounts = {
        "a": [{"id": "tg", "label": "Desk", "platform": "telegram", "self_provider_id": "12345678"},
              {"id": "wa", "label": "Personal", "platform": "whatsapp", "self_provider_id": "12025550134@c.us"},
              {"id": "wa2", "label": "Travel", "platform": "whatsapp", "self_provider_id": "12025550135@c.us"}],
        "b": [],
    }
    seen = []

    def backend(request):
        seen.append((request.url.host, request.url.path))
        if request.url.host != "messaging.test":
            return httpx.Response(200, json={"permissions": []})
        key = request.headers["Authorization"].rsplit("-", 1)[1]
        if key not in accounts:
            return httpx.Response(503, json={"error": "service_unavailable"})
        return httpx.Response(200, json={"permissions": ["read"], "accounts": accounts[key]})

    transports = {name: httpx.MockTransport(backend) for name in ("messaging", "calendar", "calls")}
    with TestClient(create_app(app.state.policy.path, "http://testserver", transports=transports)) as client:
        yield client, accounts, seen, write


# spec: ANYM-1013
def test_owner_contacts_on_the_first_call_and_scoped_messaging_reads(contacts, caplog):
    client, accounts, seen, _ = contacts
    for path in ("/mcp", "/mcp/compact", "/mcp/modules/messaging"):
        tools = mcp(client, "tools/list", path=path).json()["result"]["tools"]
        assert "12025550134" not in json.dumps(tools)
        assert "owner_contacts" in next(t for t in tools if t["name"] == "platform_capabilities")["description"]
        for args in ({}, {"module": "messaging"}):
            seen.clear()
            rows = call(client, "platform_capabilities", args, path=path)["structuredContent"]["owner_contacts"]
            assert seen.count(("messaging.test", "/v1/capabilities")) == 1
            assert all(url == "/v1/capabilities" for _, url in seen)
            assert rows == [
                {"account": "tg", "platform": "telegram", "label": "Desk", "self_provider_id": "12345678"},
                {"account": "wa", "platform": "whatsapp", "label": "Personal",
                 "self_provider_id": "12025550134@c.us", "phone": "+12025550134"},
                {"account": "wa2", "platform": "whatsapp", "label": "Travel",
                 "self_provider_id": "12025550135@c.us", "phone": "+12025550135"}]
    headers = {"Authorization": "Bearer gateway-a"}
    assert client.post("/v1/platform_capabilities", json={}, headers=headers).json()["owner_contacts"] == rows
    for args in ({}, {"sections": ["accounts"]}, {"detail": "full"}):
        result = client.post("/v1/messages_capabilities", json=args, headers=headers).json()
        assert result["accounts"] == [accounts["a"][0], dict(accounts["a"][1], phone="+12025550134"),
                                      dict(accounts["a"][2], phone="+12025550135")]
    assert "12025550134" not in caplog.text


# spec: ANYM-1013
def test_no_contact_leaks_between_keys_routes_or_after_scope_changes(contacts):
    client, accounts, _, write = contacts

    def overview(key="a", path="/mcp", **args):
        return call(client, "platform_capabilities", args, path=path, key=key)["structuredContent"]

    assert len(overview()["owner_contacts"]) == 3
    assert not overview("b").get("owner_contacts")
    accounts["a"].pop()
    assert "12025550135" not in json.dumps(overview())
    assert "owner_contacts" not in overview(path="/mcp/modules/calendar")
    assert "owner_contacts" not in overview(path="/mcp/compact", module="calendar")
    assert "owner_contacts" not in overview(module="calls")
    call(client, "platform_select_modules", {"modules": ["calendar"]})
    assert "owner_contacts" not in overview()
    del accounts["a"]
    assert "owner_contacts" not in overview(path="/mcp/compact")
    accounts["b"] = [{"id": "hidden", "platform": "telegram", "label": "Secret", "self_provider_id": "13579"}]
    write(lambda doc: doc["profiles"]["reader"]["tools"].remove("messages_capabilities"))
    assert "owner_contacts" not in overview("b", path="/mcp/compact")


# spec: ANYM-1013
def test_only_verified_whatsapp_phone_ids_can_supply_a_number(contacts):
    client, accounts, _, _ = contacts
    accounts["a"] = [dict(id=f"wa{i}", platform="whatsapp", label="Desk", self_provider_id=v,
                          phone="+12025550199", private="not for discovery")
                     for i, v in enumerate((None, "12025550199@lid", "0123456@c.us", "1234567890123456@c.us",
                                            "12025550199@c.us\n", 12025550199))]
    accounts["a"].append({"id": "tg", "label": "Older", "platform": "telegram"})
    rows = call(client, "platform_capabilities")["structuredContent"]["owner_contacts"]
    assert len(rows) == 7
    assert all("phone" not in row and "private" not in row for row in rows)
    assert rows[1]["self_provider_id"] is None and rows[-1]["self_provider_id"] is None
    assert all("phone" not in row for row in call(client, "messages_capabilities")["structuredContent"]["accounts"])


# spec: ANYM-1013
def test_compact_finds_the_owner_not_recipient_search(contacts):
    client, _, _, _ = contacts
    for query in ("Мои контакты", "мой телефон", "мой telegram id", "my contacts", "my phone number",
                  "my Telegram ID", "my WhatsApp number", "owner contacts"):
        result = call(client, "platform_search_tools", {"query": query, "limit": 1}, path="/mcp/compact")
        first = result["structuredContent"]["tools"][0]
        assert first["name"] == "messages_capabilities" and "self_provider_id" in first["description"]
    args = {"name": first["name"], "arguments": {}}
    rows = call(client, "platform_call_tool", args, path="/mcp/compact")["structuredContent"]["accounts"]
    assert rows[1]["phone"] == "+12025550134"
