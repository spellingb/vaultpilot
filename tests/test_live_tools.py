"""The read tools on the full live stack, against the fake Bungie.

Every assertion here goes through the real path a tool call takes: registry ->
LiveProfileService -> ProfileApi -> BungieClient -> (fake) HTTP -> shaping ->
manifest lookups. The profile fixture uses real item/record/milestone hashes.
"""

from __future__ import annotations

import httpx
import pytest

from conftest import MEMBERSHIP_ID, TITAN, WARLOCK, FakeBungie, inst, platform_error
from vaultpilot.envelope import (
    AuthError,
    ConfigError,
    InvalidInputError,
    NotFoundError,
    UpstreamError,
)
from vaultpilot.tools import registry as r
from vaultpilot.tools.registry import ToolContext


def names(rows: list[dict]) -> list[str]:
    return [row["name"] for row in rows]


def profile_calls(bungie: FakeBungie) -> list[str]:
    return [req.url.params["components"] for req in bungie.calls(f"/Profile/{MEMBERSHIP_ID}/")]


# --- account ---

def test_account_summary(live_ctx: ToolContext):
    result = r.get_account_summary(live_ctx)
    data = result["data"]
    assert data["account"] == {"membership_type": "steam", "membership_id": MEMBERSHIP_ID,
                               "display_name": "FixtureGuardian#0042"}
    # Most recently played character first.
    assert [(c["class_type"], c["light_level"]) for c in data["characters"]] == [
        ("warlock", 2008), ("titan", 1970)]
    warlock = data["characters"][0]
    assert warlock["character_id"] == WARLOCK
    assert warlock["race"] == "Awoken"
    assert warlock["title"] == "Rivensbane"
    assert warlock["hours_played"] == 412
    assert data["season"] == "Monument of Triumph"
    assert result["meta"]["source"] == "live"
    assert result["meta"]["manifestVersion"].startswith("fixture.")
    assert result["warnings"] == []  # no mock warning in live mode


def test_account_summary_full_adds_storage_usage(live_ctx: ToolContext):
    storage = r.get_account_summary(live_ctx, detail="full")["data"]["storage"]
    assert storage["vault"] == {"used": 8, "capacity": 1300}
    assert storage["postmaster"][WARLOCK] == {"used": 2, "capacity": 21}


def test_cross_save_picks_the_primary_membership(live_ctx: ToolContext, bungie: FakeBungie):
    # The fixture account lists a second (overridden) Xbox membership; it must be ignored.
    r.get_account_summary(live_ctx)
    assert all(f"/Destiny2/3/Profile/{MEMBERSHIP_ID}/" in req.url.path
               for req in bungie.calls("/Profile/"))


# --- vault ---

def test_vault_lists_only_vault_items_grouped_and_sorted(live_ctx: ToolContext):
    data = r.get_vault(live_ctx, limit=100)["data"]
    assert data["used"] == 8 and data["capacity"] == 1300
    assert data["by_type"] == {"weapon": 5, "armor": 2, "ghost": 1}
    assert data["by_bucket"]["Kinetic Weapons"] == 3
    # Slot order, then highest power first. Consumable stacks are not vault items.
    assert names(data["items"]) == [
        "Fatebringer", "Fatebringer", "Fatebringer", "Gjallarhorn", "The Lament",
        "Moonfang-X7 Crown", "Crushing Helm (CODA)", "Kill-Tracker Ghost"]
    assert [i["power"] for i in data["items"][:3]] == [2009, 1998, 1990]
    first = data["items"][0]
    assert first == {"item_instance_id": inst(2), "name": "Fatebringer",
                     "bucket": "Kinetic Weapons", "power": 2009, "type": "Hand Cannon",
                     "tier": "Legendary"}


def test_vault_full_detail_resolves_instance_state(live_ctx: ToolContext):
    data = r.get_vault(live_ctx, detail="full", tier="exotic")["data"]
    gjallarhorn = next(i for i in data["items"] if i["name"] == "Gjallarhorn")
    assert gjallarhorn["item_hash"] == 1363886209
    assert gjallarhorn["damage_type"] == "Solar"
    assert gjallarhorn["locked"] is True
    assert gjallarhorn["unique_label"] == "exotic_weapon"
    assert gjallarhorn["transferable"] is True
    assert data["total"] == 2  # Gjallarhorn + The Lament


