"""Write actions: the planning guardrails, and the calls actually sent to Bungie.

The fake Bungie applies transfers/equips to its copy of the inventory, so these
tests can read back the result the way a real client would.
"""

from __future__ import annotations

import pytest

from conftest import TITAN, WARLOCK, FakeBungie, inst, platform_error
from vaultpilot.domain import CharacterSummary, InventoryItem, ItemSnapshot
from vaultpilot.envelope import ActionRefusedError, InvalidInputError, NotFoundError
from vaultpilot.services.item_moves import TransferStep, plan_equip, plan_transfer
from vaultpilot.tools import registry as r
from vaultpilot.tools.registry import ToolContext

TRANSFER = "Actions/Items/TransferItem"
EQUIP = "Actions/Items/EquipItem"

# Fixture items (see tests/fixtures/profile.json)
VAULT_GJALLARHORN = inst(1)  # exotic, in the vault
VAULT_FATEBRINGER = inst(2)
VAULT_TITAN_HELM = inst(6)
EQUIPPED_FATEBRINGER = inst(11)  # equipped on the warlock
EQUIPPED_SUNSHOT = inst(12)  # exotic, equipped on the warlock
CARRIED_BRAYTECH = inst(31)  # in the warlock's inventory
CARRIED_RISKRUNNER = inst(32)  # exotic, in the warlock's inventory
CARRIED_ENGRAM = inst(35)
POSTMASTER_FUSION = inst(37)
TITAN_SIDEARM = inst(52)


def where(ctx: ToolContext, instance_id: str) -> dict:
    """Read an item's location back through the tools (fresh from the fake)."""
    ctx.profile_service._api.invalidate()
    rows = r.search_items(ctx, limit=100, detail="full")["data"]["items"]
    return next(row for row in rows if row.get("item_instance_id") == instance_id)


# --- transfer: happy paths ---

def test_vault_to_character(live_ctx: ToolContext, bungie: FakeBungie):
    result = r.transfer_item(live_ctx, VAULT_FATEBRINGER, "character", character_id=WARLOCK)
    assert result["data"] == {
        "item_instance_id": VAULT_FATEBRINGER, "name": "Fatebringer", "changed": True,
        "before": {"location": "vault", "character_id": None},
        "after": {"location": "character", "character_id": WARLOCK},
    }
    assert any("no items were destroyed" in w for w in result["warnings"])
    assert bungie.bodies(TRANSFER) == [{
        "itemReferenceHash": 2171478765, "stackSize": 1, "transferToVault": False,
        "itemId": VAULT_FATEBRINGER, "characterId": WARLOCK, "membershipType": 3,
    }]
    row = where(live_ctx, VAULT_FATEBRINGER)
    assert (row["location"], row["character_id"]) == ("character", WARLOCK)


def test_character_to_vault(live_ctx: ToolContext, bungie: FakeBungie):
    result = r.transfer_item(live_ctx, CARRIED_BRAYTECH, "vault")
    assert result["data"]["before"] == {"location": "character", "character_id": WARLOCK}
    assert result["data"]["after"] == {"location": "vault", "character_id": None}
    assert bungie.bodies(TRANSFER)[0]["transferToVault"] is True
    assert bungie.bodies(TRANSFER)[0]["characterId"] == WARLOCK
    assert where(live_ctx, CARRIED_BRAYTECH)["location"] == "vault"


def test_character_to_character_goes_through_the_vault(live_ctx: ToolContext,
                                                       bungie: FakeBungie):
    result = r.transfer_item(live_ctx, CARRIED_BRAYTECH, "character", character_id=TITAN)
    assert result["data"]["after"] == {"location": "character", "character_id": TITAN}
    hops = [(b["transferToVault"], b["characterId"]) for b in bungie.bodies(TRANSFER)]
    assert hops == [(True, WARLOCK), (False, TITAN)]
    assert where(live_ctx, CARRIED_BRAYTECH)["character_id"] == TITAN


def test_transfer_to_where_it_already_is_does_nothing(live_ctx: ToolContext,
                                                      bungie: FakeBungie):
    result = r.transfer_item(live_ctx, VAULT_FATEBRINGER, "vault")
    assert result["data"]["changed"] is False
    assert "already at that destination" in result["warnings"][0]
    assert bungie.bodies(TRANSFER) == []


def test_writes_plan_against_a_fresh_snapshot_and_invalidate_the_cache(
        live_ctx: ToolContext, bungie: FakeBungie):
    r.get_vault(live_ctx)  # warm the cache
    before = len(bungie.calls("/Profile/"))
    r.transfer_item(live_ctx, VAULT_FATEBRINGER, "character", character_id=WARLOCK)
    assert len(bungie.calls("/Profile/")) == before + 1  # planned on fresh data
    # The next read reflects the move without waiting for the cache to expire.
    assert r.get_vault(live_ctx)["data"]["used"] == 7


# --- transfer: refusals (nothing is sent to Bungie) ---

