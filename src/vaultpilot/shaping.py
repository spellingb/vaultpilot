"""Raw Bungie JSON -> compact domain models.

Everything here is a pure function of (a ``GetProfile`` response, definitions),
so it is tested against fixtures with no network. Bungie's payloads are large,
sparse and hash-keyed; these functions resolve hashes to names through the
manifest and keep only what an assistant needs to reason about an account.

Missing or unknown data is surfaced explicitly (e.g. ``"Unknown item #123"``)
rather than silently dropped, and nothing here mutates its inputs.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any, Protocol

from .bungie import manifest as mf
from .domain import (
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
from .envelope import AuthError, UpstreamError

# --- Bungie enums / well-known hashes ---------------------------------------

MEMBERSHIP_TYPES = {1: "xbox", 2: "playstation", 3: "steam", 5: "stadia", 6: "epic", 254: "bungie"}
CLASS_TYPES = {0: "titan", 1: "hunter", 2: "warlock"}
ITEM_TYPES = {
    1: "currency", 2: "armor", 3: "weapon", 7: "message", 8: "engram", 9: "consumable",
    10: "material", 11: "mission_reward", 12: "quest", 13: "quest", 14: "emblem", 15: "quest",
    16: "subclass", 17: "clan_banner", 18: "aura", 19: "mod", 21: "ship", 22: "vehicle",
    23: "emote", 24: "ghost", 25: "package", 26: "bounty", 27: "wrapper",
    28: "seasonal_artifact", 29: "finisher", 30: "pattern",
}
MILESTONE_CADENCE = {1: "one_time", 2: "one_time", 3: "weekly", 4: "daily", 5: "special"}

BUCKET_VAULT = 138197802  # "General" — the account vault
BUCKET_POSTMASTER = 215593132  # "Lost Items"
BUCKET_QUESTS = 1345459588
BUCKET_CONSUMABLES = 1469714392

# DestinyItemComponent.state (ItemState flags)
# Bit 8 is named "Crafted" by Bungie but is also set on weapons that were only *enhanced*.
STATE_LOCKED, STATE_TRACKED, STATE_MASTERWORK, STATE_CRAFTED_OR_ENHANCED = 1, 2, 4, 8
# A primary stat is a power level only for weapons (Attack) and armor (Defense). Sparrows
# report Speed there, subclasses an ability stat, the artifact its power bonus.
POWER_STATS = frozenset({1480404414, 3897883278})
# DestinyItemComponent.transferStatus (TransferStatuses flags)
TRANSFER_NOT_TRANSFERRABLE = 2
# DestinyRecordComponent.state (DestinyRecordState flags)
RECORD_REDEEMED, RECORD_REWARD_UNAVAILABLE, RECORD_OBJECTIVE_NOT_COMPLETED = 1, 2, 4
RECORD_OBSCURED, RECORD_INVISIBLE = 8, 16

# Human names for the GetProfile components we ask for, used in error messages.
COMPONENT_NAMES = {
    "profile": "Profiles (100)",
    "profileInventory": "ProfileInventories (102)",
    "profileCurrencies": "ProfileCurrencies (103)",
    "characters": "Characters (200)",
    "characterInventories": "CharacterInventories (201)",
    "characterProgressions": "CharacterProgressions (202)",
    "characterEquipment": "CharacterEquipment (205)",
    "profileRecords": "Records (900)",
}

SCOPE_HINT = (
    "Bungie withheld this data, which means the sign-in lacks the inventory permission. On "
    "https://www.bungie.net/en/Application enable 'Read your Destiny 2 information (Vault, "
    "Inventory, and Vendors)', save, then re-run `vaultpilot-authorize`."
)


class Definitions(Protocol):
    """The slice of ``bungie.manifest.Manifest`` that shaping needs."""

    def get(self, table: str, hash_: int | str | None) -> dict[str, Any] | None: ...
    def get_many(self, table: str, hashes: Iterable[int | str]) -> dict[int, dict[str, Any]]: ...
    def all(self, table: str) -> dict[int, dict[str, Any]]: ...
    def name(self, table: str, hash_: int | str | None,
             default: str | None = None) -> str | None: ...


# --- small helpers ----------------------------------------------------------


def component(profile: dict[str, Any], name: str, *, required: bool = True) -> Any:
    """The ``data`` of a GetProfile component.

    Bungie returns ``{"privacy": 2}`` with no ``data`` when the caller may not
    see a component, and ``{"disabled": true}`` while a component is switched
    off server-side. Both are reported rather than treated as empty.
    """
    wrapper = profile.get(name)
    if isinstance(wrapper, dict) and wrapper.get("data") is not None:
        return wrapper["data"]
    if not required:
        return None
    label = COMPONENT_NAMES.get(name, name)
    if isinstance(wrapper, dict) and wrapper.get("disabled"):
        raise UpstreamError(f"Bungie has temporarily disabled the {label} component.",
                            hint="This is on Bungie's side; try again later.")
    raise AuthError(f"Bungie did not return the {label} component for this account.",
                    hint=SCOPE_HINT)


def _display(definition: dict[str, Any] | None, key: str = "name") -> str | None:
    if not definition:
        return None
    return (definition.get("displayProperties") or {}).get(key) or None


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def minted_at(profile: dict[str, Any]) -> str:
    """When Bungie produced this profile snapshot (falls back to now)."""
    stamp = profile.get("responseMintedTimestamp")
    if isinstance(stamp, str) and stamp:
        return stamp
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _objective(raw: dict[str, Any], defs: dict[int, dict[str, Any]]) -> ObjectiveProgress:
    definition = defs.get(_to_int(raw.get("objectiveHash"))) or {}
    target = _to_int(raw.get("completionValue"), _to_int(definition.get("completionValue"), 1))
    return ObjectiveProgress(
        description=definition.get("progressDescription") or "Progress",
        progress=_to_int(raw.get("progress")),
        completion_value=target,
        complete=bool(raw.get("complete")),
    )


def _percent(objectives: list[ObjectiveProgress]) -> int:
    """Average completion across objectives, 0-100.

    100 is reserved for "every objective is complete": 199 of 200 reads as 99,
    never as a rounded-up 100 that would contradict an unfinished status.
    """
    if not objectives:
        return 0
    if all(obj.complete for obj in objectives):
        return 100
    total = 0.0
    for obj in objectives:
        if obj.complete:
            total += 1.0
        elif obj.completion_value > 0:
            total += max(0.0, min(obj.progress / obj.completion_value, 1.0))
    return min(99, int(round(100 * total / len(objectives))))


def _objective_hashes(groups: Iterable[Iterable[dict[str, Any]]]) -> set[int]:
    return {_to_int(o.get("objectiveHash")) for group in groups for o in group}


# --- account & characters ---------------------------------------------------


def shape_account(membership: dict[str, Any]) -> AccountRef:
    name = membership.get("bungieGlobalDisplayName")
    code = membership.get("bungieGlobalDisplayNameCode")
    if name and code is not None:
        display = f"{name}#{_to_int(code):04d}"
    else:
        display = (membership.get("displayName") or membership.get("LastSeenDisplayName")
                   or "Unknown Guardian")
    return AccountRef(
        membership_type=MEMBERSHIP_TYPES.get(_to_int(membership.get("membershipType")),
                                             "unknown"),  # type: ignore[arg-type]
        membership_id=str(membership.get("membershipId") or ""),
        display_name=display,
    )


def shape_profile(profile: dict[str, Any], membership: dict[str, Any],
                  defs: Definitions) -> ProfileSummary:
    characters_raw: dict[str, dict[str, Any]] = component(profile, "characters")
    info = component(profile, "profile", required=False) or {}

    characters: list[CharacterSummary] = []
    for character_id, raw in characters_raw.items():
        title_def = defs.get(mf.RECORD, raw.get("titleRecordHash")) if raw.get(
            "titleRecordHash") else None
        titles = ((title_def or {}).get("titleInfo") or {}).get("titlesByGender") or {}
        characters.append(CharacterSummary(
            character_id=str(raw.get("characterId") or character_id),
            class_type=CLASS_TYPES.get(_to_int(raw.get("classType"), 3),
                                       "unknown"),  # type: ignore[arg-type]
            light_level=_to_int(raw.get("light")),
            race=defs.name(mf.RACE, raw.get("raceHash")),
            title=next(iter(titles.values()), None),
            last_played=raw.get("dateLastPlayed"),
            hours_played=_to_int(raw.get("minutesPlayedTotal")) // 60,
        ))
    # Most recently played first: that is the character people mean by "my character".
    characters.sort(key=lambda c: c.last_played or "", reverse=True)

    season_hash = info.get("currentSeasonHash")
    return ProfileSummary(
        account=shape_account(membership),
        characters=characters,
        retrieved_at=minted_at(profile),
        last_played=info.get("dateLastPlayed"),
        guardian_rank=info.get("currentGuardianRank"),
        season=defs.name(mf.SEASON, season_hash) if season_hash else None,
    )


# --- inventory --------------------------------------------------------------


def shape_items(profile: dict[str, Any], defs: Definitions) -> ItemSnapshot:
    """Vault + every character's carried, equipped and postmaster items."""
    vault_raw = component(profile, "profileInventory").get("items") or []
    inventories = component(profile, "characterInventories")
    equipment = component(profile, "characterEquipment")
    instances = ((profile.get("itemComponents") or {}).get("instances") or {}).get("data") or {}

    entries: list[tuple[dict[str, Any], str, str | None, bool]] = []
    for raw in vault_raw:
        if _to_int(raw.get("bucketHash")) == BUCKET_VAULT:
            entries.append((raw, "vault", None, False))
    for character_id, inventory in inventories.items():
        for raw in inventory.get("items") or []:
            bucket = _to_int(raw.get("bucketHash"))
            if bucket == BUCKET_QUESTS:
                continue  # quests/bounties are reported by shape_quests
            location = "postmaster" if bucket == BUCKET_POSTMASTER else "character"
            entries.append((raw, location, str(character_id), False))
    for character_id, equipped in equipment.items():
        for raw in equipped.get("items") or []:
            entries.append((raw, "character", str(character_id), True))

    item_defs = defs.get_many(mf.ITEM, {_to_int(raw.get("itemHash")) for raw, *_ in entries})
    buckets = defs.all(mf.BUCKET)
    damage_names = {
        _to_int(d.get("enumValue")): _display(d) for d in defs.all(mf.DAMAGE_TYPE).values()
    }

    items: list[InventoryItem] = []
    for raw, location, character_id, equipped_flag in entries:
        item_hash = _to_int(raw.get("itemHash"))
        definition = item_defs.get(item_hash) or {}
        inventory_block = definition.get("inventory") or {}
        instance_id = raw.get("itemInstanceId")
        instance = instances.get(str(instance_id)) or {} if instance_id else {}
        primary = instance.get("primaryStat") or {}
        home_bucket = _to_int(inventory_block.get("bucketTypeHash")) or _to_int(
            raw.get("bucketHash"))
        bucket_name = (_display(buckets.get(home_bucket))
                       or _display(buckets.get(_to_int(raw.get("bucketHash")))) or "Unknown")
        damage = _to_int(instance.get("damageType")) or _to_int(
            definition.get("defaultDamageType"))
        state = _to_int(raw.get("state"))
        class_type = CLASS_TYPES.get(_to_int(definition.get("classType"), 3))
        transferable = (
            location != "postmaster"
            and not definition.get("nonTransferrable", False)
            and not _to_int(raw.get("transferStatus")) & TRANSFER_NOT_TRANSFERRABLE
        )
        items.append(InventoryItem(
            item_instance_id=str(instance_id) if instance_id else None,
            item_hash=item_hash,
            name=_display(definition) or f"Unknown item #{item_hash}",
            bucket=bucket_name,
            bucket_hash=home_bucket or None,
            quantity=_to_int(raw.get("quantity"), 1),
            power=_to_int(primary.get("value"))
            if _to_int(primary.get("statHash")) in POWER_STATS else None,
            location=location,  # type: ignore[arg-type]
            character_id=character_id,
            equipped=equipped_flag,
            item_type=ITEM_TYPES.get(_to_int(definition.get("itemType")), "other"),
            type_name=definition.get("itemTypeDisplayName") or None,
            tier=inventory_block.get("tierTypeName") or None,
            damage_type=damage_names.get(damage) if damage else None,
            class_type=class_type,  # type: ignore[arg-type]
            locked=bool(state & STATE_LOCKED),
            masterwork=bool(state & STATE_MASTERWORK),
            crafted_or_enhanced=bool(state & STATE_CRAFTED_OR_ENHANCED),
            gear_tier=_to_int(instance.get("gearTier")) or None,
            transferable=transferable,
            unique_label=(definition.get("equippingBlock") or {}).get("uniqueLabel") or None,
        ))

    return ItemSnapshot(
        items=items,
        vault_capacity=(buckets.get(BUCKET_VAULT) or {}).get("itemCount"),
        postmaster_capacity=(buckets.get(BUCKET_POSTMASTER) or {}).get("itemCount"),
        retrieved_at=minted_at(profile),
    )


