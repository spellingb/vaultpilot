"""Contract tests for the tool surface, run against the mock back end.

These import the registry functions directly (not the MCP server), so they run
without the MCP SDK. The same functions are exercised against the live stack in
test_live_tools.py; here the point is the envelope and input contract.
"""

from __future__ import annotations

import pytest

from vaultpilot.envelope import MAX_LIMIT, InvalidInputError, NotFoundError
from vaultpilot.tools import registry as r
from vaultpilot.tools.registry import build_default_context

WARLOCK = "2305843009991000001"
HUNTER = "2305843009991000002"


@pytest.fixture
def ctx():
    return build_default_context()


def assert_envelope(result):
    assert set(result) == {"data", "meta", "warnings"}
    assert "requestId" in result["meta"]
    assert isinstance(result["warnings"], list)


# --- every tool returns the envelope, and says when data is mock ---

def test_every_read_tool_returns_the_envelope_and_flags_mock_data(ctx):
    results = [
        r.auth_status(ctx), r.manifest_status_get(ctx), r.get_account_summary(ctx),
        r.get_vault(ctx), r.get_character_inventory(ctx, WARLOCK), r.search_items(ctx),
        r.get_currencies(ctx), r.get_quests(ctx), r.get_weekly_priorities(ctx),
        r.get_triumphs(ctx), r.recommendations_get(ctx),
    ]
    for result in results:
        assert_envelope(result)
        assert result["meta"]["source"] == "mock"
        assert any("Mock data" in w for w in result["warnings"])


def test_request_id_is_echoed(ctx):
    assert r.get_vault(ctx, request_id="req-42")["meta"]["requestId"] == "req-42"


# --- auth ---

def test_auth_start_then_status_is_authenticated(ctx):
    r.auth_start(ctx)
    status = r.auth_status(ctx)
    assert_envelope(status)
    assert status["data"]["state"] == "authenticated"


def test_auth_logout_clears_state(ctx):
    r.auth_start(ctx)
    r.auth_logout(ctx)
    assert r.auth_status(ctx)["data"]["state"] == "missing_token"


def test_auth_complete_requires_the_redirect_address(ctx):
    with pytest.raises(InvalidInputError):
        r.auth_complete(ctx, "   ")
    done = r.auth_complete(ctx, "https://localhost:7777/callback?code=c&state=s")
    assert done["data"]["state"] == "authenticated"


# --- reads ---

def test_account_summary(ctx):
    result = r.get_account_summary(ctx)
    assert_envelope(result)
    assert result["data"]["account"]["display_name"] == "MockGuardian"
    assert [c["character_id"] for c in result["data"]["characters"]] == [WARLOCK, HUNTER]


def test_vault_summary_vs_full_detail(ctx):
    summary = r.get_vault(ctx, detail="summary")
    full = r.get_vault(ctx, detail="full")
    assert summary["data"]["items"], "expected at least one vault item"
    # full carries fields the summary view omits
    assert "item_hash" not in summary["data"]["items"][0]
    assert "item_hash" in full["data"]["items"][0]
    assert summary["meta"]["detail"] == "summary" and full["meta"]["detail"] == "full"


def test_limit_is_clamped_with_warning(ctx):
    result = r.get_vault(ctx, limit=9999)
    assert any(str(MAX_LIMIT) in w for w in result["warnings"])
    low = r.get_vault(ctx, limit=0)
    assert low["data"]["returned"] == 1
    assert any("below minimum" in w for w in low["warnings"])


def test_pagination_metadata(ctx):
    first = r.get_vault(ctx, limit=2)
    assert first["data"]["returned"] == 2 and first["data"]["total"] == 5
    assert first["data"]["cursor"] == "2"
    last = r.get_vault(ctx, limit=2, cursor="4")
    assert last["data"]["returned"] == 1 and last["data"]["cursor"] is None


def test_character_inventory_requires_id(ctx):
    with pytest.raises(InvalidInputError):
        r.get_character_inventory(ctx, character_id="")


def test_character_inventory_rejects_unknown_character(ctx):
    with pytest.raises(NotFoundError):
        r.get_character_inventory(ctx, character_id="nope")


def test_search_weekly_triumphs_quests_on_mock(ctx):
    assert [i["name"] for i in r.search_items(ctx, "exotic")["data"]["items"]] == [
        "Mock Exotic Launcher", "Mock Exotic Fusion"]
    weekly = r.get_weekly_priorities(ctx)["data"]
    assert [p["name"] for p in weekly["priorities"]] == ["Mock Raid"]
    assert weekly["reset_at"] == "2026-06-30T17:00:00Z"
    triumphs = r.get_triumphs(ctx)["data"]
    assert [t["name"] for t in triumphs["items"]] == ["Mock Raid Master", "Mock Sharpshooter"]
    quests = r.get_quests(ctx, status="complete")["data"]
    assert [q["name"] for q in quests["items"]] == ["Crucible Victories"]


def test_recommendations_summary_vs_full(ctx):
    summary = r.recommendations_get(ctx)["data"]
    full = r.recommendations_get(ctx, detail="full")["data"]
    assert summary and len(summary) == len(full)
    assert "evidence" not in summary[0] and full[0]["evidence"]
    assert len(r.recommendations_get(ctx, limit=1)["data"]) == 1


# --- writes (read + act) ---

def test_transfer_item_to_vault_echoes_before_after(ctx):
    result = r.transfer_item(ctx, "1002", "vault")
    assert_envelope(result)
    assert result["data"]["after"]["location"] == "vault"
    assert result["data"]["before"]["location"] == "character"


def test_transfer_to_character_requires_character_id(ctx):
    with pytest.raises(InvalidInputError):
        r.transfer_item(ctx, "1001", "character")


def test_transfer_rejects_bad_destination(ctx):
    with pytest.raises(InvalidInputError):
        r.transfer_item(ctx, "1001", "nowhere")


def test_equip_item(ctx):
    result = r.equip_item(ctx, "1003", HUNTER)
    assert result["data"]["after"]["equipped"] is True


def test_mock_writes_change_what_reads_return(ctx):
    r.transfer_item(ctx, "1001", "character", character_id=HUNTER)
    held = r.get_character_inventory(ctx, HUNTER)["data"]["items"]
    assert "Mock Hand Cannon" in [i["name"] for i in held]
    assert r.get_vault(ctx)["data"]["used"] == 4
