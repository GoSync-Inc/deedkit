"""Call admission during a release. The owner process never contacts Docker or a provider."""
import asyncio
from contextlib import contextmanager
import fcntl
import json
import os
import subprocess
import sys
import time

import httpx2
import pytest
from fastapi.testclient import TestClient
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from app import create_app
from core import VoiceService
from outbound import CallingSettings
from test_agent_api import registry
from test_call_intent import ARCHIVE_WORDS, TYPED, TYPED_WORDS, preview, world  # noqa: F401
from test_destination_policy import AGENT_FOUND, Provider, external
from test_tasks import Archive, HEADERS, owner_headers, prepared

LOCKER = """
import fcntl, sys
with open(sys.argv[1], 'rb') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print('held', flush=True)
    sys.stdin.read()
"""


@contextmanager
def deploy(directory):
    with subprocess.Popen([sys.executable, "-c", LOCKER, str(directory / "admission.lock")],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE) as owner:
        try:
            assert owner.stdout.readline() == b"held\n"
            now = int(time.time())
            block = {"owner_pid": owner.pid, "projects": ["fixture"], "release": "a" * 40,
                     "since": now, "expected_until": now + 180}
            (directory / "admission-block.json").write_text(json.dumps(block))
            yield block
        finally:
            owner.stdin.close()


def configure(app):
    app.state.outbound.settings = CallingSettings(enabled=True)
    app.state.outbound.providers["twilio"] = provider = Provider()
    app.state.outbound.model_key = lambda b: "synthetic"
    return provider


# spec: ANYM-913
def test_http_entries_health_and_recovery(tmp_path):
    path, _, _ = registry(tmp_path)
    data = tmp_path / "data"
    app = create_app(data, Archive(), agent_registry=path)
    provider = configure(app)
    with TestClient(app, headers=owner_headers(data)) as client:
        browser = prepared(client)
        headers = {"Authorization": "Bearer alice"}
        brief = client.post("/v1/prepare_external_call", headers=headers, json={"brief": external()}).json()
        args = {"brief_id": brief["id"], "owner_instruction": "Owner words", **AGENT_FOUND}

        def check(code):
            assert client.get("/api/health").status_code == 200
            caps = client.post("/v1/capabilities", headers=headers, json={}).json()["admission"]
            assert caps["blocked"] and caps["state"] == code
            assert set(caps) == {"blocked", "state", "since", "retry_after_seconds"}
            result = client.post("/v1/dial_call", headers=headers, json=args).json()
            local = client.post("/api/calls/start", headers=HEADERS, json={"brief_id": browser["id"]}).json()
            assert result["error"] == local["detail"] == code
            assert local["since"] == caps["since"] == result["since"]
            if code == "maintenance":
                assert 15 <= result["retry_after_seconds"] <= 180 and local["retry_after_seconds"] >= 15
            else:
                assert "retry_after_seconds" not in result and not result["retryable"]
            assert not provider.dialed and not app.state.service.list_calls()

        with deploy(data):
            check("maintenance")
        check("maintenance_recovery")


# spec: ANYM-913
async def test_control_dial_preserves_maintenance_detail(tmp_path, monkeypatch):
    monkeypatch.setenv("VOICE_EXTERNAL_MCP", "1")
    app = create_app(tmp_path, Archive(), control_token="control-fixture-token")
    provider = configure(app)
    async with app.router.lifespan_context(app), httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app), headers={"Authorization": "Bearer control-fixture-token"}) as http:
        async with streamable_http_client("http://testserver/control/mcp", http_client=http) as streams:
            async with ClientSession(*streams[:2]) as client:
                await client.initialize()
                brief = await client.call_tool("prepare_external_call", {"brief": external()})
                args = {"brief_id": brief.structured_content["id"], "owner_instruction": "Owner words", **AGENT_FOUND}
                with deploy(tmp_path) as record:
                    result = await client.call_tool("dial_call", args)
                    text = result.content[0].text
                    assert result.is_error and "retry_after_seconds" in text and str(record["since"]) in text
                result = await client.call_tool("dial_call", args)
                assert result.is_error and "maintenance_recovery" in result.content[0].text
                assert "retry_after_seconds" not in result.content[0].text
                assert not provider.dialed and not app.state.service.list_calls()


# spec: ANYM-913
@pytest.mark.parametrize("confirm", [True, False])
def test_bound_intent_survives_maintenance_and_restart_once(world, confirm):  # noqa: F811
    w = world()
    w.offset = time.time() - w.api.intents.clock()
    args = ({"confirm_token": preview(w)["confirm_token"], "owner_instruction": ARCHIVE_WORDS} if confirm else
            {"to": TYPED, "owner_instruction": TYPED_WORDS, "goal": "Ask when it arrives", "request_id": "req-maint-1"})
    directory = w.service.directory
    with deploy(directory):
        refusal = w.tool("p1", "call", args)
        assert refusal["error"] == "maintenance" and refusal["retry_after_seconds"] >= 15
        assert not w.effects and not w.service.list_calls()
    w.service.close()
    w.boot()
    w.offset += 650
    assert w.tool("p1", "call", {**args, "owner_instruction": "different words"})["error"] == "idempotency_conflict"
    assert w.tool("p1", "call", args)["error"] == "maintenance_recovery"
    assert not w.effects
    (directory / "admission-block.json").unlink()
    first = w.tool("p1", "call", args)
    assert "error" not in first and w.tool("p1", "call", args) == first
    assert w.effects == 1 and len(w.service.list_calls()) == 1