def shape_currencies(profile: dict[str, Any], defs: Definitions) -> list[CurrencyBalance]:
    """Wallet currencies, plus stackable materials held in the consumables inventory."""
    wallet = component(profile, "profileCurrencies").get("items") or []
    stacks = [
        raw for raw in (component(profile, "profileInventory", required=False) or {}).get(
            "items") or []
        if _to_int(raw.get("bucketHash")) == BUCKET_CONSUMABLES
    ]
    item_defs = defs.get_many(mf.ITEM, {_to_int(r.get("itemHash")) for r in [*wallet, *stacks]})

    def name_of(item_hash: int) -> str:
        return _display(item_defs.get(item_hash)) or f"Unknown item #{item_hash}"

    balances = [
        CurrencyBalance(name=name_of(_to_int(raw.get("itemHash"))),
                        quantity=_to_int(raw.get("quantity")),
                        item_hash=_to_int(raw.get("itemHash")), kind="currency")
        for raw in wallet
    ]
    totals: dict[int, int] = {}
    for raw in stacks:  # the same material can sit in several stacks
        item_hash = _to_int(raw.get("itemHash"))
        totals[item_hash] = totals.get(item_hash, 0) + _to_int(raw.get("quantity"))
    materials = [
        CurrencyBalance(name=name_of(item_hash), quantity=quantity, item_hash=item_hash,
                        kind="material")
        for item_hash, quantity in totals.items()
    ]
    materials.sort(key=lambda m: m.name)
    return balances + materials


