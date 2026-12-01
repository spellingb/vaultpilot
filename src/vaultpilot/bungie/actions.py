"""Item write operations: ``TransferItem`` and ``EquipItem``.

These are the only two mutating Bungie endpoints VaultPilot calls. Both are
reversible (an item moved can be moved back; an item equipped can be swapped
back) and neither can destroy anything. There is deliberately no wrapper here
for anything that deletes, dismantles or spends items.

Bungie enforces the game's own rules and reports violations as error statuses;
``explain_refusal`` turns the common ones into plain guidance.
"""

from __future__ import annotations

from ..envelope import ActionRefusedError, VaultPilotError
from .client import BungieClient

TRANSFER_PATH = "/Destiny2/Actions/Items/TransferItem/"
EQUIP_PATH = "/Destiny2/Actions/Items/EquipItem/"

# Bungie ErrorStatus -> what it means for the player.
_REFUSALS = {
    "DestinyNoRoomInDestination":
        "There is no free slot at the destination. Each character holds 9 unequipped items "
        "per slot; move something out first.",
    "DestinyItemNotFound":
        "Bungie could not find that item where it was expected — it may have moved. Re-read "
        "the inventory and try again.",
    "DestinyItemUniqueEquipRestricted":
        "Only one exotic weapon and one exotic armor piece can be equipped at a time. Swap "
        "the other exotic out first.",
    "DestinyCannotPerformActionAtThisLocation":
        "Gear can only be changed from orbit, a social space, or while offline — not in the "
        "middle of an activity.",
    "DestinyCharacterNotInTower":
        "Gear can only be changed from orbit, a social space, or while offline — not in the "
        "middle of an activity.",
    "DestinyItemNotTransferrable": "This item cannot be transferred.",
    "DestinyItemActionForbidden": "Destiny does not allow that action on this item.",
    "DestinyCannotPerformActionOnEquippedItem":
        "The item is currently equipped. Equip something else in that slot first.",
    "DestinyItemUnequippable": "This item cannot be equipped by that character.",
    "DestinyUniquenessViolation":
        "The destination already holds an item that can only exist once there.",
    "DestinyCharacterNotFound": "That character does not exist on this account.",
}


def explain_refusal(exc: VaultPilotError) -> VaultPilotError:
    """Re-express a Bungie game-rule refusal as an ``ActionRefusedError`` with guidance."""
    explanation = _REFUSALS.get(exc.bungie_status or "")
    if explanation is None:
        return exc
    return ActionRefusedError(str(exc), hint=explanation, bungie_status=exc.bungie_status)


def transfer_item(
    client: BungieClient,
    *,
    membership_type: int,
    character_id: str,
    item_hash: int,
    item_instance_id: str,
    to_vault: bool,
    stack_size: int = 1,
) -> None:
    """Move one item between ``character_id`` and the vault.

    ``to_vault=True`` moves character -> vault; ``False`` moves vault -> character.
    Character-to-character moves are two calls via the vault.
    """
    try:
        client.post(TRANSFER_PATH, json={
            "itemReferenceHash": item_hash,
            "stackSize": stack_size,
            "transferToVault": to_vault,
            "itemId": item_instance_id,
            "characterId": character_id,
            "membershipType": membership_type,
        })
    except VaultPilotError as exc:
        raise explain_refusal(exc) from exc


def equip_item(
    client: BungieClient,
    *,
    membership_type: int,
    character_id: str,
    item_instance_id: str,
) -> None:
    """Equip an item that is already in ``character_id``'s inventory."""
    try:
        client.post(EQUIP_PATH, json={
            "itemId": item_instance_id,
            "characterId": character_id,
            "membershipType": membership_type,
        })
    except VaultPilotError as exc:
        raise explain_refusal(exc) from exc