@pytest.mark.parametrize(("instance_id", "destination", "character_id", "fragment"), [
    (EQUIPPED_FATEBRINGER, "vault", None, "currently equipped on your Warlock"),
    (POSTMASTER_FUSION, "vault", None, "at the Postmaster"),
    (CARRIED_ENGRAM, "vault", None, "cannot be transferred"),
])
def test_transfer_refusals(live_ctx: ToolContext, bungie: FakeBungie, instance_id, destination,
                           character_id, fragment):
    with pytest.raises(ActionRefusedError) as err:
        r.transfer_item(live_ctx, instance_id, destination, character_id=character_id)
    assert fragment in str(err.value)
    assert bungie.bodies(TRANSFER) == []


def test_transfer_validation(live_ctx: ToolContext, bungie: FakeBungie):
    with pytest.raises(InvalidInputError):
        r.transfer_item(live_ctx, VAULT_FATEBRINGER, "orbit")
    with pytest.raises(InvalidInputError):
        r.transfer_item(live_ctx, VAULT_FATEBRINGER, "character")
    with pytest.raises(NotFoundError) as err:
        r.transfer_item(live_ctx, "1", "vault")
    assert "search_items" in (err.value.hint or "")
    with pytest.raises(NotFoundError) as err:
        r.transfer_item(live_ctx, VAULT_FATEBRINGER, "character", character_id="999")
    assert WARLOCK in (err.value.hint or "")
    assert bungie.bodies(TRANSFER) == []


# --- transfer: Bungie says no ---

def test_bungie_refusal_is_explained(live_ctx: ToolContext, bungie: FakeBungie):
    bungie.queue(TRANSFER, platform_error(
        1642, "DestinyNoRoomInDestination",
        "There are no item slots available to transfer this item."))
    with pytest.raises(ActionRefusedError) as err:
        r.transfer_item(live_ctx, VAULT_FATEBRINGER, "character", character_id=WARLOCK)
    assert err.value.bungie_status == "DestinyNoRoomInDestination"
    assert "9 unequipped items per slot" in (err.value.hint or "")
    assert where(live_ctx, VAULT_FATEBRINGER)["location"] == "vault"  # nothing moved


def test_failed_second_hop_reports_that_the_item_is_now_in_the_vault(
        live_ctx: ToolContext, bungie: FakeBungie):
    # Fill the Titan's energy slot (9 carried items), so the vault -> Titan hop has no room.
    energy_bucket = 2465295065
    bungie.profile["characterInventories"]["data"][TITAN]["items"] += [
        {"itemHash": 717150101, "itemInstanceId": f"70000000000000000{n:02d}", "quantity": 1,
         "bucketHash": energy_bucket, "transferStatus": 0, "state": 0}
        for n in range(9)
    ]
    with pytest.raises(ActionRefusedError) as err:
        r.transfer_item(live_ctx, CARRIED_BRAYTECH, "character", character_id=TITAN)
    assert "was moved to the vault" in str(err.value)
    assert "safe in the vault" in (err.value.hint or "")
    assert err.value.bungie_status == "DestinyNoRoomInDestination"
    assert len(bungie.bodies(TRANSFER)) == 2  # hop 1 landed, hop 2 was refused
    assert where(live_ctx, CARRIED_BRAYTECH)["location"] == "vault"


# --- equip ---

def test_equip_swaps_the_slot_and_names_what_it_replaced(live_ctx: ToolContext,
                                                         bungie: FakeBungie):
    r.transfer_item(live_ctx, VAULT_FATEBRINGER, "character", character_id=WARLOCK)
    result = r.equip_item(live_ctx, VAULT_FATEBRINGER, WARLOCK)
    assert result["data"]["changed"] is True
    assert result["data"]["before"] == {"equipped": False, "character_id": WARLOCK}
    assert result["data"]["after"] == {"equipped": True, "character_id": WARLOCK}
    assert result["data"]["replaced"] == {"item_instance_id": EQUIPPED_FATEBRINGER,
                                          "name": "Fatebringer"}
    assert bungie.bodies(EQUIP) == [{"itemId": VAULT_FATEBRINGER, "characterId": WARLOCK,
                                     "membershipType": 3}]
    assert where(live_ctx, VAULT_FATEBRINGER)["equipped"] is True
    assert where(live_ctx, EQUIPPED_FATEBRINGER)["equipped"] is False
    # Undo is the same call with the replaced item — the action is reversible.
    r.equip_item(live_ctx, EQUIPPED_FATEBRINGER, WARLOCK)
    assert where(live_ctx, EQUIPPED_FATEBRINGER)["equipped"] is True


def test_equip_already_equipped_does_nothing(live_ctx: ToolContext, bungie: FakeBungie):
    result = r.equip_item(live_ctx, EQUIPPED_SUNSHOT, WARLOCK)
    assert result["data"]["changed"] is False
    assert bungie.bodies(EQUIP) == []


def test_equip_exotic_replacing_the_exotic_in_the_same_slot_is_allowed(
        live_ctx: ToolContext, bungie: FakeBungie):
    result = r.equip_item(live_ctx, CARRIED_RISKRUNNER, WARLOCK)  # energy slot holds Sunshot
    assert result["data"]["replaced"]["name"] == "Sunshot"
    assert len(bungie.bodies(EQUIP)) == 1


