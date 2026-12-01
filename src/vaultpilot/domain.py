"""Shared domain models for the assistant-facing tool surface.

These are deliberately compact and decoupled from raw Bungie response shapes.
``shaping.py`` maps Bungie JSON onto them for the live services; the mock
services populate them directly. Tools only ever see these models, so the same
filtering, paging, and recommendation logic runs on live and mock data.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

MembershipType = Literal["xbox", "playstation", "steam", "epic", "stadia", "bungie", "unknown"]
ClassType = Literal["titan", "hunter", "warlock", "unknown"]
ItemLocation = Literal["vault", "character", "postmaster"]
RecommendationCategory = Literal["vault_hygiene", "power_progression", "objective_priorities"]

# The vocabulary of ``InventoryItem.item_type`` (and of the tools' item_type filter).
ITEM_KINDS = frozenset({
    "weapon", "armor", "ghost", "vehicle", "ship", "emblem", "subclass", "engram",
    "consumable", "material", "mod", "currency", "quest", "bounty", "finisher", "emote",
    "seasonal_artifact", "clan_banner", "aura", "package", "pattern", "wrapper", "message",
    "mission_reward", "other",
})


class AccountRef(BaseModel):
    membership_type: MembershipType
    membership_id: str
    display_name: str


class CharacterSummary(BaseModel):
    character_id: str
    class_type: ClassType
    light_level: int
    race: str | None = None
    title: str | None = None
    last_played: str | None = None
    hours_played: int | None = None


class ProfileSummary(BaseModel):
    account: AccountRef
    characters: list[CharacterSummary]
    retrieved_at: str
    last_played: str | None = None
    guardian_rank: int | None = None
    season: str | None = None


class InventoryItem(BaseModel):
    """One inventory slot: a piece of gear, or a stack of something."""

    item_instance_id: str | None
    item_hash: int
    name: str
    bucket: str  # the slot this item belongs in, e.g. "Kinetic Weapons"
    bucket_hash: int | None = None
    quantity: int
    power: int | None
    location: ItemLocation
    character_id: str | None = None
    equipped: bool = False
    # Classification (resolved from the manifest).
    item_type: str = "other"  # weapon | armor | ghost | vehicle | ship | ...
    type_name: str | None = None  # "Rocket Launcher", "Gauntlets"
    tier: str | None = None  # "Exotic", "Legendary", ...
    damage_type: str | None = None
    class_type: ClassType | None = None  # class restriction (armor), None if any class
    # Instance state.
    locked: bool = False
    masterwork: bool = False
    crafted_or_enhanced: bool = False  # Bungie uses one flag for crafted and enhanced weapons
    gear_tier: int | None = None  # 1-5 on tiered gear; absent on older items
    transferable: bool = True
    # Equipping more than one item sharing a label is not allowed (exotics).
    unique_label: str | None = None


class ItemSnapshot(BaseModel):
    """Everything the account holds right now (quests excluded — see ``Quest``)."""

    items: list[InventoryItem]
    vault_capacity: int | None = None
    postmaster_capacity: int | None = None
    retrieved_at: str


class CurrencyBalance(BaseModel):
    name: str
    quantity: int
    item_hash: int | None = None
    kind: Literal["currency", "material"] = "currency"


class ObjectiveProgress(BaseModel):
    description: str
    progress: int
    completion_value: int
    complete: bool


class Quest(BaseModel):
    id: str  # item instance id when there is one, otherwise "<characterId>:<itemHash>"
    item_hash: int
    name: str
    kind: Literal["quest", "bounty", "other"]
    status: Literal["not_started", "in_progress", "complete", "expired"]
    percent_complete: int
    character_id: str | None = None
    type_name: str | None = None
    description: str | None = None
    quest_line: str | None = None
    tracked: bool = False
    expires_at: str | None = None
    objectives: list[ObjectiveProgress] = Field(default_factory=list)


class MilestoneActivity(BaseModel):
    name: str
    complete: bool | None = None  # None when Bungie reports nothing to judge it by
    challenges: list[ObjectiveProgress] = Field(default_factory=list)
    phases_complete: int | None = None
    phases_total: int | None = None


class Milestone(BaseModel):
    milestone_hash: int
    name: str
    description: str | None = None
    cadence: Literal["weekly", "daily", "special", "one_time", "unknown"] = "unknown"
    character_id: str
    complete: bool
    percent_complete: int | None = None
    start_date: str | None = None
    end_date: str | None = None
    activities: list[MilestoneActivity] = Field(default_factory=list)
    rewards: list[str] = Field(default_factory=list)


class Triumph(BaseModel):
    record_hash: int
    name: str
    description: str | None = None
    status: Literal["completed", "claimable", "in_progress", "not_started"]
    percent_complete: int
    score: int = 0
    title: str | None = None  # the title this record grants, if it is a seal's record
    category: str | None = None  # top-level section of the in-game Triumphs screen
    character_id: str | None = None  # set for character-scoped records
    objectives: list[ObjectiveProgress] = Field(default_factory=list)


class SealProgress(BaseModel):
    name: str
    title: str | None = None
    complete: bool
    records_completed: int
    records_total: int


class TriumphSnapshot(BaseModel):
    active_score: int | None = None
    legacy_score: int | None = None
    lifetime_score: int | None = None
    triumphs: list[Triumph]
    seals: list[SealProgress] = Field(default_factory=list)
    retrieved_at: str


class Recommendation(BaseModel):
    id: str
    category: RecommendationCategory
    title: str
    why: str
    evidence: list[str]
    confidence: float
    safety_notes: list[str]
