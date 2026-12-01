"""Profile/inventory service protocol + a stateful mock.

The protocol is what the tool layer depends on; ``live_profile.py`` implements
it against Bungie. The mock here holds a small in-memory account and supports
the write operations (transfer/equip) through the same planning rules as the
live service, so the whole read + act surface can be exercised end to end
without credentials. Mock mode is opt-in (``VAULTPILOT_MODE=mock``).
"""

from __future__ import annotations

from typing import Any, Protocol

from ..domain import (
    AccountRef,
    CharacterSummary,
    CurrencyBalance,
    InventoryItem,
    ItemSnapshot,
    Milestone,
    MilestoneActivity,
    ObjectiveProgress,
    ProfileSummary,
    Quest,
    SealProgress,
    Triumph,
    TriumphSnapshot,
)
from .item_moves import plan_equip, plan_transfer

_RETRIEVED_AT = "2026-06-25T00:00:00Z"  # fixed in mock for deterministic tests

_WARLOCK = "2305843009991000001"
_HUNTER = "2305843009991000002"

# Real bucket hashes, so mock items behave like live ones in slot comparisons.
_KINETIC, _ENERGY, _POWER = 1498876634, 2465295065, 953998645
_HELMET, _CHEST = 3448274439, 14239492


class ProfileService(Protocol):
    # --- reads ---
    def get_profile(self) -> ProfileSummary: ...
    def get_items(self, *, fresh: bool = False) -> ItemSnapshot: ...
    def get_currencies(self) -> list[CurrencyBalance]: ...
    def get_quests(self) -> list[Quest]: ...
    def get_milestones(self) -> list[Milestone]: ...
    def get_triumphs(self) -> TriumphSnapshot: ...
    # --- writes (read + act) ---
    def transfer_item(self, item_instance_id: str, destination: str,
                      character_id: str | None) -> dict[str, Any]: ...
    def equip_item(self, item_instance_id: str, character_id: str) -> dict[str, Any]: ...


def _mock_profile() -> ProfileSummary:
    return ProfileSummary(
        account=AccountRef(
            membership_type="steam",
            membership_id="4611686018469271295",
            display_name="MockGuardian",
        ),
        characters=[
            CharacterSummary(character_id=_WARLOCK, class_type="warlock", light_level=2010,
                             race="Awoken", hours_played=412,
                             last_played="2026-06-24T21:10:00Z"),
            CharacterSummary(character_id=_HUNTER, class_type="hunter", light_level=2008,
                             race="Human", hours_played=96,
                             last_played="2026-06-20T18:02:00Z"),
        ],
        retrieved_at=_RETRIEVED_AT,
        last_played="2026-06-24T21:10:00Z",
        guardian_rank=7,
        season="Mock Season",
    )


def _weapon(instance_id: str, item_hash: int, name: str, bucket: str, bucket_hash: int,
            power: int, type_name: str, **extra: Any) -> InventoryItem:
    return InventoryItem(
        item_instance_id=instance_id, item_hash=item_hash, name=name, bucket=bucket,
        bucket_hash=bucket_hash, quantity=1, power=power, item_type="weapon",
        type_name=type_name, tier=extra.pop("tier", "Legendary"), **extra,
    )


def _armor(instance_id: str, item_hash: int, name: str, bucket: str, bucket_hash: int,
           power: int, class_type: str, **extra: Any) -> InventoryItem:
    return InventoryItem(
        item_instance_id=instance_id, item_hash=item_hash, name=name, bucket=bucket,
        bucket_hash=bucket_hash, quantity=1, power=power, item_type="armor",
        type_name=bucket, tier=extra.pop("tier", "Legendary"), class_type=class_type, **extra,
    )