# --- quests & bounties ------------------------------------------------------


def shape_quests(profile: dict[str, Any], defs: Definitions, now: datetime) -> list[Quest]:
    """``now`` decides whether an unfinished bounty has expired. It is an argument, not read
    from the system clock here, so the same profile always shapes to the same result."""
    inventories = component(profile, "characterInventories")
    instanced = ((profile.get("itemComponents") or {}).get("objectives") or {}).get("data") or {}
    uninstanced = profile.get("characterUninstancedItemComponents") or {}
    progressions = component(profile, "characterProgressions", required=False) or {}

    def objectives_for(character_id: str, raw: dict[str, Any]) -> list[dict[str, Any]]:
        instance_id = raw.get("itemInstanceId")
        if instance_id and str(instance_id) in instanced:
            return instanced[str(instance_id)].get("objectives") or []
        item_hash = str(raw.get("itemHash"))
        per_character = ((uninstanced.get(character_id) or {}).get("objectives") or {}).get(
            "data") or {}
        if item_hash in per_character:
            return per_character[item_hash].get("objectives") or []
        legacy = (progressions.get(character_id) or {}).get("uninstancedItemObjectives") or {}
        return legacy.get(item_hash) or []

    pending: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
    for character_id, inventory in inventories.items():
        for raw in inventory.get("items") or []:
            if _to_int(raw.get("bucketHash")) == BUCKET_QUESTS:
                pending.append((str(character_id), raw, objectives_for(str(character_id), raw)))

    item_defs = defs.get_many(mf.ITEM, {_to_int(raw.get("itemHash")) for _, raw, _ in pending})
    objective_defs = defs.get_many(mf.OBJECTIVE, _objective_hashes(o for *_, o in pending))

    quests: list[Quest] = []
    for character_id, raw, raw_objectives in pending:
        item_hash = _to_int(raw.get("itemHash"))
        definition = item_defs.get(item_hash) or {}
        item_type = ITEM_TYPES.get(_to_int(definition.get("itemType")), "other")
        kind = item_type if item_type in ("quest", "bounty") else "other"
        objectives = [_objective(o, objective_defs) for o in raw_objectives
                      if o.get("visible", True)]
        percent = _percent(objectives)
        done = bool(objectives) and all(o.complete for o in objectives)
        expires = _parse_time(raw.get("expirationDate"))
        if done:
            status = "complete"
        elif expires is not None and expires <= now:
            status = "expired"
        elif any(o.progress > 0 or o.complete for o in objectives):
            status = "in_progress"
        else:
            status = "not_started"
        name = _display(definition) or f"Unknown item #{item_hash}"
        quest_line = (definition.get("setData") or {}).get("questLineName") or None
        instance_id = raw.get("itemInstanceId")
        quests.append(Quest(
            id=str(instance_id) if instance_id else f"{character_id}:{item_hash}",
            item_hash=item_hash,
            name=name,
            kind=kind,  # type: ignore[arg-type]
            status=status,  # type: ignore[arg-type]
            percent_complete=100 if done else percent,
            character_id=character_id,
            type_name=definition.get("itemTypeDisplayName") or None,
            description=_display(definition, "description"),
            quest_line=quest_line if quest_line != name else None,
            tracked=bool(_to_int(raw.get("state")) & STATE_TRACKED),
            expires_at=raw.get("expirationDate") or None,
            objectives=objectives,
        ))
    return quests