def test_vault_pagination_walks_every_item_exactly_once(live_ctx: ToolContext):
    seen, cursor = [], None
    while True:
        result = r.get_vault(live_ctx, limit=3, cursor=cursor)
        seen += [i["item_instance_id"] for i in result["data"]["items"]]
        cursor = result["data"]["cursor"]
        if cursor is None:
            break
        assert any("cursor=" in w for w in result["warnings"])
    assert len(seen) == len(set(seen)) == 8


def test_vault_filters(live_ctx: ToolContext):
    assert names(r.get_vault(live_ctx, item_type="armor")["data"]["items"]) == [
        "Moonfang-X7 Crown", "Crushing Helm (CODA)"]
    assert r.get_vault(live_ctx, item_type="ship")["data"]["total"] == 0


def test_bad_cursor_is_invalid_input(live_ctx: ToolContext):
    with pytest.raises(InvalidInputError):
        r.get_vault(live_ctx, cursor="banana")


# --- character inventory ---

def test_character_inventory_equipped_first_then_carried_then_postmaster(live_ctx: ToolContext):
    data = r.get_character_inventory(live_ctx, WARLOCK, limit=100)["data"]
    assert data["class_type"] == "warlock" and data["light_level"] == 2008
    assert data["counts"] == {"equipped": 13, "carried": 5, "postmaster": 2}
    rows = data["items"]
    equipped = [row for row in rows if row.get("equipped")]
    assert names(equipped)[:3] == ["Fatebringer", "Sunshot", "Falling Guillotine"]
    assert "Dawnblade" in names(equipped)  # the worn subclass is shown...
    assert "Voidwalker" not in names(rows)  # ...spare subclasses and emblems are not
    assert "Absolute Zero" not in names(rows)
    assert names(rows)[-2:] == ["Hollow Words", "Exotic Engram"]
    assert rows[-1]["location"] == "postmaster"
    # Rows do not repeat what the listing already implies.
    assert "character_id" not in rows[0] and "location" not in rows[0]


def test_character_inventory_item_type_filter_reveals_hidden_kinds(live_ctx: ToolContext):
    data = r.get_character_inventory(live_ctx, WARLOCK, item_type="subclass")["data"]
    assert sorted(names(data["items"])) == ["Dawnblade", "Voidwalker"]


def test_unknown_character_lists_the_valid_ids(live_ctx: ToolContext):
    with pytest.raises(NotFoundError) as err:
        r.get_character_inventory(live_ctx, "123")
    assert WARLOCK in (err.value.hint or "") and "titan" in (err.value.hint or "")


# --- search ---

def test_search_matches_names_and_types_across_all_locations(live_ctx: ToolContext):
    data = r.search_items(live_ctx, "hand cannon")["data"]
    assert names(data["items"]) == ["Sunshot", "Fatebringer", "Fatebringer", "Fatebringer",
                                    "Fatebringer"]  # highest power first
    assert data["items"][0]["location"] == "character"
    assert data["items"][0]["character_id"] == WARLOCK
    assert data["items"][1]["location"] == "vault"
    assert data["characters"] == {WARLOCK: "warlock", TITAN: "titan"}


def test_search_filters_combine(live_ctx: ToolContext):
    exotics = r.search_items(live_ctx, tier="Exotic", item_type="weapon")["data"]
    assert sorted(names(exotics["items"])) == ["Gjallarhorn", "Riskrunner", "Sunshot",
                                               "The Lament"]
    assert names(r.search_items(live_ctx, damage_type="arc", min_power=2000)["data"]["items"]) \
        == ["BrayTech RWP Mk. II"]
    assert names(r.search_items(live_ctx, class_type="titan")["data"]["items"]) == [
        "Crushing Helm (CODA)"]
    assert names(r.search_items(live_ctx, location="postmaster")["data"]["items"]) == [
        "Hollow Words", "Exotic Engram"]
    assert names(r.search_items(live_ctx, character_id=TITAN, item_type="weapon")["data"][
        "items"]) == ["The Fool's Remedy"]
    assert r.search_items(live_ctx, "no such thing")["data"]["total"] == 0


