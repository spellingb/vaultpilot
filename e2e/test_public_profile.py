"""Live: a real player's public profile, read with only an API key.

Bungie gives a bare API key the data a player has not made private: the account,
its characters, what they have equipped, and — with Bungie's default privacy
settings — progression (milestones, triumphs). The vault, carried items and
currencies need a sign-in; here we check those are *reported as unavailable*
rather than returned empty.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from mcp import Client

from support import (
    CLASSES,
    assert_character_loadout,
    assert_envelope,
    assert_triumphs,
    assert_weekly_priorities,
    component_is_visible,
    is_timestamp,
)
from vaultpilot import shaping
from vaultpilot.bungie import profile as bp
from vaultpilot.bungie.manifest import Manifest
from vaultpilot.bungie.profile import ProfileApi
from vaultpilot.config import Settings
from vaultpilot.envelope import AuthError
from vaultpilot.server import create_server
from vaultpilot.tools import registry as r
from vaultpilot.tools.registry import ToolContext


@pytest.fixture(scope="module")
def profile(public_api: ProfileApi) -> dict[str, Any]:
    """Everything the tools ask for, in one keyless request."""
    wanted = (bp.INVENTORY_COMPONENTS | bp.CURRENCY_COMPONENTS | bp.QUEST_COMPONENTS
              | bp.MILESTONE_COMPONENTS | bp.TRIUMPH_COMPONENTS)
    return public_api.get_profile(wanted)


@pytest.fixture(scope="module")
def character_ids(profile: dict[str, Any]) -> set[str]:
    return set(profile["characters"]["data"])


def test_account_and_characters_are_public(profile: dict[str, Any]):
    for name in ("profile", "characters", "characterEquipment"):
        assert component_is_visible(profile, name), f"{name} should be public"
    assert is_timestamp(profile.get("responseMintedTimestamp"))


def test_account_summary_describes_the_named_player(public_ctx: ToolContext,
                                                    player: dict[str, Any],
                                                    bungie_name: tuple[str, int]):
    result = assert_envelope(r.get_account_summary(public_ctx))
    assert result["meta"]["manifestVersion"]
    assert is_timestamp(result["meta"]["retrievedAt"])

    account = result["data"]["account"]
    name, code = bungie_name
    shown_name, _, shown_code = account["display_name"].rpartition("#")
    assert (shown_name.casefold(), int(shown_code)) == (name.casefold(), code)
    assert account["membership_id"] == str(player["membershipId"])
    assert account["membership_type"] != "unknown"

    characters = result["data"]["characters"]
    assert 1 <= len(characters) <= 3
    for character in characters:
        assert character["character_id"].isdigit()
        assert character["class_type"] in CLASSES
        assert character["light_level"] > 0
        assert character["race"]
        assert character["hours_played"] >= 0
        assert is_timestamp(character["last_played"])
    played = [c["last_played"] for c in characters]
    assert played == sorted(played, reverse=True)  # most recent first


def test_equipped_gear_resolves_against_real_definitions(profile: dict[str, Any],
                                                         definitions: Manifest):
    """Real item and instance payloads through the real shaping code."""
    visible = dict(profile)
    characters = profile["characters"]["data"]
    # Parts a bare key may not see are blanked so the equipped gear can be shaped alone.
    if not component_is_visible(profile, "profileInventory"):
        visible["profileInventory"] = {"data": {"items": []}}
    if not component_is_visible(profile, "characterInventories"):
        visible["characterInventories"] = {"data": {cid: {"items": []} for cid in characters}}

    snapshot = shaping.shape_items(visible, definitions)
    assert snapshot.vault_capacity and snapshot.postmaster_capacity
    for character_id, raw in characters.items():
        class_type = shaping.CLASS_TYPES[raw["classType"]]
        assert_character_loadout(character_id, class_type, snapshot)

    equipped = [i for i in snapshot.items if i.equipped]
    assert not [i.name for i in equipped if i.name.startswith("Unknown item")]
    assert all(i.bucket != "Unknown" for i in equipped)
    # Only weapons and armor have a power level; a sparrow's Speed or a subclass's ability
    # stat arrives in the same field and must not be mistaken for one.
    assert not [(i.name, i.power) for i in equipped
                if i.power is not None and i.item_type not in ("weapon", "armor")]
    # Every character also has a subclass equipped; it is an item like any other.
    for character_id in characters:
        assert any(i.item_type == "subclass" and i.character_id == character_id
                   for i in equipped)


def test_weekly_milestones(public_ctx: ToolContext, profile: dict[str, Any],
                           character_ids: set[str]):
    if not component_is_visible(profile, "characterProgressions"):
        pytest.skip("this player keeps their progression private")
    result = assert_envelope(r.get_weekly_priorities(
        public_ctx, detail="full", include_completed=True, limit=100))
    assert_weekly_priorities(result["data"], character_ids)
    for row in result["data"]["priorities"] + result["data"]["other_milestones"]:
        assert not row["name"].startswith("Milestone #"), row["name"]  # resolved to a real name
        for entry in row["characters"]:
            if any(a.get("challenges") or a.get("phases_total") for a in entry["activities"]):
                assert entry["percent_complete"] is not None, row["name"]  # progress is known
            for activity in entry["activities"]:
                assert activity["name"] and activity["name"] != "Activity", row["name"]
                for challenge in activity.get("challenges", []):
                    assert challenge["description"]
                    assert challenge["completion_value"] >= 0

    summary = assert_envelope(r.get_weekly_priorities(public_ctx))
    assert_weekly_priorities(summary["data"], character_ids)
    assert all(not all(c["complete"] for c in row["characters"])
               for row in summary["data"]["priorities"])  # finished ones are hidden by default


def test_triumphs(public_ctx: ToolContext, profile: dict[str, Any]):
    if not component_is_visible(profile, "profileRecords"):
        pytest.skip("this player keeps their triumphs private")
    everything = assert_envelope(r.get_triumphs(public_ctx, status="all", detail="full",
                                               limit=100))
    assert_triumphs(everything["data"])
    assert everything["data"]["total"] == sum(everything["data"]["counts"].values())
    rows = everything["data"]["items"]
    assert len({row["record_hash"] for row in rows}) == len(rows)  # each triumph listed once
    for row in rows:
        for objective in row.get("objectives", []):
            assert objective["description"]

    default = assert_envelope(r.get_triumphs(public_ctx))
    assert all(row["status"] == "in_progress" for row in default["data"]["items"])
    assert all(not seal["complete"] for seal in default["data"]["seals"])

    # Paging walks the whole list without repeating or dropping anything.
    first = r.get_triumphs(public_ctx, status="completed", limit=100)["data"]
    if first["cursor"]:
        second = r.get_triumphs(public_ctx, status="completed", limit=100,
                                cursor=first["cursor"])["data"]
        assert second["returned"] == min(100, first["total"] - 100)


@pytest.mark.parametrize(("tool", "component"), [
    (r.get_vault, "profileInventory"),
    (r.get_currencies, "profileCurrencies"),
    (r.get_quests, "characterInventories"),
])
def test_private_data_is_reported_as_unavailable_never_as_empty(
        public_ctx: ToolContext, profile: dict[str, Any], tool, component: str):
    if component_is_visible(profile, component) and (
            tool is not r.get_vault or component_is_visible(profile, "characterInventories")):
        assert_envelope(tool(public_ctx))  # this player made it public: it must simply work
        return
    with pytest.raises(AuthError) as err:
        tool(public_ctx)
    assert "did not return" in str(err.value)
    assert err.value.hint


def test_the_same_data_through_the_mcp_server(public_ctx: ToolContext):
    """The full path a client takes: MCP request -> tool -> Bungie -> shaped JSON result."""
    server = create_server(Settings(_env_file=None), public_ctx)

    async def main():
        async with Client(server) as client:
            return await client.call_tool("get_account_summary", {})

    result = asyncio.run(main())
    assert result.is_error is False
    body = json.loads(result.content[0].text)
    assert body == result.structured_content
    assert body["meta"]["source"] == "live" and body["data"]["characters"]