def _mock_items() -> list[InventoryItem]:
    return [
        # --- vault ---
        _weapon("1001", 123, "Mock Hand Cannon", "Kinetic Weapons", _KINETIC, 2009,
                "Hand Cannon", location="vault", damage_type="Kinetic"),
        _weapon("1004", 123, "Mock Hand Cannon", "Kinetic Weapons", _KINETIC, 1998,
                "Hand Cannon", location="vault", damage_type="Kinetic"),
        _weapon("1005", 123, "Mock Hand Cannon", "Kinetic Weapons", _KINETIC, 1990,
                "Hand Cannon", location="vault", damage_type="Kinetic"),
        _weapon("1006", 126, "Mock Exotic Launcher", "Power Weapons", _POWER, 2012,
                "Rocket Launcher", location="vault", tier="Exotic", damage_type="Solar",
                unique_label="exotic_weapon"),
        _armor("1007", 127, "Mock Warlock Hood", "Helmet", _HELMET, 2011, "warlock",
               location="vault"),
        # --- warlock ---
        _armor("1002", 124, "Mock Chest Armor", "Chest Armor", _CHEST, 2005, "warlock",
               location="character", character_id=_WARLOCK),
        _armor("1008", 128, "Mock Robes", "Chest Armor", _CHEST, 2010, "warlock",
               location="character", character_id=_WARLOCK, equipped=True),
        _weapon("1009", 129, "Mock Auto Rifle", "Kinetic Weapons", _KINETIC, 2003,
                "Auto Rifle", location="character", character_id=_WARLOCK, equipped=True,
                damage_type="Kinetic"),
        _weapon("1010", 130, "Mock Exotic Fusion", "Energy Weapons", _ENERGY, 2010,
                "Fusion Rifle", location="character", character_id=_WARLOCK, equipped=True,
                tier="Exotic", damage_type="Arc", unique_label="exotic_weapon"),
        _weapon("1011", 131, "Mock Sword", "Power Weapons", _POWER, 2001, "Sword",
                location="character", character_id=_WARLOCK, damage_type="Void"),
        InventoryItem(item_instance_id="1012", item_hash=132, name="Mock Engram",
                      bucket="Engrams", quantity=1, power=None, location="postmaster",
                      character_id=_WARLOCK, item_type="engram", transferable=False),
        # --- hunter ---
        _weapon("1003", 125, "Mock Pulse Rifle", "Energy Weapons", _ENERGY, 2007,
                "Pulse Rifle", location="character", character_id=_HUNTER,
                damage_type="Arc"),
    ]


def _mock_quests() -> list[Quest]:
    return [
        Quest(id="q1", item_hash=501, name="Complete Vanguard Ops", kind="quest",
              status="in_progress", percent_complete=80, character_id=_WARLOCK,
              type_name="Quest Step", description="Complete Vanguard Ops playlist activities.",
              tracked=True,
              objectives=[ObjectiveProgress(description="Activities completed", progress=4,
                                            completion_value=5, complete=False)]),
        Quest(id="b1", item_hash=502, name="Defeat combatants with Arc", kind="bounty",
              status="not_started", percent_complete=0, character_id=_WARLOCK,
              type_name="Daily Bounty", expires_at="2026-06-25T17:00:00Z",
              objectives=[ObjectiveProgress(description="Arc final blows", progress=0,
                                            completion_value=25, complete=False)]),
        Quest(id="b2", item_hash=503, name="Crucible Victories", kind="bounty",
              status="complete", percent_complete=100, character_id=_HUNTER,
              type_name="Weekly Bounty",
              objectives=[ObjectiveProgress(description="Matches won", progress=3,
                                            completion_value=3, complete=True)]),
    ]


def _mock_milestones() -> list[Milestone]:
    def raid(character_id: str, done: bool) -> Milestone:
        return Milestone(
            milestone_hash=9001, name="Mock Raid", description="Complete the weekly raid.",
            cadence="weekly", character_id=character_id, complete=done,
            percent_complete=100 if done else 0,
            start_date="2026-06-23T17:00:00Z", end_date="2026-06-30T17:00:00Z",
            activities=[MilestoneActivity(
                name="Mock Raid: Standard", complete=done,
                challenges=[ObjectiveProgress(description="Raid completed",
                                              progress=1 if done else 0, completion_value=1,
                                              complete=done)],
                phases_complete=4 if done else 1, phases_total=4)],
            rewards=["Pinnacle Gear"],
        )

    return [
        raid(_WARLOCK, False),
        raid(_HUNTER, True),
        Milestone(milestone_hash=9002, name="Mock Campaign Intro", cadence="one_time",
                  character_id=_HUNTER, complete=False, percent_complete=None),
    ]


