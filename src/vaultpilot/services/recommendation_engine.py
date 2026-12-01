"""Recommendation engine: conservative, deterministic, advisory-only rules.

Every recommendation carries ``why``, ``evidence``, a ``confidence`` and
``safety_notes``, and is only emitted at or above ``MIN_CONFIDENCE``. Rules read
the same domain models the tools return, so they run identically on live and
mock data. Nothing here ever performs an action.

Output must use non-destructive language (no "dismantle"/"delete"/"trash"/etc.)
per the safety guardrails in PLAN.md §12 — enforced by tests.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Protocol

from ..domain import (
    CharacterSummary,
    InventoryItem,
    ItemSnapshot,
    Milestone,
    Quest,
    Recommendation,
)
from .profile_service import ProfileService

# Words that must never appear in recommendation text (safety guardrail).
BANNED_TERMS = ("dismantle", "delete", "trash", "junk", "scrap", "purge")

MIN_CONFIDENCE = 0.6
ADVISORY_NOTE = "Advisory only — VaultPilot has not moved, equipped or changed anything."

# Gear slots that make up a character's power level (bucket hashes).
WEAPON_SLOTS = (1498876634, 2465295065, 953998645)  # kinetic, energy, power
ARMOR_SLOTS = (3448274439, 3551918588, 14239492, 20886954, 1585787867)

VAULT_FULL_RATIO = 0.85
POSTMASTER_FULL_RATIO = 0.8
DUPLICATE_THRESHOLD = 3
NEARLY_DONE_PERCENT = 75
EXPIRING_WITHIN = timedelta(hours=24)


class RecommendationEngine(Protocol):
    def get_recommendations(self, limit: int) -> list[Recommendation]: ...


def _label(character: CharacterSummary) -> str:
    return character.class_type.title()


def _best_loadout(
    items: list[InventoryItem], slots: tuple[int, ...]
) -> dict[int, InventoryItem]:
    """Highest-power item per slot, using at most one exotic across ``slots``."""
    by_slot: dict[int, list[InventoryItem]] = defaultdict(list)
    for item in items:
        if item.bucket_hash in slots and item.power is not None:
            by_slot[item.bucket_hash].append(item)

    chosen: dict[int, InventoryItem] = {}
    exotic_gain: dict[int, tuple[int, InventoryItem]] = {}
    for slot, candidates in by_slot.items():
        normal = [i for i in candidates if i.tier != "Exotic"]
        exotic = [i for i in candidates if i.tier == "Exotic"]
        best_normal = max(normal, key=lambda i: i.power or 0, default=None)
        best_exotic = max(exotic, key=lambda i: i.power or 0, default=None)
        if best_normal is not None:
            chosen[slot] = best_normal
        if best_exotic is not None:
            gain = (best_exotic.power or 0) - (best_normal.power or 0 if best_normal else 0)
            if best_normal is None or gain > 0:
                exotic_gain[slot] = (gain, best_exotic)
    if exotic_gain:
        # Spend the single exotic where it helps most; slots with no alternative win.
        slot = max(exotic_gain, key=lambda s: (s not in chosen, exotic_gain[s][0]))
        chosen[slot] = exotic_gain[slot][1]
    return chosen


class RuleBasedRecommendationEngine:
    def __init__(self, profile_service: ProfileService, *,
                 now: datetime | None = None) -> None:
        self._profile = profile_service
        self._now = now

    def get_recommendations(self, limit: int) -> list[Recommendation]:
        profile = self._profile.get_profile()
        snapshot = self._profile.get_items()
        quests = self._profile.get_quests()
        milestones = self._profile.get_milestones()
        now = self._now or datetime.now(UTC)

        recs: list[Recommendation] = []
        recs += self._power(profile.characters, snapshot)
        recs += self._objectives(profile.characters, quests, milestones, now)
        recs += self._hygiene(profile.characters, snapshot)
        recs = [r for r in recs if r.confidence >= MIN_CONFIDENCE and r.evidence]
        recs.sort(key=lambda r: r.confidence, reverse=True)
        return recs[:limit]

    # --- power_progression ---------------------------------------------------

    def _power(self, characters: list[CharacterSummary],
               snapshot: ItemSnapshot) -> list[Recommendation]:
        recs: list[Recommendation] = []
        for character in characters:
            usable = [
                i for i in snapshot.items
                if i.item_type in ("weapon", "armor") and i.location != "postmaster"
                and (i.transferable or i.character_id == character.character_id)
                and (i.item_type == "weapon" or i.class_type in (None, character.class_type))
            ]
            equipped = {
                i.bucket_hash: i for i in snapshot.items
                if i.equipped and i.character_id == character.character_id
                and i.bucket_hash in WEAPON_SLOTS + ARMOR_SLOTS and i.power is not None
            }
            if len(equipped) < len(WEAPON_SLOTS + ARMOR_SLOTS):
                continue  # not enough data to compare a full loadout
            best = {**_best_loadout(usable, WEAPON_SLOTS), **_best_loadout(usable, ARMOR_SLOTS)}
            if any(slot not in best for slot in equipped):
                continue  # no legal full loadout could be worked out

            # Every slot where the best loadout differs from what is equipped. A change
            # can be negative: moving the one exotic to a better slot costs its old slot.
            changes: list[tuple[int, InventoryItem, InventoryItem]] = []
            for slot, current in equipped.items():
                candidate = best.get(slot)
                if candidate is None or candidate.item_instance_id == current.item_instance_id:
                    continue
                changes.append(((candidate.power or 0) - (current.power or 0), candidate,
                                current))
            slots = len(equipped)
            current_avg = sum(i.power or 0 for i in equipped.values()) / slots
            best_avg = current_avg + sum(gain for gain, *_ in changes) / slots
            if best_avg <= current_avg:
                continue
            changes.sort(key=lambda c: c[0], reverse=True)

            def where(item: InventoryItem, owner: str = character.character_id) -> str:
                if item.location == "vault":
                    return "in the vault"
                return "already carried" if item.character_id == owner else "on another character"

            evidence = [
                f"{cand.bucket}: {cand.name} ({cand.power}, {where(cand)}) instead of the "
                f"equipped {cur.name} ({cur.power}): {gain:+d}"
                + ("" if gain > 0 else " — a trade-off, since only one exotic can be equipped "
                                       "per weapon/armor set")
                for gain, cand, cur in changes[:6]
            ]
            evidence.append(f"Equipped average {current_avg:.1f} -> best available "
                            f"{best_avg:.1f} across {slots} slots")
            recs.append(Recommendation(
                id=f"power-{character.character_id}",
                category="power_progression",
                title=f"Higher-power gear is available for your {_label(character)}",
                why="Equipping the highest-power item in each slot raises the character's "
                    "power level, which is what new drops are based on.",
                evidence=evidence,
                confidence=0.9,
                safety_notes=[ADVISORY_NOTE,
                              "Power only: perks and builds are not taken into account."],
            ))
        return recs

    # --- objective_priorities ------------------------------------------------

    def _objectives(self, characters: list[CharacterSummary], quests: list[Quest],
                    milestones: list[Milestone], now: datetime) -> list[Recommendation]:
        names = {c.character_id: _label(c) for c in characters}
        recs: list[Recommendation] = []

        def who(character_id: str | None) -> str:
            return names.get(character_id or "", "a character")

        ready = [q for q in quests if q.status == "complete"]
        if ready:
            recs.append(Recommendation(
                id="objectives-ready",
                category="objective_priorities",
                title=f"{len(ready)} completed pursuit(s) are waiting to be claimed",
                why="Their objectives are finished, so the rewards are available now.",
                evidence=[f"{q.name} ({who(q.character_id)})" for q in ready[:6]],
                confidence=0.9,
                safety_notes=[ADVISORY_NOTE],
            ))

        expiring: list[tuple[datetime, Quest]] = []
        for quest in quests:
            if quest.status in ("complete", "expired") or not quest.expires_at:
                continue
            try:
                expires = datetime.fromisoformat(quest.expires_at.replace("Z", "+00:00"))
            except ValueError:
                continue
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=UTC)
            if now < expires <= now + EXPIRING_WITHIN:
                expiring.append((expires, quest))
        if expiring:
            expiring.sort(key=lambda pair: pair[0])
            recs.append(Recommendation(
                id="objectives-expiring",
                category="objective_priorities",
                title=f"{len(expiring)} bounty/pursuit(s) expire within 24 hours",
                why="Unfinished bounties are lost when they expire.",
                evidence=[
                    f"{q.name} ({who(q.character_id)}): {q.percent_complete}% done, expires "
                    f"{q.expires_at}" for _, q in expiring[:6]
                ],
                confidence=0.8,
                safety_notes=[ADVISORY_NOTE],
            ))

        close = sorted(
            (q for q in quests
             if q.status == "in_progress" and q.percent_complete >= NEARLY_DONE_PERCENT),
            key=lambda q: q.percent_complete, reverse=True)
        if close:
            recs.append(Recommendation(
                id="objectives-nearly-done",
                category="objective_priorities",
                title=f"{len(close)} pursuit(s) are nearly complete",
                why="A small amount of play finishes these.",
                evidence=[f"{q.name} ({who(q.character_id)}): {q.percent_complete}%"
                          for q in close[:6]],
                confidence=0.7,
                safety_notes=[ADVISORY_NOTE],
            ))

        open_weeklies: dict[str, list[str]] = defaultdict(list)
        reset = None
        for milestone in milestones:
            if milestone.cadence in ("weekly", "daily", "special") and not milestone.complete:
                open_weeklies[milestone.name].append(who(milestone.character_id))
                reset = reset or milestone.end_date
        if open_weeklies:
            evidence = [f"{name}: open on {', '.join(sorted(set(chars)))}"
                        for name, chars in sorted(open_weeklies.items())[:8]]
            if reset:
                evidence.append(f"Resets {reset}")
            recs.append(Recommendation(
                id="objectives-weekly",
                category="objective_priorities",
                title=f"{len(open_weeklies)} weekly milestone(s) are still available",
                why="Weekly milestones reset; anything left unfinished cannot be earned later.",
                evidence=evidence,
                confidence=0.75,
                safety_notes=[ADVISORY_NOTE],
            ))
        return recs

    # --- vault_hygiene -------------------------------------------------------

    def _hygiene(self, characters: list[CharacterSummary],
                 snapshot: ItemSnapshot) -> list[Recommendation]:
        names = {c.character_id: _label(c) for c in characters}
        recs: list[Recommendation] = []

        vault = [i for i in snapshot.items if i.location == "vault"]
        capacity = snapshot.vault_capacity
        if capacity and len(vault) >= VAULT_FULL_RATIO * capacity:
            by_type = Counter(i.item_type for i in vault)
            recs.append(Recommendation(
                id="vault-space",
                category="vault_hygiene",
                title="The vault is close to full",
                why="A full vault blocks transfers and Postmaster collection.",
                evidence=[f"{len(vault)} of {capacity} slots used",
                          "Largest groups: " + ", ".join(
                              f"{count} {kind}" for kind, count in by_type.most_common(4))],
                confidence=0.85,
                safety_notes=[ADVISORY_NOTE, "Consider reviewing what is stored; nothing "
                                             "should be removed without checking it first."],
            ))

        postmaster_capacity = snapshot.postmaster_capacity or 21
        held = Counter(i.character_id for i in snapshot.items if i.location == "postmaster")
        for character_id, count in held.items():
            if count >= POSTMASTER_FULL_RATIO * postmaster_capacity:
                recs.append(Recommendation(
                    id=f"postmaster-{character_id}",
                    category="vault_hygiene",
                    title=f"Your {names.get(character_id or '', 'character')}'s Postmaster "
                          "is nearly full",
                    why="When the Postmaster is full, the oldest items are lost as new ones "
                        "arrive.",
                    evidence=[f"{count} of {postmaster_capacity} Postmaster slots used"],
                    confidence=0.9,
                    safety_notes=[ADVISORY_NOTE,
                                  "Collect Postmaster items in game; VaultPilot does not."],
                ))

        copies: dict[int, list[InventoryItem]] = defaultdict(list)
        for item in snapshot.items:
            if item.item_type in ("weapon", "armor") and item.tier in ("Legendary", "Exotic"):
                copies[item.item_hash].append(item)
        duplicates = sorted((group for group in copies.values()
                             if len(group) >= DUPLICATE_THRESHOLD),
                            key=len, reverse=True)
        if duplicates:
            evidence = []
            for group in duplicates[:6]:
                powers = [i.power for i in group if i.power is not None]
                spread = f", power {min(powers)}-{max(powers)}" if powers else ""
                evidence.append(f"{group[0].name}: {len(group)} copies{spread}")
            recs.append(Recommendation(
                id="vault-duplicates",
                category="vault_hygiene",
                title=f"{len(duplicates)} item(s) are held in three or more copies",
                why="Several copies of the same item are candidates for evaluation — some "
                    "may be redundant.",
                evidence=evidence,
                confidence=0.65,
                safety_notes=[ADVISORY_NOTE,
                              "Perks and rolls are not compared here; copies of the same "
                              "item can differ in what makes them worth keeping."],
            ))
        return recs


class MockRecommendationEngine:
    """Two fixed recommendations — used by contract tests that need stable output."""

    def get_recommendations(self, limit: int) -> list[Recommendation]:
        recs = [
            Recommendation(
                id="rec-001",
                category="vault_hygiene",
                title="Review duplicate hand cannons",
                why="You have multiple rolls with overlapping perk columns.",
                evidence=[
                    "4 items in Kinetic Weapons with the same archetype",
                    "2 have lower power and no unique perks",
                ],
                confidence=0.77,
                safety_notes=["Candidate for evaluation", "No action executed by VaultPilot"],
            ),
            Recommendation(
                id="rec-002",
                category="power_progression",
                title="Run pinnacle activities on your Warlock first",
                why="Your Warlock has the highest baseline and benefits most from early "
                    "pinnacle drops.",
                evidence=["Warlock 2010, Hunter 2008", "2 pinnacle milestones available"],
                confidence=0.81,
                safety_notes=["Prioritization suggestion only"],
            ),
        ]
        return recs[:limit]
