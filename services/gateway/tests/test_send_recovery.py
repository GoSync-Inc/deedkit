"""An ambiguous messaging response can be handed off without the original tool arguments."""
import json

import httpx
import pytest
from starlette.testclient import TestClient

from test_module_selection import call
from test_send_guard_relay import HEADERS, REQUEST_ID, SEND, setup


# spec: ANYM-736, ANYM-160
@pytest.mark.parametrize("transport", ["rest", "mcp", "compact"])
@pytest.mark.parametrize("failure", ["timeout", "unavailable"])
def test_unknown_send_offers_only_the_original_status_lookup(tmp_path, transport, failure):
    def backend(path, args):
        if path == "/v1/get_send_status":
            return httpx.Response(200, json={"status": "queued"})
        if failure == "timeout":
            raise httpx.ReadTimeout("private detail")
        return httpx.Response(503, json={"request_id": REQUEST_ID, "error": "service_unavailable",
                                         "next_call": {"tool": "send_message", "arguments": SEND}})

    send, status = "messages_send_message", "messages_get_send_status"
    app, seen = setup(tmp_path, ("send",), tools=[send, status, "platform_call_tool"], answer=backend)
    with TestClient(app) as client:
        def invoke(tool, args):
            if transport == "rest":
                return client.post("/v1/" + tool, json=args, headers=HEADERS).json()
            if transport == "compact":
                return call(client, "platform_call_tool", {"name": tool, "arguments": args},
                            path="/mcp/compact")["structuredContent"]
            return call(client, tool, args, path="/mcp/modules/messaging")["structuredContent"]

        error = invoke(send, SEND)
        assert error["error"] == "mutation_outcome_unknown"
        assert error["outcome"] == "unknown" and error["automatic_retry"] is False
        assert [p for p, _ in seen] == ["/v1/send_message"]
        assert SEND["text"] not in json.dumps(error) and SEND["chat_id"] not in json.dumps(error)
        if failure == "unavailable":
            assert error["request_id"] == REQUEST_ID  # HTTP correlation only
            assert "HTTP trace" in error["hint"]
        assert "next_call.arguments.request_id" in error["hint"]
        assert SEND["request_id"] not in error["hint"]
        assert "not_found" in error["hint"]
        step = error["next_call"]
        lookup = {"request_id": SEND["request_id"]}
        assert step == {"tool": status, "arguments": lookup, "caller_supplies": []}
        assert invoke(step["tool"], step["arguments"])["status"] == "queued"
        assert seen[1:] == [("/v1/get_send_status", lookup)]


# spec: ANYM-736, ANYM-160
@pytest.mark.parametrize("key", [SEND["request_id"], "bad key with spaces", "agent-child:internal", "a" * 129])
def test_unknown_send_omits_hidden_or_unusable_status_step(tmp_path, key):
    tools = ["messages_send_message"]
    if key != SEND["request_id"]:
        tools.append("messages_get_send_status")
    app, seen = setup(tmp_path, ("send",), tools=tools, answer=lambda *_: httpx.Response(503, json={}))
    with TestClient(app) as client:
        error = client.post("/v1/messages_send_message", headers=HEADERS, json={**SEND, "request_id": key}).json()
    assert error["error"] == "mutation_outcome_unknown" and "next_call" not in error
    assert "hint" not in error
    assert [p for p, _ in seen] == ["/v1/send_message"]
