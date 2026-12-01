"""The read tools on the full live stack, against the fake Bungie.

Every assertion here goes through the real path a tool call takes: registry ->
LiveProfileService -> ProfileApi -> BungieClient -> (fake) HTTP -> shaping ->
manifest lookups. The profile fixture uses real item/record/milestone hashes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest

from conftest import MEMBERSHIP_ID, TITAN, WARLOCK, Clock, FakeBungie, inst, platform_error
from vaultpilot.bungie.client import BungieClient
from vaultpilot.bungie.manifest import Manifest
from vaultpilot.bungie.profile import ProfileApi
from vaultpilot.envelope import (
    AuthError,
    ConfigError,
    InvalidInputError,
    NotFoundError,
    UpstreamError,
)
from vaultpilot.services.live_profile import LiveProfileService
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


def test_only_weapons_and_armor_report_a_power_level(live_ctx: ToolContext):
    """Seen on a real profile: sparrows put Speed in the same field, subclasses an ability."""
    rows = r.get_character_inventory(live_ctx, WARLOCK, limit=100, detail="full")["data"]["items"]
    by_name = {row["name"]: row for row in rows}
    assert "power" not in by_name["Fast Track"]  # a sparrow; the fixture gives it Speed 160
    assert "power" not in by_name["Dawnblade"]  # a subclass
    assert by_name["Fatebringer"]["power"] == 2003
    assert not [i["name"] for i in r.search_items(live_ctx, min_power=1, limit=100)["data"][
        "items"] if i["type"] in ("Vehicle", "Warlock Subclass")]


def test_gear_tier_and_enhanced_flag(live_ctx: ToolContext):
    rows = r.get_character_inventory(live_ctx, WARLOCK, limit=100, detail="full")["data"]["items"]
    by_name = {row["name"]: row for row in rows}
    assert by_name["Fatebringer"]["gear_tier"] == 5
    assert "gear_tier" not in by_name["Sunshot"]  # older gear has no tier
    # Bungie sets one flag for crafted and for enhanced weapons; the field says so.
    assert by_name["Falling Guillotine"]["crafted_or_enhanced"] is True
    assert by_name["Fatebringer"]["crafted_or_enhanced"] is False
    summary = r.get_character_inventory(live_ctx, WARLOCK, limit=1)["data"]["items"][0]
    assert summary["gear_tier"] == 5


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


def test_a_bounty_expires_by_the_services_clock(client: BungieClient, manifest: Manifest):
    """Expiry is judged against the injected clock, so the result does not depend on the
    day the tests run (the fixture bounty's expirationDate is a fixed moment)."""
    expiry = datetime(2026, 12, 1, 17, 0, tzinfo=UTC)

    def statuses_at(moment: datetime) -> dict[str, str]:
        service = LiveProfileService(client, ProfileApi(client), manifest, now=lambda: moment)
        return {quest.name: quest.status for quest in service.get_quests()}

    assert statuses_at(expiry - timedelta(seconds=1))["Irradiant Contender"] == "not_started"
    after = statuses_at(expiry)
    assert after["Irradiant Contender"] == "expired"
    assert after["O Deepsight Mine"] == "in_progress"  # no expirationDate: never expires
    assert statuses_at(expiry + timedelta(days=3650)) == after


def test_expired_bounties_are_counted_and_can_be_filtered(live_ctx: ToolContext,
                                                          clock: Clock):
    clock.now = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)
    data = r.get_quests(live_ctx)["data"]
    assert data["by_status"] == {"in_progress": 1, "expired": 1}
    expired = r.get_quests(live_ctx, status="expired")["data"]
    assert names(expired["items"]) == ["Irradiant Contender"]
    assert r.get_quests(live_ctx, status="not_started")["data"]["total"] == 0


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


def test_weekly_summary_names_activities_so_same_named_milestones_differ(live_ctx: ToolContext):
    rows = {p["name"]: p for p in r.get_weekly_priorities(live_ctx)["data"]["priorities"]}
    assert rows["The Desert Perpetual"]["activities"] == ["The Desert Perpetual: Standard"]
    assert "activities" not in rows["Weekly Clan Engrams"]


def test_raid_without_a_weekly_challenge_is_judged_by_encounters_cleared(
        live_ctx: ToolContext, bungie: FakeBungie):
    """Most raid milestones on a real profile carry no challenge, only encounter phases."""
    activity = bungie.profile["characterProgressions"]["data"][WARLOCK]["milestones"][
        "3181387331"]["activities"][0]  # Last Wish
    activity["challenges"] = []
    for cleared, expected in ((0, (False, 0)), (2, (False, 40)), (5, (True, 100))):
        for n, phase in enumerate(activity["phases"]):
            phase["complete"] = n < cleared
        live_ctx.profile_service._api.invalidate()
        rows = r.get_weekly_priorities(live_ctx, detail="full", include_completed=True)["data"]
        entry = next(p for p in rows["priorities"] if p["name"] == "Last Wish")["characters"][0]
        assert (entry["complete"], entry["percent_complete"]) == expected
        assert entry["activities"][0]["complete"] is expected[0]
        assert entry["activities"][0]["phases_complete"] == cleared


# --- triumphs ---
#
# The fixture's records reproduce the flag combinations seen on a real profile.

def all_triumphs(ctx: ToolContext) -> list[dict]:
    return r.get_triumphs(ctx, status="all", detail="full", limit=100)["data"]["items"]


def status_of(ctx: ToolContext) -> dict[str, tuple[str, int]]:
    return {t["name"]: (t["status"], t["percent_complete"]) for t in all_triumphs(ctx)}


