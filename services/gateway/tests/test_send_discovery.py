"""The client may lose the whole reply, including the gateway's recovery hint."""
import json

import pytest
from starlette.testclient import TestClient

from test_module_selection import call, mcp
from test_send_guard_relay import setup


# spec: ANYM-736, ANYM-160, ANYM-546
@pytest.mark.parametrize("can_check", [False, True])
def test_lost_reply_guidance_distinguishes_receipt_reads_from_continuing_a_send(tmp_path, can_check):
    direct, composite, status = "messages_send_message", "messages_send", "messages_get_send_status"
    tools = [direct, composite, "platform_search_tools", "platform_call_tool"]
    if can_check:
        tools.append(status)
    app, seen = setup(tmp_path, ("send",), tools=tools)
    with TestClient(app) as client:
        listing = mcp(client, "tools/list", path="/mcp/modules/messaging").json()["result"]["tools"]
        cards = {tool["name"]: tool for tool in listing}
        assert (status in cards) is can_check
        for name in (direct, composite):
            found = call(client, "platform_search_tools", {"query": name, "detail": "full"}, path="/mcp/compact")
            card, = (tool for tool in found["structuredContent"]["tools"] if tool["name"] == name)
            assert card["description"] == cards[name]["description"]
            assert card["inputSchema"] == cards[name]["inputSchema"]
            assert "do not resend" in card["description"].lower()
            assert "repeat it unchanged" not in card["description"]
        text = cards[direct]["description"]
        assert "reuse it after network" not in text
        assert ("get_send_status" in text) is can_check
        assert (status in json.dumps(cards[direct])) is can_check
        if can_check:
            assert status in text and "original request_id" in text and "not_found" in text and "HTTP trace" in text
            # A direct send and a composite parent can use identical keys for different actions.
            receipt = cards[status]["description"]
            assert "direct" in receipt and "Never use a composite" in receipt
            assert "unrelated" in receipt
            key = cards[status]["inputSchema"]["properties"]["request_id"]
            assert "direct send only" in key["description"]
        assert status not in cards[composite]["description"]
        assert "continue" in cards[composite]["description"]
        assert "no direct receipt" in cards[composite]["description"]
        key_help = cards[composite]["inputSchema"]["properties"]["request_id"]["description"]
        assert "repeat it" not in key_help and "confirm_token" in key_help
    assert not seen
