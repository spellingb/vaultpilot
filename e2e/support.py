"""Invariant checks shared by the live tests.

Live data changes from day to day, so nothing here compares against fixed
values. Each helper asserts properties that must hold for *any* real account if
VaultPilot is reading and shaping Bungie's responses correctly.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from vaultpilot.domain import InventoryItem, ItemSnapshot

WEAPON_SLOTS = (1498876634, 2465295065, 953998645)  # kinetic, energy, power
ARMOR_SLOTS = (3448274439, 3551918588, 14239492, 20886954, 1585787867)
GEAR_SLOTS = WEAPON_SLOTS + ARMOR_SLOTS

CLASSES = {"titan", "hunter", "warlock"}
TIERS = {"Exotic", "Legendary", "Rare", "Uncommon", "Common", "Basic"}
ELEMENTS = {"Kinetic", "Arc", "Solar", "Void", "Stasis", "Strand"}
QUEST_STATUSES = {"not_started", "in_progress", "complete", "expired"}
TRIUMPH_STATUSES = {"completed", "claimable", "in_progress", "not_started"}


def assert_envelope(result: dict[str, Any]) -> dict[str, Any]:
    """Every successful tool result has the same outer shape, marked as live data."""
    assert set(result) == {"data", "meta", "warnings"}, sorted(result)
    assert result["meta"]["source"] == "live"
    assert isinstance(result["warnings"], list)
    assert not any("Mock data" in w for w in result["warnings"])
    return result


def is_timestamp(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def component_is_visible(profile: dict[str, Any], name: str) -> bool:
    """Whether Bungie included this component's data (it withholds private ones)."""
    wrapper = profile.get(name)
    return isinstance(wrapper, dict) and wrapper.get("data") is not None


def unresolved(items: list[InventoryItem]) -> list[str]:
    """Names of items that did not resolve against the definitions."""
    return [i.name for i in items if i.name.startswith("Unknown item")]


def assert_character_loadout(character_id: str, class_type: str, snapshot: ItemSnapshot) -> None:
    """A character always wears three weapons and five armor pieces; check each one."""
    equipped = [i for i in snapshot.items if i.character_id == character_id and i.equipped]
    gear = {i.bucket_hash: i for i in equipped if i.bucket_hash in GEAR_SLOTS}
    missing = [slot for slot in GEAR_SLOTS if slot not in gear]
    assert not missing, f"no equipped item found for gear slot(s) {missing}"

    for item in gear.values():
        where = f"{item.name} ({item.bucket})"
        assert not item.name.startswith("Unknown item"), where
        assert item.item_instance_id, where
        assert item.location == "character", where
        assert item.power is not None and item.power > 0, where
        assert item.gear_tier is None or 1 <= item.gear_tier <= 5, where
        assert item.tier in TIERS, where
        assert item.type_name, where
        if item.bucket_hash in WEAPON_SLOTS:
            assert item.item_type == "weapon", where
            assert item.damage_type in ELEMENTS, where
            assert item.class_type is None, where
        else:
            assert item.item_type == "armor", where
            assert item.class_type == class_type, where

    # The game rule the equip guardrail relies on: one exotic weapon, one exotic armor piece.
    for slots, label in ((WEAPON_SLOTS, "exotic_weapon"), (ARMOR_SLOTS, "exotic_armor")):
        exotics = [gear[s] for s in slots if gear[s].tier == "Exotic"]
        assert len(exotics) <= 1, [i.name for i in exotics]
        for item in exotics:
            assert item.unique_label == label, f"{item.name}: {item.unique_label!r}"
        for slot in slots:
            if gear[slot].tier != "Exotic":
                assert gear[slot].unique_label is None, gear[slot].name


def assert_weekly_priorities(data: dict[str, Any], character_ids: set[str]) -> None:
    assert data["returned"] == len(data["priorities"]) <= data["total"]
    assert set(data["characters"]) == character_ids
    for row in data["priorities"]:
        assert row["name"], row
        assert row["cadence"] in ("weekly", "daily", "special"), row
        assert row.get("ends_at") is None or is_timestamp(row["ends_at"]), row
        assert row["characters"], row
        for entry in row["characters"]:
            assert entry["character_id"] in character_ids, row["name"]
            assert isinstance(entry["complete"], bool)
            percent = entry.get("percent_complete")
            assert percent is None or 0 <= percent <= 100, row["name"]
    if any(row.get("ends_at") for row in data["priorities"]):
        assert is_timestamp(data["reset_at"])


def assert_triumphs(data: dict[str, Any]) -> None:
    for key in ("active", "legacy", "lifetime"):
        assert isinstance(data["score"][key], int) and data["score"][key] >= 0, key
    assert set(data["counts"]) <= TRIUMPH_STATUSES
    # Bungie reports a state for every record in the game, so even a new account has plenty.
    assert sum(data["counts"].values()) > 100, data["counts"]
    # Triumphs come from the in-game Triumphs screen, grouped by its sections.
    assert data["categories"] and sum(data["categories"].values()) == sum(data["counts"].values())
    assert all(row.get("category", "Other") in data["categories"] for row in data["items"])
    percents = [row["percent_complete"] for row in data["items"]]
    assert percents == sorted(percents, reverse=True)
    for row in data["items"]:
        assert row["name"], row
        assert row["status"] in TRIUMPH_STATUSES, row
        assert 0 <= row["percent_complete"] <= 100, row
        # 100% and a finished status go together, tier rewards aside.
        if row["status"] == "completed":
            assert row["percent_complete"] == 100, row
        if row["status"] in ("in_progress", "not_started"):
            assert row["percent_complete"] < 100, row
    assert data["seals"], "expected seal (title) progress"
    for seal in data["seals"]:
        assert seal["name"], seal
        assert 0 <= seal["records_completed"] <= seal["records_total"], seal