def test_search_rejects_an_unknown_location(live_ctx: ToolContext):
    with pytest.raises(InvalidInputError):
        r.search_items(live_ctx, location="orbit")


def test_filter_values_are_normalised_and_typos_are_errors_not_empty_results(
        live_ctx: ToolContext):
    # Case, whitespace and common plurals are accepted...
    assert r.get_vault(live_ctx, item_type=" Weapons ", tier="EXOTIC")["data"]["total"] == 2
    assert r.search_items(live_ctx, item_type="sparrow")["data"]["total"] == 1
    assert r.search_items(live_ctx, item_type="")["data"]["total"] == \
        r.search_items(live_ctx)["data"]["total"]
    # ...but an unknown value says what is allowed instead of quietly matching nothing.
    for call in (lambda: r.get_vault(live_ctx, item_type="guns"),
                 lambda: r.get_vault(live_ctx, tier="mythic"),
                 lambda: r.search_items(live_ctx, damage_type="fire"),
                 lambda: r.search_items(live_ctx, class_type="wizard"),
                 lambda: r.get_character_inventory(live_ctx, WARLOCK, item_type="stuff")):
        with pytest.raises(InvalidInputError) as err:
            call()
        assert "Use one of:" in (err.value.hint or "")


# --- currencies ---

def test_currencies_summary_and_full(live_ctx: ToolContext):
    assert r.get_currencies(live_ctx)["data"] == [
        {"name": "Glimmer", "quantity": 250000}, {"name": "Bright Dust", "quantity": 4120}]
    full = r.get_currencies(live_ctx, detail="full")["data"]
    materials = {b["name"]: b["quantity"] for b in full if b["kind"] == "material"}
    # Two stacks of Enhancement Cores (300 + 12) are reported as one total.
    assert materials == {"Ascendant Shard": 7, "Enhancement Core": 312,
                         "Enhancement Prism": 41}


# --- quests ---

def test_quests_progress_comes_from_instanced_and_uninstanced_objectives(live_ctx: ToolContext):
    data = r.get_quests(live_ctx, detail="full")["data"]
    quest, bounty = data["items"]
    assert quest["name"] == "O Deepsight Mine" and quest["kind"] == "quest"
    assert quest["status"] == "in_progress" and quest["percent_complete"] == 67
    assert quest["tracked"] is True and quest["id"] == f"{WARLOCK}:110539500"
    assert [o["complete"] for o in quest["objectives"]] == [True] * 4 + [False] * 2
    assert quest["objectives"][0]["description"] == "Kalli defeated"
    assert bounty["name"] == "Irradiant Contender" and bounty["kind"] == "bounty"
    assert bounty["status"] == "not_started" and bounty["id"] == inst(41)
    assert bounty["expires_at"] == "2026-12-01T17:00:00Z"
    assert data["by_status"] == {"in_progress": 1, "not_started": 1}


def test_quests_filters_and_validation(live_ctx: ToolContext):
    assert r.get_quests(live_ctx, kind="bounty")["data"]["total"] == 1
    assert r.get_quests(live_ctx, status="complete")["data"]["total"] == 0
    assert r.get_quests(live_ctx, character_id=TITAN)["data"]["total"] == 0
    with pytest.raises(InvalidInputError):
        r.get_quests(live_ctx, kind="chore")
    with pytest.raises(InvalidInputError):
        r.get_quests(live_ctx, status="done")


# --- weekly priorities ---

def test_weekly_priorities_group_milestones_across_characters(live_ctx: ToolContext):
    data = r.get_weekly_priorities(live_ctx)["data"]
    by_name = {p["name"]: p for p in data["priorities"]}
    assert set(by_name) == {"Last Wish", "The Desert Perpetual", "Weekly Clan Engrams"}
    assert data["reset_at"] == "2026-12-01T17:00:00Z"
    desert = {c["character_id"]: c["complete"] for c in
              by_name["The Desert Perpetual"]["characters"]}
    assert desert == {WARLOCK: False, TITAN: True}  # done on one character, open on the other
    assert "A Guardian Rises" not in by_name  # one-time milestones are not weekly priorities