def _mock_triumphs() -> TriumphSnapshot:
    def record(record_hash: int, name: str, status: str, progress: int, target: int,
               score: int = 10, **extra: Any) -> Triumph:
        done = status in ("completed", "claimable")
        return Triumph(
            record_hash=record_hash, name=name, status=status,  # type: ignore[arg-type]
            percent_complete=100 if done else int(100 * progress / target), score=score,
            objectives=[ObjectiveProgress(description="Progress", progress=progress,
                                          completion_value=target, complete=done)],
            category=extra.pop("category", "Lifetime"),
            **extra,
        )

    return TriumphSnapshot(
        active_score=18250, legacy_score=42100, lifetime_score=60350,
        triumphs=[
            record(7001, "Mock Raid Master", "in_progress", 9, 10,
                   description="Complete 10 raid encounters."),
            record(7002, "Mock Sharpshooter", "in_progress", 120, 500,
                   description="Land 500 precision final blows.", category="Legends"),
            record(7003, "Mock Collector", "claimable", 50, 50),
            record(7004, "Mock Veteran", "completed", 1, 1, score=25, title="Veteran"),
            record(7005, "Mock Explorer", "not_started", 0, 30),
        ],
        seals=[SealProgress(name="Mock Seal", title="Veteran", complete=False,
                            records_completed=7, records_total=10)],
        retrieved_at=_RETRIEVED_AT,
    )


class MockProfileService:
    def __init__(self) -> None:
        self._items = _mock_items()

    # --- reads ---
    def get_profile(self) -> ProfileSummary:
        return _mock_profile()

    def get_items(self, *, fresh: bool = False) -> ItemSnapshot:
        return ItemSnapshot(items=[i.model_copy() for i in self._items], vault_capacity=1300,
                            postmaster_capacity=21, retrieved_at=_RETRIEVED_AT)

    def get_currencies(self) -> list[CurrencyBalance]:
        return [
            CurrencyBalance(name="Glimmer", quantity=250000, item_hash=3159615086),
            CurrencyBalance(name="Bright Dust", quantity=4120, item_hash=2817410917),
            CurrencyBalance(name="Enhancement Core", quantity=312, item_hash=3853748946,
                            kind="material"),
        ]

    def get_quests(self) -> list[Quest]:
        return _mock_quests()

    def get_milestones(self) -> list[Milestone]:
        return _mock_milestones()

    def get_triumphs(self) -> TriumphSnapshot:
        return _mock_triumphs()

    # --- writes (read + act) ---
    def _stored(self, item_instance_id: str) -> InventoryItem:
        return next(i for i in self._items if i.item_instance_id == item_instance_id)

    def transfer_item(self, item_instance_id: str, destination: str,
                      character_id: str | None) -> dict[str, Any]:
        planned, steps = plan_transfer(self.get_items(), self.get_profile().characters,
                                       item_instance_id, destination, character_id)
        item = self._stored(item_instance_id)
        before = {"location": item.location, "character_id": item.character_id}
        if steps:
            if destination == "vault":
                item.location, item.character_id = "vault", None
            else:
                item.location, item.character_id = "character", character_id
        after = {"location": item.location, "character_id": item.character_id}
        return {"item_instance_id": planned.item_instance_id, "name": planned.name,
                "changed": bool(steps), "before": before, "after": after}

    def equip_item(self, item_instance_id: str, character_id: str) -> dict[str, Any]:
        planned, replaced, already = plan_equip(self.get_items(), self.get_profile().characters,
                                                item_instance_id, character_id)
        item = self._stored(item_instance_id)
        before = {"equipped": item.equipped, "character_id": item.character_id}
        if not already:
            if replaced is not None and replaced.item_instance_id:
                self._stored(replaced.item_instance_id).equipped = False
            item.equipped = True
        after = {"equipped": item.equipped, "character_id": item.character_id}
        result: dict[str, Any] = {"item_instance_id": planned.item_instance_id,
                                  "name": planned.name, "changed": not already,
                                  "before": before, "after": after}
        if replaced is not None:
            result["replaced"] = {"item_instance_id": replaced.item_instance_id,
                                  "name": replaced.name}
        return result