def test_triumphs_cover_only_the_in_game_triumphs_screen(live_ctx: ToolContext):
    data = r.get_triumphs(live_ctx, status="all", limit=100)["data"]
    assert data["score"] == {"active": 18250, "legacy": 42100, "lifetime": 60350}
    assert data["categories"] == {"Lifetime": 8, "Legends": 2, "Monument of Triumph": 1}
    assert data["counts"] == {"completed": 5, "in_progress": 2, "claimable": 2,
                              "not_started": 2}
    assert data["total"] == 11 == sum(data["counts"].values())
    listed = names(data["items"])
    # Bungie keeps "records" for far more than triumphs (badges, lore, catalysts, seals'
    # bookkeeping). The profile holds 37 of them; a finished one outside the Triumphs
    # tree must not be listed or counted as claimable.
    assert "Forged in Fire" not in listed
    assert "Raids" not in listed  # the record behind the Rivensbane title


def test_triumphs_default_view_is_in_progress_closest_first(live_ctx: ToolContext):
    data = r.get_triumphs(live_ctx)["data"]
    assert [(t["name"], t["percent_complete"], t["category"]) for t in data["items"]] == [
        ("Munitions Variety Pack", 50, "Lifetime"), ("Triumphant", 15, "Lifetime")]
    # Summary lists only seals still in progress.
    assert data["seals"] == [{"name": "Star Baker", "title": "Star Baker", "complete": False,
                              "records_completed": 2, "records_total": 12}]


def test_triumph_status_follows_the_record_flags(live_ctx: ToolContext):
    status = status_of(live_ctx)
    assert status["Munitions Variety Pack"] == ("in_progress", 50)
    assert status["Sweet Spotter"] == ("not_started", 0)
    assert status["Welcome to the Party"] == ("claimable", 100)  # finished, never redeemed
    assert status["Clan Up"] == ("completed", 100)  # redeemed
    # Finished with Bungie's "reward unavailable" flag: there is nothing to claim.
    assert status["Love Your Friends"] == ("completed", 100)
    # Redeemed long ago; Bungie no longer reports objectives for it.
    assert status["Prophecy Dungeon Solo"] == ("completed", 100)


def test_tiered_triumphs_are_judged_by_their_tiers(live_ctx: ToolContext):
    status = status_of(live_ctx)
    # Every tier reached — although Bungie leaves "objective not completed" set on it.
    assert status["Path to Power"] == ("completed", 100)
    # One tier reached and redeemed; percent is progress towards the last tier (3000/20000).
    assert status["Triumphant"] == ("in_progress", 15)
    # Two tiers reached, one redeemed: a reward is waiting though the last tier is not done.
    assert status["Fallen Slayer"] == ("claimable", 60)


def test_triumph_filters(live_ctx: ToolContext):
    legends = r.get_triumphs(live_ctx, status="all", category="legends")["data"]
    assert legends["total"] == 2 and {t["category"] for t in legends["items"]} == {"Legends"}
    assert names(r.get_triumphs(live_ctx, status="claimable")["data"]["items"]) == [
        "Welcome to the Party", "Fallen Slayer"]
    assert r.get_triumphs(live_ctx, status="incomplete")["data"]["total"] == 4
    assert names(r.get_triumphs(live_ctx, status="all", query="vistas")["data"]["items"]) == [
        "Worlds: Vistas"]
    with pytest.raises(InvalidInputError):
        r.get_triumphs(live_ctx, status="finished")
    with pytest.raises(InvalidInputError) as err:
        r.get_triumphs(live_ctx, category="Raids")
    assert "Legends" in (err.value.hint or "")


def test_hidden_and_internal_triumphs_are_not_revealed(live_ctx: ToolContext):
    everything = all_triumphs(live_ctx)
    secret = [t for t in everything if t["name"] == "Secret Triumph"]
    assert len(secret) == 1 and "description" not in secret[0]
    listed = names(everything)
    assert "Prophecy Complete" not in listed  # the secret one's real name
    assert "Prophecy Dungeon Flawless" not in listed  # flagged invisible by the game


def test_character_scoped_triumph_is_listed_once_for_the_character_furthest_along(
        live_ctx: ToolContext):
    rows = [t for t in all_triumphs(live_ctx) if t["name"] == "Worlds: Vistas"]
    # In progress on the Warlock, finished on the Titan: one row, the Titan's.
    assert len(rows) == 1
    assert (rows[0]["character_id"], rows[0]["status"]) == (TITAN, "completed")


def test_seal_progress(live_ctx: ToolContext):
    seals = r.get_triumphs(live_ctx, detail="full")["data"]["seals"]
    assert {s["name"]: (s["title"], s["complete"], s["records_completed"], s["records_total"])
            for s in seals} == {"Star Baker": ("Star Baker", False, 2, 12),
                                "The Pantheon": ("Godsbane", True, 12, 12)}


def test_triumphs_fall_back_gracefully_when_the_tree_is_unknown(live_ctx: ToolContext,
                                                               bungie: FakeBungie):
    bungie.profile["profileRecords"]["data"]["recordCategoriesRootNodeHash"] = 42
    result = r.get_triumphs(live_ctx, status="all")
    data = result["data"]
    assert data["total"] == 0 and data["items"] == []
    assert data["score"]["active"] == 18250  # the rest of the answer is still there
    # ...and the empty list says why, instead of reading as "you have no triumphs".
    assert any("definitions" in w and "out of date" in w for w in result["warnings"])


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