def test_weekly_priorities_full_detail_and_filters(live_ctx: ToolContext):
    full = r.get_weekly_priorities(live_ctx, detail="full")["data"]
    desert = next(p for p in full["priorities"] if p["name"] == "The Desert Perpetual")
    activity = desert["characters"][0]["activities"][0]
    assert activity["name"] == "The Desert Perpetual: Standard"
    assert activity["challenges"][0]["description"] == "All encounters completed"
    assert (activity["phases_complete"], activity["phases_total"]) == (1, 4)
    assert [m["name"] for m in full["other_milestones"]] == ["A Guardian Rises"]

    # Finished everywhere -> hidden unless asked for.
    titan_only = r.get_weekly_priorities(live_ctx, character_id=TITAN)["data"]
    assert titan_only["priorities"] == []
    shown = r.get_weekly_priorities(live_ctx, character_id=TITAN, include_completed=True)
    assert [p["name"] for p in shown["data"]["priorities"]] == ["The Desert Perpetual"]


# --- triumphs ---

def test_triumphs_default_view_is_in_progress_closest_first(live_ctx: ToolContext):
    data = r.get_triumphs(live_ctx)["data"]
    assert data["score"] == {"active": 18250, "legacy": 42100, "lifetime": 60350}
    assert data["counts"] == {"completed": 15, "in_progress": 3, "not_started": 10,
                              "claimable": 1}
    assert all(t["status"] == "in_progress" for t in data["items"])
    percents = [t["percent_complete"] for t in data["items"]]
    assert percents == sorted(percents, reverse=True)
    # Summary lists only seals still in progress.
    assert data["seals"] == [{"name": "Star Baker", "title": "Star Baker", "complete": False,
                              "records_completed": 2, "records_total": 12}]


def test_triumphs_status_filter_query_and_seals(live_ctx: ToolContext):
    claimable = r.get_triumphs(live_ctx, status="claimable", detail="full")["data"]
    assert [(t["name"], t["title"]) for t in claimable["items"]] == [("Raids", "Rivensbane")]
    assert {s["name"]: s["complete"] for s in claimable["seals"]} == {
        "Star Baker": False, "The Pantheon": True}
    assert r.get_triumphs(live_ctx, status="all")["data"]["total"] == 29
    assert r.get_triumphs(live_ctx, status="incomplete")["data"]["total"] == 13
    assert names(r.get_triumphs(live_ctx, status="all", query="scepter")["data"]["items"]) == [
        "Ager's Scepter Catalyst"]
    with pytest.raises(InvalidInputError):
        r.get_triumphs(live_ctx, status="finished")


def test_hidden_and_internal_triumphs_are_not_revealed(live_ctx: ToolContext):
    everything = r.get_triumphs(live_ctx, status="all", limit=100, detail="full")["data"]["items"]
    secret = [t for t in everything if t["name"] == "Secret Triumph"]
    assert len(secret) == 1 and "description" not in secret[0]
    # The fixture also has an "invisible" record; it must not be listed at all (30 defs, 29 shown).
    assert len(everything) == 29


def test_character_scoped_triumph_carries_its_character(live_ctx: ToolContext):
    row = r.get_triumphs(live_ctx, query="Ager's", detail="full")["data"]["items"][0]
    assert row["character_id"] == WARLOCK


# --- efficiency ---

def test_each_tool_costs_one_profile_request_and_repeats_are_cached(
        live_ctx: ToolContext, bungie: FakeBungie):
    r.get_quests(live_ctx)
    assert len(profile_calls(bungie)) == 1  # the character list rode along
    r.get_weekly_priorities(live_ctx)  # needs a subset of what the quest call fetched
    r.get_quests(live_ctx, detail="full")
    assert len(profile_calls(bungie)) == 1
    r.get_vault(live_ctx)
    r.search_items(live_ctx, "x")
    r.get_character_inventory(live_ctx, WARLOCK)
    r.get_account_summary(live_ctx, detail="full")
    assert len(profile_calls(bungie)) == 2
    assert len(bungie.calls("GetMembershipsForCurrentUser")) == 1