# --- milestones -------------------------------------------------------------


def shape_milestones(profile: dict[str, Any], defs: Definitions) -> list[Milestone]:
    progressions = component(profile, "characterProgressions")
    milestone_defs = defs.all(mf.MILESTONE)

    activity_hashes: set[int] = set()
    objective_groups: list[list[dict[str, Any]]] = []
    reward_item_hashes: set[int] = set()
    for progression in progressions.values():
        for raw in (progression.get("milestones") or {}).values():
            for activity in raw.get("activities") or []:
                activity_hashes.add(_to_int(activity.get("activityHash")))
                objective_groups.append(
                    [c.get("objective") or {} for c in activity.get("challenges") or []])
            for quest in raw.get("availableQuests") or []:
                objective_groups.append((quest.get("status") or {}).get("stepObjectives") or [])
    for definition in milestone_defs.values():
        for category in (definition.get("rewards") or {}).values():
            for entry in (category.get("rewardEntries") or {}).values():
                reward_item_hashes.update(
                    _to_int(i.get("itemHash")) for i in entry.get("items") or [])
    activity_defs = defs.get_many(mf.ACTIVITY, activity_hashes)
    objective_defs = defs.get_many(mf.OBJECTIVE, _objective_hashes(objective_groups))
    reward_defs = defs.get_many(mf.ITEM, reward_item_hashes - {0})

    milestones: list[Milestone] = []
    for character_id, progression in progressions.items():
        for key, raw in (progression.get("milestones") or {}).items():
            milestone_hash = _to_int(raw.get("milestoneHash"), _to_int(key))
            definition = milestone_defs.get(milestone_hash) or {}
            quest_defs = definition.get("quests") or {}

            activities: list[MilestoneActivity] = []
            parts: list[float] = []  # completion, 0-1, of each activity/quest that reports one
            for activity in raw.get("activities") or []:
                activity_def = activity_defs.get(_to_int(activity.get("activityHash"))) or {}
                challenges = [_objective(c.get("objective") or {}, objective_defs)
                              for c in activity.get("challenges") or []]
                phases = activity.get("phases") or []
                cleared = sum(1 for p in phases if p.get("complete"))
                done: bool | None
                if challenges:
                    done = all(c.complete for c in challenges)
                    parts.append(1.0 if done else _percent(challenges) / 100)
                elif phases:
                    # No weekly challenge: the encounters cleared this week are the progress.
                    done = cleared == len(phases)
                    parts.append(cleared / len(phases))
                else:
                    done = None
                activities.append(MilestoneActivity(
                    name=(_display(activity_def)
                          or (activity_def.get("originalDisplayProperties") or {}).get("name")
                          or "Activity"),
                    complete=done,
                    challenges=challenges,
                    phases_complete=cleared if phases else None,
                    phases_total=len(phases) if phases else None,
                ))

            quests = raw.get("availableQuests") or []
            quest_names: list[str] = []
            for quest in quests:
                quest_def = quest_defs.get(str(quest.get("questItemHash"))) or {}
                quest_name = _display(quest_def)
                if quest_name:
                    quest_names.append(quest_name)
                status = quest.get("status") or {}
                steps = [_objective(o, objective_defs) for o in status.get("stepObjectives") or []]
                parts.append(1.0 if status.get("completed") else _percent(steps) / 100)

            reward_names: list[str] = []
            reward_entries: list[dict[str, Any]] = []
            for reward in raw.get("rewards") or []:
                category = (definition.get("rewards") or {}).get(
                    str(reward.get("rewardCategoryHash"))) or {}
                for entry in reward.get("entries") or []:
                    reward_entries.append(entry)
                    entry_def = (category.get("rewardEntries") or {}).get(
                        str(entry.get("rewardEntryHash"))) or {}
                    label = _display(entry_def) or next(
                        (_display(reward_defs.get(_to_int(i.get("itemHash"))))
                         for i in entry_def.get("items") or []), None)
                    if label and label not in reward_names:
                        reward_names.append(label)

            percent: int | None
            if parts:
                complete = all(part >= 1.0 for part in parts)
                percent = 100 if complete else min(99, int(round(100 * sum(parts) / len(parts))))
            elif reward_entries:
                complete = all(e.get("earned") for e in reward_entries)
                percent = 100 if complete else None
            else:  # nothing in the payload says either way
                complete, percent = False, None

            name = (_display(definition) or next(iter(quest_names), None)
                    or next((a.name for a in activities if a.name != "Activity"), None)
                    or f"Milestone #{milestone_hash}")
            milestones.append(Milestone(
                milestone_hash=milestone_hash,
                name=name,
                description=_display(definition, "description"),
                cadence=MILESTONE_CADENCE.get(_to_int(definition.get("milestoneType")),
                                              "unknown"),  # type: ignore[arg-type]
                character_id=str(character_id),
                complete=bool(complete),
                percent_complete=percent,
                start_date=raw.get("startDate") or None,
                end_date=raw.get("endDate") or None,
                activities=activities,
                rewards=reward_names,
            ))
    return milestones


