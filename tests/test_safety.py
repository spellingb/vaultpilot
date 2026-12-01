"""Safety-guardrail tests (PLAN.md §12).

VaultPilot is read + act but never destructive, and its advisory text must avoid
destructive language. These tests encode those invariants so a future change
cannot quietly break them.
"""

from __future__ import annotations

import asyncio
import json

from conftest import WARLOCK, FakeBungie
from vaultpilot.bungie import actions
from vaultpilot.config import Settings
from vaultpilot.server import create_server
from vaultpilot.services.recommendation_engine import BANNED_TERMS
from vaultpilot.tools import registry as r
from vaultpilot.tools.registry import ToolContext, build_default_context

WRITE_TOOLS = {"transfer_item", "equip_item"}
# Tools that change local sign-in state only (never the Destiny account).
AUTH_TOOLS = {"auth_start", "auth_complete", "auth_logout"}
DESTRUCTIVE_WORDS = ("dismantle", "delete", "shard", "sell", "destroy", "discard", "remove",
                     "purge", "infuse", "lock")


def _tools(**settings):
    server = create_server(Settings(_env_file=None, **settings), build_default_context())
    return {tool.name: tool for tool in asyncio.run(server.list_tools())}


def test_recommendations_avoid_destructive_language():
    ctx = build_default_context()
    text = json.dumps(r.recommendations_get(ctx, limit=10, detail="full")).lower()
    offenders = [term for term in BANNED_TERMS if term in text]
    assert not offenders, f"recommendation text used banned terms: {offenders}"


def test_write_tools_report_non_destructive():
    ctx = build_default_context()
    result = r.transfer_item(ctx, "1001", "character", character_id="2305843009991000001")
    assert any("destroyed" in w.lower() for w in result["warnings"])


def test_no_destructive_tool_exists():
    # The act surface is limited to move/equip — nothing that deletes items.
    public = {name for name in dir(r) if not name.startswith("_")}
    for forbidden in ("dismantle_item", "delete_item", "shard_item", "vendor_sell"):
        assert forbidden not in public
    for name in _tools():
        assert not any(word in name for word in DESTRUCTIVE_WORDS), name


def test_only_transfer_and_equip_endpoints_are_ever_posted_to():
    paths = {value for name, value in vars(actions).items()
             if name.endswith("_PATH") and isinstance(value, str)}
    assert paths == {"/Destiny2/Actions/Items/TransferItem/",
                     "/Destiny2/Actions/Items/EquipItem/"}


def test_tool_annotations_tell_clients_what_is_safe():
    tools = _tools()
    assert WRITE_TOOLS <= set(tools)
    for name, tool in tools.items():
        hints = tool.annotations
        assert hints is not None, name
        if name in WRITE_TOOLS:
            assert hints.read_only_hint is False and hints.destructive_hint is False, name
        elif name in AUTH_TOOLS:
            assert hints.destructive_hint is False, name
        else:
            assert hints.read_only_hint is True, name


def test_write_tools_announce_that_they_change_the_real_inventory():
    tools = _tools()
    for name in WRITE_TOOLS:
        assert "CHANGES THE REAL" in tools[name].description


def test_read_only_mode_does_not_register_write_tools():
    tools = _tools(vaultpilot_read_only=True)
    assert not WRITE_TOOLS & set(tools)
    assert "get_vault" in tools


def test_read_tools_never_send_a_write_to_bungie(live_ctx: ToolContext, bungie: FakeBungie):
    r.auth_status(live_ctx)
    r.manifest_status_get(live_ctx)
    r.get_account_summary(live_ctx, detail="full")
    r.get_vault(live_ctx, detail="full")
    r.get_character_inventory(live_ctx, WARLOCK)
    r.search_items(live_ctx, "a")
    r.get_currencies(live_ctx, detail="full")
    r.get_quests(live_ctx, detail="full")
    r.get_weekly_priorities(live_ctx, detail="full")
    r.get_triumphs(live_ctx, status="all")
    r.recommendations_get(live_ctx, detail="full")
    assert [req.url.path for req in bungie.requests if req.method != "GET"] == []


def test_tokens_never_appear_in_tool_output(live_ctx: ToolContext):
    outputs = json.dumps([r.auth_status(live_ctx), r.get_account_summary(live_ctx)])
    assert "ACCESS-LIVE" not in outputs and "REFRESH-1" not in outputs