# --- failures surface as taxonomy errors ---

def test_missing_credentials_give_setup_instructions(live_ctx: ToolContext):
    live_ctx.settings.bungie_api_key = ""
    with pytest.raises(ConfigError) as err:
        r.get_vault(live_ctx)
    assert "BUNGIE_API_KEY" in str(err.value)
    assert "bungie.net" in (err.value.hint or "")


def test_not_signed_in_is_an_auth_error(live_ctx: ToolContext, token_store):
    token_store.clear()
    with pytest.raises(AuthError) as err:
        r.get_account_summary(live_ctx)
    assert "vaultpilot-authorize" in (err.value.hint or "")


def test_withheld_inventory_component_explains_the_missing_permission(
        live_ctx: ToolContext, bungie: FakeBungie):
    # Without the inventory scope Bungie answers, but omits the component's data.
    bungie.profile["profileInventory"] = {"privacy": 2}
    with pytest.raises(AuthError) as err:
        r.get_vault(live_ctx)
    assert "ProfileInventories (102)" in str(err.value)
    assert "Read your Destiny 2 information" in (err.value.hint or "")


def test_bungie_maintenance_is_reported_plainly(live_ctx: ToolContext, bungie: FakeBungie):
    bungie.queue("/Profile/", *[platform_error(5, "SystemDisabled")] * 3)
    with pytest.raises(UpstreamError) as err:
        r.get_vault(live_ctx)
    assert "maintenance" in str(err.value)


def test_unknown_item_hashes_are_named_not_dropped(live_ctx: ToolContext, bungie: FakeBungie):
    bungie.profile["profileInventory"]["data"]["items"].append({
        "itemHash": 4242424242, "itemInstanceId": "6917529800000000099", "quantity": 1,
        "bucketHash": 138197802, "transferStatus": 0, "state": 0})
    data = r.search_items(live_ctx, "unknown")["data"]
    assert names(data["items"]) == ["Unknown item #4242424242"]


def test_account_without_destiny_profile(live_ctx: ToolContext, bungie: FakeBungie):
    bungie.memberships = {"destinyMemberships": [], "bungieNetUser": {}}
    with pytest.raises(NotFoundError):
        r.get_account_summary(live_ctx)


def test_gateway_error_page_is_retried_then_reported(live_ctx: ToolContext, bungie: FakeBungie):
    bungie.queue("/Profile/", httpx.Response(502, text="<html>Bad Gateway</html>"))
    assert r.get_account_summary(live_ctx)["data"]["characters"]  # one retry recovers
    bungie.queue("/Profile/", *[httpx.Response(502, text="<html>Bad Gateway</html>")] * 3)
    live_ctx.profile_service._api.invalidate()
    with pytest.raises(UpstreamError):
        r.get_account_summary(live_ctx)


def test_item_kind_vocabulary_matches_what_shaping_can_produce():
    from vaultpilot import shaping
    from vaultpilot.domain import ITEM_KINDS

    assert set(shaping.ITEM_TYPES.values()) | {"other"} == ITEM_KINDS


def test_percent_is_100_only_when_every_objective_is_complete():
    from vaultpilot.domain import ObjectiveProgress
    from vaultpilot.shaping import _percent

    def objective(progress: int, target: int, complete: bool = False) -> ObjectiveProgress:
        return ObjectiveProgress(description="x", progress=progress, completion_value=target,
                                 complete=complete)

    assert _percent([]) == 0
    assert _percent([objective(199, 200)]) == 99  # would round to 100
    assert _percent([objective(200, 200, complete=True)]) == 100
    assert _percent([objective(1, 1, complete=True), objective(0, 4)]) == 50
    assert _percent([objective(500, 100)]) == 99  # over-progressed but not flagged complete
    assert _percent([objective(0, 0)]) == 0