# --- triumphs ---------------------------------------------------------------
#
# Bungie tracks a "record" for far more than the Triumphs screen shows: lore pages,
# medals, weapon patterns, catalysts, legacy and seasonal bookkeeping. Only the records
# reachable from the profile's Triumphs root are triumphs as the player knows them, so
# that tree (not the raw record list) defines what is reported and counted.


def _record_objectives(raw: dict[str, Any]) -> list[dict[str, Any]]:
    """A record's objectives; interval ("tiered") records report tiers instead."""
    return raw.get("intervalObjectives") or raw.get("objectives") or []


def _record_finished(raw: dict[str, Any]) -> bool:
    """Whether a record is done.

    A tiered record is done when every tier is — Bungie leaves the
    ObjectiveNotCompleted flag set on some fully finished ones, so the tiers decide.
    Any other record is done once redeemed, or once its objectives are complete.
    """
    tiers = raw.get("intervalObjectives") or []
    if tiers:
        return all(tier.get("complete") for tier in tiers)
    state = _to_int(raw.get("state"))
    return bool(state & RECORD_REDEEMED) or not state & RECORD_OBJECTIVE_NOT_COMPLETED


def _record_percent(raw: dict[str, Any]) -> int:
    if _record_finished(raw):
        return 100
    tiers = raw.get("intervalObjectives") or []
    if tiers:  # progress towards the final tier
        target = _to_int(tiers[-1].get("completionValue"))
        if target <= 0:
            return 0
        return min(99, int(round(100 * _to_int(tiers[-1].get("progress")) / target)))
    objectives = raw.get("objectives") or []
    if not objectives:
        return 0
    total = 0.0
    for objective in objectives:
        target = _to_int(objective.get("completionValue"))
        if objective.get("complete"):
            total += 1.0
        elif target > 0:
            total += max(0.0, min(_to_int(objective.get("progress")) / target, 1.0))
    return min(99, int(round(100 * total / len(objectives))))