# spec: ANYM-913
async def test_nonblocking_stable_inode_bad_marker_and_readback(tmp_path):
    from admission import status

    service = VoiceService(tmp_path)
    lock = tmp_path / "admission.lock"
    inode = lock.stat().st_ino
    assert lock.stat().st_mode & 0o777 == 0o644
    VoiceService(tmp_path).close()
    assert lock.stat().st_ino == inode
    assert not status(tmp_path)["blocked"]
    with deploy(tmp_path) as record:
        result = subprocess.run([sys.executable, "-m", "admission", "--check"],
                                env={**os.environ, "VOICE_DATA_DIR": str(tmp_path)}, capture_output=True, check=True)
        assert json.loads(result.stdout) == {"held": True, "block": record}
        (tmp_path / "admission-block.json").write_text("{")
        async with asyncio.timeout(1):
            for _ in range(20):
                assert status(tmp_path)["retry_after_seconds"] == 60
                await asyncio.sleep(0.001)
    assert status(tmp_path)["state"] == "maintenance_recovery"
    service.close()


# spec: ANYM-913
def test_durable_call_is_visible_before_exclusive_and_replay_stays_read_only(tmp_path):
    app = create_app(tmp_path, Archive())
    with TestClient(app, headers=owner_headers(tmp_path)) as client:
        brief = prepared(client)
        service = app.state.service
        observed = []
        with (tmp_path / "admission.lock").open("rb") as lock:
            def trace(statement):
                if statement == "COMMIT":
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        observed.append(statement)
            service.db.set_trace_callback(trace)
            call = service.start(brief["id"])
            service.db.set_trace_callback(None)
            assert observed == ["COMMIT"]
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert service.start(brief["id"]) == call
            assert service.list_calls()[0]["id"] == call["id"]


# spec: ANYM-913
def test_recovery_does_not_refresh_a_stale_authorization(world):  # noqa: F811
    w = world()
    w.offset = time.time() - w.api.intents.clock()
    args = {"confirm_token": preview(w)["confirm_token"], "owner_instruction": ARCHIVE_WORDS}
    with deploy(w.service.directory):
        assert w.tool("p1", "call", args)["error"] == "maintenance"
    w.offset += 670
    assert w.tool("p1", "call", args)["error"] == "maintenance_recovery"
    w.offset += 140
    (w.service.directory / "admission-block.json").unlink()
    assert w.tool("p1", "call", args)["error"] == "intent_expired"
    assert not w.effects


# spec: ANYM-913
def test_unreadable_marker_retains_the_safe_state(tmp_path, monkeypatch):
    import admission
    service = VoiceService(tmp_path)
    original = os.open

    def deny_marker(path, *args, **kwargs):
        if str(path).endswith("admission-block.json"):
            raise PermissionError
        return original(path, *args, **kwargs)

    with deploy(tmp_path):
        monkeypatch.setattr(os, "open", deny_marker)
        assert admission.status(tmp_path)["retry_after_seconds"] == 60
    assert admission.status(tmp_path)["state"] == "maintenance_recovery"
    service.close()


# spec: ANYM-913
def test_gateway_dial_distinguishes_retry_from_recovery(tmp_path):
    from test_gateway import call, gateway, port, server

    path, _, _ = registry(tmp_path)
    directory = tmp_path / "data"
    app = create_app(directory, Archive(), agent_registry=path)
    provider = configure(app)
    selected = port()
    with server(app, selected), gateway(
        tmp_path, {"calls": (f"http://127.0.0.1:{selected}", "alice")},
        {"calls": ["calls:prepare", "calls:read", "calls:dial"]},
        ["platform_capabilities", "calls_prepare_external_call", "calls_dial_call", "calls_get_call_status"],
    ) as (client, _, _):
        brief = call(client, "calls_prepare_external_call", {"brief": external()})
        args = {"brief_id": brief["id"], "owner_instruction": "Owner words", **AGENT_FOUND}
        with deploy(directory):
            denial = client.post("/v1/calls_dial_call", json=args).json()
            assert denial["error"] == "maintenance" and denial["retry_after_seconds"] >= 15
        denial = client.post("/v1/calls_dial_call", json=args).json()
        assert denial["error"] == "maintenance_recovery" and "retry_after_seconds" not in denial
        assert not provider.dialed and not app.state.service.list_calls()
