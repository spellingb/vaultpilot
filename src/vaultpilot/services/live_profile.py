"""The Bungie-backed implementation of ``ProfileService``.

Reads: fetch the needed ``GetProfile`` components, resolve hashes through the
manifest, and shape the result into domain models (``shaping.py``).

Writes: plan against a *fresh* inventory snapshot (``item_moves.py``), then send
only the validated ``TransferItem`` / ``EquipItem`` calls. The response echoes
what the item's state was and is now.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from .. import shaping
from ..bungie import actions
from ..bungie import profile as bp
from ..bungie.client import BungieClient
from ..bungie.manifest import Manifest
from ..domain import (
    AccountRef,
    CurrencyBalance,
    ItemSnapshot,
    Milestone,
    ProfileSummary,
    Quest,
    TriumphSnapshot,
)
from ..envelope import ActionRefusedError, VaultPilotError
from .item_moves import plan_equip, plan_transfer

logger = logging.getLogger("vaultpilot.profile")


def utc_now() -> datetime:
    return datetime.now(UTC)


class LiveProfileService:
    def __init__(self, client: BungieClient, api: bp.ProfileApi, manifest: Manifest,
                 now: Callable[[], datetime] = utc_now) -> None:
        self._client = client
        self._api = api
        self._manifest = manifest
        self._now = now  # injectable: whether a bounty has expired depends on the time

    def _defs(self) -> Manifest:
        self._manifest.ensure_ready()
        return self._manifest

    # --- reads -------------------------------------------------------------

    def whoami(self) -> AccountRef:
        """The signed-in account (one small API call; proves the token works)."""
        return shaping.shape_account(self._api.membership())

    def get_profile(self) -> ProfileSummary:
        defs = self._defs()
        raw = self._api.get_profile(bp.ACCOUNT_COMPONENTS)
        return shaping.shape_profile(raw, self._api.membership(), defs)

    def get_items(self, *, fresh: bool = False) -> ItemSnapshot:
        defs = self._defs()
        raw = self._api.get_profile(bp.INVENTORY_COMPONENTS, fresh=fresh)
        return shaping.shape_items(raw, defs)

    def get_currencies(self) -> list[CurrencyBalance]:
        defs = self._defs()
        return shaping.shape_currencies(self._api.get_profile(bp.CURRENCY_COMPONENTS), defs)

    def get_quests(self) -> list[Quest]:
        defs = self._defs()
        raw = self._api.get_profile(bp.QUEST_COMPONENTS)
        return shaping.shape_quests(raw, defs, self._now())

    def get_milestones(self) -> list[Milestone]:
        defs = self._defs()
        return shaping.shape_milestones(self._api.get_profile(bp.MILESTONE_COMPONENTS), defs)

    def get_triumphs(self) -> TriumphSnapshot:
        defs = self._defs()
        return shaping.shape_triumphs(self._api.get_profile(bp.TRIUMPH_COMPONENTS), defs)

    # --- writes (read + act) -----------------------------------------------

    def _fresh_state(self) -> tuple[ItemSnapshot, ProfileSummary]:
        """Inventory and characters as of right now — never from the cache."""
        defs = self._defs()
        raw = self._api.get_profile(bp.INVENTORY_COMPONENTS, fresh=True)
        return (shaping.shape_items(raw, defs),
                shaping.shape_profile(raw, self._api.membership(), defs))

    def transfer_item(self, item_instance_id: str, destination: str,
                      character_id: str | None) -> dict[str, Any]:
        snapshot, profile = self._fresh_state()
        item, steps = plan_transfer(snapshot, profile.characters, item_instance_id,
                                    destination, character_id)
        before = {"location": item.location, "character_id": item.character_id}
        membership_type = int(self._api.membership()["membershipType"])

        completed = 0
        try:
            for step in steps:
                actions.transfer_item(
                    self._client,
                    membership_type=membership_type,
                    character_id=step.character_id,
                    item_hash=item.item_hash,
                    item_instance_id=item_instance_id,
                    to_vault=step.to_vault,
                )
                completed += 1
        except VaultPilotError as exc:
            if completed:
                # The first hop of a character-to-character move landed; say so plainly.
                raise ActionRefusedError(
                    f"{item.name} was moved to the vault, but moving it on to the other "
                    f"character failed: {exc}",
                    hint=(exc.hint or "") + " The item is safe in the vault; retry the "
                    "transfer from there once the problem is fixed.",
                    bungie_status=exc.bungie_status,
                ) from exc
            raise
        finally:
            if steps:
                self._api.invalidate()

        if destination == "vault":
            after = {"location": "vault", "character_id": None}
        else:
            after = {"location": "character", "character_id": character_id}
        logger.info("transfer %s (%s): %s -> %s", item.name, item_instance_id, before, after)
        return {"item_instance_id": item_instance_id, "name": item.name,
                "changed": bool(steps), "before": before, "after": after}

    def equip_item(self, item_instance_id: str, character_id: str) -> dict[str, Any]:
        snapshot, profile = self._fresh_state()
        item, replaced, already = plan_equip(snapshot, profile.characters, item_instance_id,
                                             character_id)
        before = {"equipped": item.equipped, "character_id": item.character_id}
        if not already:
            try:
                actions.equip_item(
                    self._client,
                    membership_type=int(self._api.membership()["membershipType"]),
                    character_id=character_id,
                    item_instance_id=item_instance_id,
                )
            finally:
                self._api.invalidate()
        after = {"equipped": True, "character_id": character_id}
        logger.info("equip %s (%s) on %s", item.name, item_instance_id, character_id)
        result: dict[str, Any] = {"item_instance_id": item_instance_id, "name": item.name,
                                  "changed": not already, "before": before, "after": after}
        if replaced is not None:
            result["replaced"] = {"item_instance_id": replaced.item_instance_id,
                                  "name": replaced.name}
        return result