def _record_status(raw: dict[str, Any]) -> str:
    state = _to_int(raw.get("state"))
    started = any(_to_int(o.get("progress")) > 0 or o.get("complete")
                  for o in _record_objectives(raw))
    tiers = raw.get("intervalObjectives") or []
    if tiers:
        reached = sum(1 for tier in tiers if tier.get("complete"))
        if _to_int(raw.get("intervalsRedeemedCount")) < reached:
            return "claimable"  # a finished tier's reward has not been collected
        if reached == len(tiers):
            return "completed"
        return "in_progress" if started else "not_started"
    if state & RECORD_REDEEMED:
        return "completed"
    if not state & RECORD_OBJECTIVE_NOT_COMPLETED:
        # Finished but never claimed; with no reward on offer there is nothing to claim.
        return "completed" if state & RECORD_REWARD_UNAVAILABLE else "claimable"
    return "in_progress" if started else "not_started"


def _triumph_categories(defs: Definitions, root_hash: Any) -> dict[int, str]:
    """Every record on the in-game Triumphs screen -> the top-level category it sits under."""
    root = defs.get(mf.PRESENTATION_NODE, root_hash) if root_hash else None
    if not root:
        return {}
    children = root.get("children") or {}
    categories: dict[int, str] = {
        _to_int(r.get("recordHash")): _display(root) or "Triumphs"
        for r in children.get("records") or []}
    # Walk the tree one level at a time; None marks a node that is itself a category.
    level: dict[int, str | None] = {
        _to_int(n.get("presentationNodeHash")): None
        for n in children.get("presentationNodes") or []}
    seen: set[int] = set()
    while level:
        nodes = defs.get_many(mf.PRESENTATION_NODE, level)
        following: dict[int, str | None] = {}
        for node_hash, inherited in level.items():
            node = nodes.get(node_hash)
            if node is None or node_hash in seen:
                continue
            seen.add(node_hash)
            category = inherited or _display(node) or "Other"
            below = node.get("children") or {}
            for record in below.get("records") or []:
                categories.setdefault(_to_int(record.get("recordHash")), category)
            for child in below.get("presentationNodes") or []:
                following.setdefault(_to_int(child.get("presentationNodeHash")), category)
        level = following
    return categories


