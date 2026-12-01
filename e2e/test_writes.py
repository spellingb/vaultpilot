"""Live: one real transfer, there and back. Opt-in twice over.

Runs only when signed in **and** ``VAULTPILOT_E2E_ALLOW_WRITES=1``. It moves a single
spare weapon from the vault to a character and straight back, verifying each step
by re-reading the inventory from Bungie. Nothing is equipped and nothing can be
lost: a transfer is the mildest write the API has.

If the return trip fails, the test says exactly which item is where.
"""

from __future__ import annotations

import time
from collections import Counter

import pytest

from support import WEAPON_SLOTS
from vaultpilot.domain import InventoryItem
from vaultpilot.tools import registry as r
from vaultpilot.tools.registry import ToolContext

SLOT_CAPACITY = 9  # unequipped items a character can carry per slot


def _locate(ctx: ToolContext, instance_id: str) -> InventoryItem:
    snapshot = ctx.profile_service.get_items(fresh=True)
    return next(i for i in snapshot.items if i.item_instance_id == instance_id)


def _wait_until(ctx: ToolContext, instance_id: str, location: str,
                character_id: str | None) -> InventoryItem:
    """Bungie's profile read can trail a write by a moment; allow it a few seconds."""
    item = _locate(ctx, instance_id)
    for _ in range(5):
        if (item.location, item.character_id) == (location, character_id):
            break
        time.sleep(2)
        item = _locate(ctx, instance_id)
    return item


def test_transfer_round_trip(signed_in: ToolContext, writes_allowed: None):
    snapshot = signed_in.profile_service.get_items(fresh=True)
    character = signed_in.profile_service.get_profile().characters[0]  # most recently played
    carried = Counter(i.bucket_hash for i in snapshot.items
                      if i.character_id == character.character_id
                      and i.location == "character" and not i.equipped)

    # The least valuable thing to borrow: the lowest-power non-exotic vault weapon whose
    # slot has room on the character.
    candidates = sorted(
        (i for i in snapshot.items
         if i.location == "vault" and i.item_type == "weapon" and i.transferable
         and i.tier != "Exotic" and i.item_instance_id and i.bucket_hash in WEAPON_SLOTS
         and carried[i.bucket_hash] < SLOT_CAPACITY),
        key=lambda i: i.power or 0)
    if not candidates:
        pytest.skip("no spare vault weapon with a free slot on the character to move")
    item = candidates[0]
    instance_id = item.item_instance_id
    assert instance_id is not None

    out = r.transfer_item(signed_in, instance_id, "character",
                          character_id=character.character_id)
    try:
        assert out["data"]["changed"] is True
        assert out["data"]["before"] == {"location": "vault", "character_id": None}
        moved = _wait_until(signed_in, instance_id, "character", character.character_id)
        assert (moved.location, moved.character_id, moved.equipped) == (
            "character", character.character_id, False)
    finally:
        back = r.transfer_item(signed_in, instance_id, "vault")
    assert back["data"]["after"] == {"location": "vault", "character_id": None}
    restored = _wait_until(signed_in, instance_id, "vault", None)
    assert restored.location == "vault", (
        f"{item.name} ({instance_id}) was moved to your {character.class_type} and the "
        "return trip could not be confirmed — check the character's inventory")

    # Asking again is a no-op, not a second move.
    again = r.transfer_item(signed_in, instance_id, "vault")
    assert again["data"]["changed"] is False