@pytest.mark.parametrize(("instance_id", "character_id", "fragment"), [
    (VAULT_FATEBRINGER, WARLOCK, "in the vault"),
    (TITAN_SIDEARM, WARLOCK, "on your Titan"),
    (POSTMASTER_FUSION, WARLOCK, "at the Postmaster"),
    (CARRIED_ENGRAM, WARLOCK, "not something that can be equipped"),
])
def test_equip_refusals(live_ctx: ToolContext, bungie: FakeBungie, instance_id, character_id,
                        fragment):
    with pytest.raises(ActionRefusedError) as err:
        r.equip_item(live_ctx, instance_id, character_id)
    assert fragment in str(err.value)
    assert bungie.bodies(EQUIP) == []


def test_second_exotic_weapon_is_refused_before_calling_bungie(live_ctx: ToolContext,
                                                               bungie: FakeBungie):
    r.transfer_item(live_ctx, VAULT_GJALLARHORN, "character", character_id=WARLOCK)
    with pytest.raises(ActionRefusedError) as err:
        r.equip_item(live_ctx, VAULT_GJALLARHORN, WARLOCK)  # Sunshot is equipped in energy
    assert "Only one exotic weapon" in str(err.value)
    assert "Sunshot" in str(err.value)
    assert "Energy Weapons" in (err.value.hint or "")
    assert bungie.bodies(EQUIP) == []


def test_wrong_class_armor_is_refused(live_ctx: ToolContext, bungie: FakeBungie):
    r.transfer_item(live_ctx, VAULT_TITAN_HELM, "character", character_id=WARLOCK)
    with pytest.raises(ActionRefusedError) as err:
        r.equip_item(live_ctx, VAULT_TITAN_HELM, WARLOCK)
    assert "Titan gear and cannot be equipped by a Warlock" in str(err.value)
    assert bungie.bodies(EQUIP) == []


def test_equip_while_in_an_activity_is_explained(live_ctx: ToolContext, bungie: FakeBungie):
    bungie.queue(EQUIP, platform_error(1663, "DestinyCannotPerformActionAtThisLocation",
                                       "Cannot perform action at this location."))
    with pytest.raises(ActionRefusedError) as err:
        r.equip_item(live_ctx, CARRIED_BRAYTECH, WARLOCK)
    assert "orbit" in (err.value.hint or "")


def test_equip_validation(live_ctx: ToolContext):
    with pytest.raises(InvalidInputError):
        r.equip_item(live_ctx, CARRIED_BRAYTECH, "")
    with pytest.raises(NotFoundError):
        r.equip_item(live_ctx, CARRIED_BRAYTECH, "999")
    with pytest.raises(NotFoundError):
        r.equip_item(live_ctx, "1", WARLOCK)


# --- planner unit tests (pure, no services) ---

def _snapshot(*items: InventoryItem) -> ItemSnapshot:
    return ItemSnapshot(items=list(items), retrieved_at="now")


CHARACTERS = [CharacterSummary(character_id="A", class_type="hunter", light_level=1),
              CharacterSummary(character_id="B", class_type="titan", light_level=1)]


def _gear(instance_id: str, **extra) -> InventoryItem:
    base = dict(item_instance_id=instance_id, item_hash=1, name=f"Item {instance_id}",
                bucket="Kinetic Weapons", bucket_hash=1498876634, quantity=1, power=10,
                location="vault", item_type="weapon")
    return InventoryItem(**{**base, **extra})


def test_plan_transfer_steps():
    in_vault = _gear("v")
    on_a = _gear("a", location="character", character_id="A")
    snapshot = _snapshot(in_vault, on_a)
    assert plan_transfer(snapshot, CHARACTERS, "v", "character", "A")[1] == [
        TransferStep("A", to_vault=False)]
    assert plan_transfer(snapshot, CHARACTERS, "a", "vault", None)[1] == [
        TransferStep("A", to_vault=True)]
    assert plan_transfer(snapshot, CHARACTERS, "a", "character", "B")[1] == [
        TransferStep("A", to_vault=True), TransferStep("B", to_vault=False)]
    assert plan_transfer(snapshot, CHARACTERS, "a", "character", "A")[1] == []


def test_stacks_without_an_instance_id_cannot_be_addressed():
    """Only instanced items can be moved; a stack has no id a caller could pass."""
    stack = _gear("x", item_instance_id=None, quantity=50)
    with pytest.raises(InvalidInputError):
        plan_transfer(_snapshot(stack), CHARACTERS, "", "vault", None)
    with pytest.raises(NotFoundError):
        plan_transfer(_snapshot(stack), CHARACTERS, "x", "vault", None)


def test_plan_equip_matches_slots_by_name_when_hashes_are_missing():
    worn = _gear("w", bucket_hash=None, location="character", character_id="A", equipped=True)
    spare = _gear("s", bucket_hash=None, location="character", character_id="A")
    item, replaced, already = plan_equip(_snapshot(worn, spare), CHARACTERS, "s", "A")
    assert (item.item_instance_id, replaced.item_instance_id, already) == ("s", "w", False)