def shape_triumphs(profile: dict[str, Any], defs: Definitions) -> TriumphSnapshot:
    profile_records = component(profile, "profileRecords")
    character_records = component(profile, "characterRecords", required=False) or {}
    account_wide: dict[str, dict[str, Any]] = profile_records.get("records") or {}
    per_character: dict[str, dict[str, dict[str, Any]]] = {
        str(cid): data.get("records") or {} for cid, data in character_records.items()}

    def state_of(record_hash: int) -> tuple[str | None, dict[str, Any]] | None:
        """A record's state. Character-scoped records exist once per character; the one
        furthest along is the one worth reporting."""
        key = str(record_hash)
        if key in account_wide:
            return None, account_wide[key]
        candidates = [(cid, records[key]) for cid, records in per_character.items()
                      if key in records]
        if not candidates:
            return None
        return max(candidates,
                   key=lambda c: (_record_finished(c[1]), _record_percent(c[1])))

    def finished(record_hash: int) -> bool:
        found = state_of(record_hash)
        return found is not None and _record_finished(found[1])

    categories = _triumph_categories(defs, profile_records.get("recordCategoriesRootNodeHash"))
    located = {h: found for h in categories if (found := state_of(h)) is not None}
    record_defs = defs.get_many(mf.RECORD, located)
    objective_defs = defs.get_many(
        mf.OBJECTIVE, _objective_hashes(_record_objectives(raw) for _, raw in located.values()))

    triumphs: list[Triumph] = []
    for record_hash, (character_id, raw) in located.items():
        definition = record_defs.get(record_hash)
        state = _to_int(raw.get("state"))
        if not definition or state & RECORD_INVISIBLE:
            continue
        done = _record_finished(raw)
        hidden = bool(state & RECORD_OBSCURED) and not done
        name = "Secret Triumph" if hidden else _display(definition)
        if not name:
            continue
        titles = (definition.get("titleInfo") or {}).get("titlesByGender") or {}
        triumphs.append(Triumph(
            record_hash=record_hash,
            name=name,
            description=None if hidden else _display(definition, "description"),
            status=_record_status(raw),  # type: ignore[arg-type]
            percent_complete=_record_percent(raw),
            score=_to_int((definition.get("completionInfo") or {}).get("ScoreValue")),
            title=next(iter(titles.values()), None),
            category=categories[record_hash],
            character_id=character_id,
            objectives=[_objective(o, objective_defs) for o in _record_objectives(raw)],
        ))

    seals: list[SealProgress] = []
    root = defs.get(mf.PRESENTATION_NODE, profile_records.get("recordSealsRootNodeHash"))
    seal_hashes = [_to_int(n.get("presentationNodeHash"))
                   for n in ((root or {}).get("children") or {}).get("presentationNodes") or []]
    seal_defs = defs.get_many(mf.PRESENTATION_NODE, seal_hashes)
    completion_defs = defs.get_many(
        mf.RECORD, {_to_int(d.get("completionRecordHash")) for d in seal_defs.values()
                    if d.get("completionRecordHash")})
    for seal_hash in seal_hashes:
        seal = seal_defs.get(seal_hash)
        if not seal or not _display(seal):
            continue
        children = [_to_int(r.get("recordHash"))
                    for r in (seal.get("children") or {}).get("records") or []]
        completion_hash = _to_int(seal.get("completionRecordHash"))
        titles = ((completion_defs.get(completion_hash) or {}).get("titleInfo") or {}).get(
            "titlesByGender") or {}
        completed = sum(1 for h in children if finished(h))
        seals.append(SealProgress(
            name=_display(seal) or "Seal",
            title=next(iter(titles.values()), None),
            complete=finished(completion_hash)
            or (bool(children) and completed == len(children)),
            records_completed=completed,
            records_total=len(children),
        ))

    return TriumphSnapshot(
        active_score=profile_records.get("activeScore"),
        legacy_score=profile_records.get("legacyScore"),
        lifetime_score=profile_records.get("lifetimeScore"),
        triumphs=triumphs,
        seals=seals,
        retrieved_at=minted_at(profile),
    )
