"""The MCP layer: what a client actually sees over the protocol.

Most tests connect the SDK's client to the server in-process. One launches the
real server as a subprocess over stdio — the way an MCP client runs it — from an
unrelated working directory.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, StdioServerParameters

from conftest import WARLOCK, FakeBungie, inst
from vaultpilot import __version__
from vaultpilot.config import Settings
from vaultpilot.server import INSTRUCTIONS, create_server
from vaultpilot.tools.registry import ToolContext, build_default_context

EXPECTED_TOOLS = {
    "ping", "manifest_status_get",
    "auth_status", "auth_start", "auth_complete", "auth_logout",
    "get_account_summary", "get_vault", "get_character_inventory", "search_items",
    "get_currencies", "get_quests", "get_weekly_priorities", "get_triumphs",
    "recommendations_get",
    "transfer_item", "equip_item",
}


def drive(ctx: ToolContext, script, **settings: Any):
    """Connect an in-process MCP client to a server built on ``ctx`` and run ``script``."""
    server = create_server(Settings(_env_file=None, **settings), ctx)

    async def main():
        async with Client(server) as client:
            return await script(client)

    return asyncio.run(main())


def call(ctx: ToolContext, name: str, arguments: dict | None = None, **settings: Any):
    async def script(client: Client):
        return await client.call_tool(name, arguments or {})

    return drive(ctx, script, **settings)


def payload(result) -> dict:
    return json.loads(result.content[0].text)


# --- discovery ---

def test_server_identity_instructions_and_tool_list():
    async def script(client: Client):
        return client.server_info, client.instructions, (await client.list_tools()).tools

    info, instructions, tools = drive(build_default_context(), script)
    assert (info.name, info.version) == ("vaultpilot", __version__)
    assert instructions == INSTRUCTIONS
    assert {t.name for t in tools} == EXPECTED_TOOLS


def test_tool_schemas_are_documented_and_do_not_leak_internals():
    async def script(client: Client):
        return {t.name: t for t in (await client.list_tools()).tools}

    tools = drive(build_default_context(), script)
    for name, tool in tools.items():
        assert tool.description and len(tool.description) > 20, name
        properties = tool.input_schema.get("properties", {})
        assert "request_id" not in properties and "ctx" not in properties, name
        for arg, schema in properties.items():
            assert schema.get("description"), f"{name}.{arg} has no description"
    transfer = tools["transfer_item"].input_schema
    assert transfer["required"] == ["item_instance_id", "destination"]
    assert tools["get_vault"].input_schema["properties"]["detail"]["enum"] == ["summary", "full"]
    assert tools["get_vault"].input_schema.get("required", []) == []


# --- results ---

def test_successful_call_returns_envelope_as_text_and_structured_content():
    result = call(build_default_context(), "get_vault", {"limit": 2, "detail": "full"})
    assert result.is_error is False
    body = payload(result)
    assert result.structured_content == body
    assert set(body) == {"data", "meta", "warnings"}
    assert body["data"]["returned"] == 2
    assert body["meta"]["requestId"].startswith("req-") and len(body["meta"]["requestId"]) > 8


def test_request_ids_are_unique_per_call():
    ctx = build_default_context()
    ids = {payload(call(ctx, "get_currencies"))["meta"]["requestId"] for _ in range(3)}
    assert len(ids) == 3


def test_ping_reports_mode_and_version():
    body = payload(call(build_default_context(), "ping"))
    assert body["data"] == {"ok": True, "server": "vaultpilot", "version": __version__,
                            "mode": "mock"}


def test_known_failure_is_flagged_and_explained():
    result = call(build_default_context(), "get_character_inventory", {"character_id": "x"})
    assert result.is_error is True
    body = payload(result)
    assert body["data"] is None
    assert body["error"]["code"] == "not_found"
    assert "Valid character ids" in body["error"]["hint"]
    assert body["warnings"] == [f"not_found: {body['error']['message']}"]
    assert result.structured_content == body


def test_refused_write_is_flagged_with_the_reason():
    ctx = build_default_context()
    result = call(ctx, "transfer_item", {"item_instance_id": "1008", "destination": "vault"})
    assert result.is_error is True
    error = payload(result)["error"]
    assert error["code"] == "action_refused" and "currently equipped" in error["message"]


def test_invalid_arguments_are_rejected_by_the_schema():
    result = call(build_default_context(), "get_vault", {"limit": "many"})
    assert result.is_error is True
    assert "limit" in result.content[0].text
    result = call(build_default_context(), "get_vault", {"detail": "everything"})
    assert result.is_error is True


def test_unexpected_exception_is_reported_generically_without_leaking_details():
    ctx = build_default_context()

    def boom(*_args, **_kwargs):
        raise RuntimeError("secret internal detail")

    ctx.profile_service.get_items = boom  # type: ignore[method-assign]
    result = call(ctx, "get_vault")
    assert result.is_error is True
    body = payload(result)
    assert body["error"]["code"] == "error"
    assert "secret internal detail" not in result.content[0].text
    assert body["meta"]["requestId"] in body["error"]["hint"]


def test_read_only_mode_hides_write_tools_from_clients():
    async def script(client: Client):
        names = {t.name for t in (await client.list_tools()).tools}
        return names, await client.call_tool("transfer_item", {
            "item_instance_id": "1001", "destination": "vault"})

    names, result = drive(build_default_context(), script, vaultpilot_read_only=True)
    assert names == EXPECTED_TOOLS - {"transfer_item", "equip_item"}
    assert result.is_error is True  # unknown tool


# --- the live stack through the protocol ---

def test_live_read_and_write_through_mcp(live_ctx: ToolContext, bungie: FakeBungie):
    async def script(client: Client):
        vault = await client.call_tool("search_items", {"query": "gjallarhorn"})
        moved = await client.call_tool("transfer_item", {
            "item_instance_id": inst(2), "destination": "character", "character_id": WARLOCK})
        after = await client.call_tool("get_vault", {})
        return vault, moved, after

    found, moved, after = drive(live_ctx, script)
    item = payload(found)["data"]["items"][0]
    assert (item["name"], item["tier"], item["power"]) == ("Gjallarhorn", "Exotic", 2012)
    assert payload(found)["meta"]["source"] == "live"
    assert payload(moved)["data"]["after"] == {"location": "character",
                                               "character_id": WARLOCK}
    assert payload(after)["data"]["used"] == 7
    assert len(bungie.bodies("TransferItem")) == 1


def test_live_mode_without_credentials_returns_setup_instructions(live_ctx: ToolContext):
    live_ctx.settings.bungie_client_id = ""
    result = call(live_ctx, "get_vault")
    assert result.is_error is True
    error = payload(result)["error"]
    assert error["code"] == "not_configured"
    assert "BUNGIE_CLIENT_ID" in error["message"] and "bungie.net" in error["hint"]
    status = payload(call(live_ctx, "auth_status"))
    assert status["data"]["state"] == "not_configured"


def test_concurrent_tool_calls(live_ctx: ToolContext):
    """Tool functions run on worker threads; overlapping calls must not interfere."""
    queries = ("fatebringer", "sunshot", "gjallarhorn", "helmet", "sword") * 3

    async def script(client: Client):
        return await asyncio.gather(
            *(client.call_tool("search_items", {"query": q}) for q in queries))

    results = drive(live_ctx, script)
    assert len(results) == 15 and all(not res.is_error for res in results)
    assert [payload(res)["data"]["total"] for res in results] == [4, 1, 1, 4, 2] * 3


# --- the real thing: a subprocess over stdio ---

@pytest.mark.parametrize("mode", ["legacy", "auto"])
def test_stdio_subprocess_from_an_unrelated_directory(tmp_path: Path, mode: str):
    """Launch the server the way an MCP client does and complete a real handshake.

    ``legacy`` is the initialize handshake older clients use; ``auto`` negotiates the
    newest protocol version. The working directory has nothing to do with the project.
    """
    env = {
        "VAULTPILOT_MODE": "mock",
        "VAULTPILOT_HOME": str(tmp_path / "home"),
        "VAULTPILOT_ENV_FILE": str(tmp_path / "none.env"),
        "LOG_LEVEL": "WARNING",
        "PYTHONPATH": os.pathsep.join(sys.path),
    }
    params = StdioServerParameters(command=sys.executable, args=["-m", "vaultpilot.server"],
                                   env=env, cwd=str(tmp_path))

    async def main():
        async with Client(params, mode=mode) as client:
            tools = (await client.list_tools()).tools
            ping = await client.call_tool("ping", {})
            vault = await client.call_tool("get_vault", {"limit": 1})
            return client.server_info, tools, ping, vault

    info, tools, ping, vault = asyncio.run(asyncio.wait_for(main(), timeout=60))
    assert info.name == "vaultpilot"
    assert {t.name for t in tools} == EXPECTED_TOOLS
    assert payload(ping)["data"]["mode"] == "mock"
    assert payload(vault)["data"]["capacity"] == 1300
