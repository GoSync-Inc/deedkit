"""The same photo can have both vision text and a separate OCR reading."""
import pytest
from starlette.testclient import TestClient

from test_module_selection import call, mcp

pytest_plugins = ("test_module_selection",)


# spec: ANYM-987, ANYM-964
@pytest.mark.parametrize("compact", [False, True])
def test_image_sources_are_discoverable_before_reading_a_file(gateway, compact):
    app, _, write, requests = gateway
    names = ["messages_get_file_text", "messages_search_files", "messages_search"]
    write(lambda p: p["profiles"]["reader"]["tools"].extend(
        [*names[:2], "platform_search_tools", "platform_call_tool"]))
    with TestClient(app) as client:
        if compact:
            tools = {}
            for name in names:
                args = {"module": "messaging", "query": name, "detail": "full"}
                result = call(client, "platform_search_tools", args, path="/mcp/compact")
                tools[name] = next(t for t in result["structuredContent"]["tools"] if t["name"] == name)
        else:
            result = mcp(client, "tools/list", path="/mcp/modules/messaging").json()["result"]
            tools = {t["name"]: t for t in result["tools"]}

    read = tools["messages_get_file_text"]
    content = read["inputSchema"]["properties"]["content"]
    assert "visible_text" in read["description"]
    assert "visible_text" in content["description"] and "OCR" in content["description"]
    assert "enriched" in content["description"] and "extracted" in content["description"]
    assert set(content["enum"]) == {"extracted", "enriched", "structured"}
    media = tools["messages_search"]["inputSchema"]["properties"]["include_media_text"]
    assert "visible_text" in media["description"] and "OCR" in media["description"]
    assert "description" in tools["messages_search_files"]["description"]
    assert "visible_text" in tools["messages_search_files"]["description"]
    assert all(path == "/v1/capabilities" for _, path in requests)
