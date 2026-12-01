"""Planning for transfer/equip requests — the write-action guardrails.

A write is *planned* against a fresh inventory snapshot before anything is sent
to Bungie. Planning is pure (no I/O), so the same rules protect the live service
and the mock, and they are unit-tested exhaustively.

The rules encode what Destiny allows and what VaultPilot will not attempt:

- Only fully specified, instanced items are moved: an item instance id plus an
  explicit destination. Nothing is ever chosen on the caller's behalf.
- Equipped items are not moved out from under a character.
- Postmaster items are left alone (collecting them can have side effects).
- A character-to-character move goes through the vault, as in the game.
- Nothing here can destroy an item: the only operations are move and equip.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..domain import CharacterSummary, InventoryItem, ItemSnapshot
from ..envelope import ActionRefusedError, InvalidInputError, NotFoundError

EQUIPPABLE_TYPES = frozenset({
    "weapon", "armor", "ghost", "vehicle", "ship", "emblem", "subclass", "finisher",
    "seasonal_artifact", "clan_banner", "emote",
})


@dataclass(frozen=True)
class TransferStep:
    """One Bungie ``TransferItem`` call."""

    character_id: str
    to_vault: bool


def _describe(character_id: str | None, characters: list[CharacterSummary]) -> str:
    for character in characters:
        if character.character_id == character_id:
            return f"your {character.class_type.title()}"
    return "another character"


def find_item(snapshot: ItemSnapshot, item_instance_id: str) -> InventoryItem:
    if not item_instance_id:
        raise InvalidInputError("item_instance_id is required.")
    for item in snapshot.items:
        if item.item_instance_id == item_instance_id:
            return item
    raise NotFoundError(
        f"No item with instance id {item_instance_id} in the vault or on any character.",
        hint="Use search_items, get_vault or get_character_inventory to find the item's "
        "current item_instance_id.",
    )


def _require_character(character_id: str, characters: list[CharacterSummary]) -> CharacterSummary:
    for character in characters:
        if character.character_id == character_id:
            return character
    known = ", ".join(f"{c.character_id} ({c.class_type})" for c in characters) or "none"
    raise NotFoundError(
        f"No character with id {character_id} on this account.",
        hint=f"Valid character ids: {known}.",
    )


def plan_transfer(
    snapshot: ItemSnapshot,
    characters: list[CharacterSummary],
    item_instance_id: str,
    destination: str,
    character_id: str | None,
) -> tuple[InventoryItem, list[TransferStep]]:
    """Work out the TransferItem calls needed; an empty list means "already there"."""
    if destination not in ("vault", "character"):
        raise InvalidInputError("destination must be 'vault' or 'character'.")
    if destination == "character" and not character_id:
        raise InvalidInputError("character_id is required when destination is 'character'.")
    item = find_item(snapshot, item_instance_id)
    if destination == "character":
        assert character_id is not None
        _require_character(character_id, characters)

    if item.location == "postmaster":
        raise ActionRefusedError(
            f"{item.name} is at the Postmaster; VaultPilot does not pull Postmaster items.",
            hint="Collect it from the Postmaster in game, then try again.",
        )
    if destination == "vault" and item.location == "vault":
        return item, []
    if (destination == "character" and item.location == "character"
            and item.character_id == character_id):
        return item, []
    if not item.transferable:
        raise ActionRefusedError(f"{item.name} cannot be transferred between characters.")
    if item.equipped:
        raise ActionRefusedError(
            f"{item.name} is currently equipped on {_describe(item.character_id, characters)}.",
            hint="Equip a different item in that slot first (equip_item), then transfer.",
        )

    steps: list[TransferStep] = []
    if item.location == "character":
        assert item.character_id is not None
        steps.append(TransferStep(character_id=item.character_id, to_vault=True))
    if destination == "character":
        assert character_id is not None
        steps.append(TransferStep(character_id=character_id, to_vault=False))
    return item, steps


def plan_equip(
    snapshot: ItemSnapshot,
    characters: list[CharacterSummary],
    item_instance_id: str,
    character_id: str,
) -> tuple[InventoryItem, InventoryItem | None, bool]:
    """Validate an equip request.

    Returns ``(item, item_it_replaces, already_equipped)``.
    """
    if not character_id:
        raise InvalidInputError("character_id is required.")
    item = find_item(snapshot, item_instance_id)
    character = _require_character(character_id, characters)

    if item.location != "character" or item.character_id != character_id:
        where = ("in the vault" if item.location == "vault"
                 else "at the Postmaster" if item.location == "postmaster"
                 else f"on {_describe(item.character_id, characters)}")
        raise ActionRefusedError(
            f"{item.name} is {where}, not in this character's inventory.",
            hint="Move it to this character first with transfer_item, then equip it.",
        )
    if item.equipped:
        return item, None, True
    if item.item_type not in EQUIPPABLE_TYPES:
        raise ActionRefusedError(f"{item.name} ({item.item_type}) is not something that can "
                                 "be equipped.")
    if item.class_type and character.class_type != "unknown" and (
            item.class_type != character.class_type):
        raise ActionRefusedError(
            f"{item.name} is {item.class_type.title()} gear and cannot be equipped by a "
            f"{character.class_type.title()}."
        )

    replaced: InventoryItem | None = None
    for other in snapshot.items:
        if not other.equipped or other.character_id != character_id:
            continue
        same_slot = (item.bucket_hash is not None and other.bucket_hash == item.bucket_hash) or (
            item.bucket_hash is None and other.bucket == item.bucket)
        if same_slot:
            replaced = other
        elif item.unique_label and other.unique_label == item.unique_label:
            kind = "exotic weapon" if item.item_type == "weapon" else "exotic armor piece"
            raise ActionRefusedError(
                f"Only one {kind} can be equipped at a time, and {other.name} is already "
                f"equipped in {other.bucket}.",
                hint=f"Equip a non-exotic item in {other.bucket} first, then equip {item.name}.",
            )
    return item, replaced, False
