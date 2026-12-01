"""The rule-based recommendation engine: what it suggests, and what it must not."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from conftest import NOW, WARLOCK, FakeBungie
from vaultpilot.domain import (
    AccountRef,
    CharacterSummary,
    InventoryItem,
    ItemSnapshot,
    Milestone,
    ProfileSummary,
    Quest,
    TriumphSnapshot,
)
from vaultpilot.services.recommendation_engine import (
    ARMOR_SLOTS,
    BANNED_TERMS,
    MIN_CONFIDENCE,
    WEAPON_SLOTS,
    RuleBasedRecommendationEngine,
)
from vaultpilot.tools import registry as r
from vaultpilot.tools.registry import ToolContext

HUNTER = "H"
KINETIC, ENERGY, POWER = WEAPON_SLOTS


class StubProfile:
    """A ProfileService holding exactly the data a test gives it."""

    def __init__(self, items=(), quests=(), milestones=(), vault_capacity=1300,
                 characters=None):
        self.items, self.quests, self.milestones = list(items), list(quests), list(milestones)
        self.vault_capacity = vault_capacity
        self.characters = characters or [
            CharacterSummary(character_id=HUNTER, class_type="hunter", light_level=100)]

    def get_profile(self) -> ProfileSummary:
        return ProfileSummary(
            account=AccountRef(membership_type="steam", membership_id="1", display_name="T"),
            characters=self.characters, retrieved_at="now")

    def get_items(self, *, fresh: bool = False) -> ItemSnapshot:
        return ItemSnapshot(items=self.items, vault_capacity=self.vault_capacity,
                            postmaster_capacity=21, retrieved_at="now")

    def get_quests(self):
        return self.quests

    def get_milestones(self):
        return self.milestones

    def get_triumphs(self):
        return TriumphSnapshot(triumphs=[], retrieved_at="now")


def gear(n: int, slot: int, power: int, *, kind: str = "weapon", tier: str = "Legendary",
         equipped: bool = False, location: str = "character", owner: str | None = HUNTER,
         **extra) -> InventoryItem:
    if location == "vault":
        owner = None
    return InventoryItem(
        item_instance_id=str(n), item_hash=extra.pop("item_hash", n), name=f"Item {n}",
        bucket=f"slot-{slot}", bucket_hash=slot, quantity=1, power=power, location=location,
        character_id=owner, equipped=equipped, item_type=kind, tier=tier, **extra)


def full_loadout(power: int = 100, *, exotic_slot: int | None = None) -> list[InventoryItem]:
    """Eight equipped items, one per power slot, all at ``power``."""
    items = []
    for n, slot in enumerate(WEAPON_SLOTS + ARMOR_SLOTS, start=1):
        kind = "weapon" if slot in WEAPON_SLOTS else "armor"
        exotic = slot == exotic_slot
        items.append(gear(n, slot, power, kind=kind, equipped=True,
                          tier="Exotic" if exotic else "Legendary",
                          unique_label="exotic_weapon" if exotic else None,
                          class_type="hunter" if kind == "armor" else None))
    return items


def recs(profile: StubProfile, now: datetime = NOW):
    return RuleBasedRecommendationEngine(profile, now=now).get_recommendations(25)


def by_id(profile: StubProfile, rec_id: str, now: datetime = NOW):
    return next((x for x in recs(profile, now) if x.id == rec_id), None)


# --- power ---

def test_power_upgrade_from_the_vault_is_suggested_with_evidence():
    items = full_loadout(100) + [gear(50, KINETIC, 110, location="vault")]
    rec = by_id(StubProfile(items), f"power-{HUNTER}")
    assert rec is not None and rec.category == "power_progression"
    assert rec.evidence[0].endswith(
        "Item 50 (110, in the vault) instead of the equipped Item 1 (100): +10")
    assert "100.0 -> best available 101.2" in rec.evidence[-1]
    assert rec.confidence >= MIN_CONFIDENCE


def test_no_power_suggestion_when_already_wearing_the_best():
    items = full_loadout(100) + [gear(50, KINETIC, 90, location="vault")]
    assert by_id(StubProfile(items), f"power-{HUNTER}") is None


def test_other_classes_armor_is_not_suggested():
    helmet = ARMOR_SLOTS[0]
    items = full_loadout(100) + [gear(50, helmet, 150, kind="armor", location="vault",
                                      class_type="titan")]
    assert by_id(StubProfile(items), f"power-{HUNTER}") is None


def test_only_one_exotic_is_ever_assumed():
    # Two stronger exotics for different weapon slots: only the better one may be counted.
    items = full_loadout(100) + [
        gear(50, KINETIC, 120, tier="Exotic", location="vault", unique_label="exotic_weapon"),
        gear(51, ENERGY, 110, tier="Exotic", location="vault", unique_label="exotic_weapon"),
    ]
    rec = by_id(StubProfile(items), f"power-{HUNTER}")
    assert len(rec.evidence) == 2  # one change + the average line
    assert "Item 50 (120" in rec.evidence[0]
    assert "100.0 -> best available 102.5" in rec.evidence[-1]


def test_moving_the_exotic_slot_reports_the_trade_off_honestly():
    # Wearing an exotic in the energy slot; a much better exotic exists for the power slot.
    items = full_loadout(100, exotic_slot=ENERGY)
    items[1].power = 105  # the worn exotic
    items += [gear(50, POWER, 130, tier="Exotic", location="vault",
                   unique_label="exotic_weapon"),
              gear(51, ENERGY, 101)]  # best non-exotic energy weapon, already carried
    rec = by_id(StubProfile(items), f"power-{HUNTER}")
    joined = " | ".join(rec.evidence)
    assert "Item 50 (130, in the vault) instead of the equipped Item 3 (100): +30" in joined
    assert "Item 51 (101, already carried) instead of the equipped Item 2 (105): -4" in joined
    assert "trade-off" in joined
    # Net gain is (+30 - 4) / 8 slots.
    assert "100.6 -> best available 103.9" in rec.evidence[-1]


def test_incomplete_loadout_data_yields_no_power_claim():
    items = full_loadout(100)[:5] + [gear(50, KINETIC, 150, location="vault")]
    assert by_id(StubProfile(items), f"power-{HUNTER}") is None


def test_postmaster_items_are_not_counted_as_equippable():
    items = full_loadout(100) + [gear(50, KINETIC, 150, location="postmaster",
                                      transferable=False)]
    assert by_id(StubProfile(items), f"power-{HUNTER}") is None


# --- objectives ---

def quest(name: str, status: str, percent: int, **extra) -> Quest:
    return Quest(id=name, item_hash=1, name=name, kind=extra.pop("kind", "quest"),
                 status=status, percent_complete=percent, character_id=HUNTER, **extra)


def test_objective_rules():
    profile = StubProfile(quests=[
        quest("Done", "complete", 100),
        quest("Almost", "in_progress", 90),
        quest("Barely", "in_progress", 10),
        quest("Soon", "in_progress", 20, kind="bounty", expires_at="2026-12-01T20:00:00Z"),
        quest("Later", "in_progress", 20, kind="bounty", expires_at="2026-12-09T20:00:00Z"),
        quest("Gone", "expired", 0, kind="bounty", expires_at="2026-11-30T20:00:00Z"),
    ])
    assert by_id(profile, "objectives-ready").evidence == ["Done (Hunter)"]
    assert by_id(profile, "objectives-nearly-done").evidence == ["Almost (Hunter): 90%"]
    expiring = by_id(profile, "objectives-expiring").evidence
    assert len(expiring) == 1 and expiring[0].startswith("Soon (Hunter): 20% done")


def test_weekly_milestone_rule_ignores_finished_and_one_time_milestones():
    def milestone(name: str, cadence: str, complete: bool) -> Milestone:
        return Milestone(milestone_hash=hash(name) % 1000, name=name, cadence=cadence,
                         character_id=HUNTER, complete=complete,
                         end_date="2026-12-01T17:00:00Z")

    profile = StubProfile(milestones=[milestone("Raid", "weekly", False),
                                      milestone("Done Raid", "weekly", True),
                                      milestone("Campaign", "one_time", False)])
    rec = by_id(profile, "objectives-weekly")
    assert rec.evidence == ["Raid: open on Hunter", "Resets 2026-12-01T17:00:00Z"]


# --- hygiene ---

def test_vault_space_rule_fires_only_when_nearly_full():
    def vault_of(count: int) -> StubProfile:
        return StubProfile([gear(n, KINETIC, 1, location="vault") for n in range(count)],
                           vault_capacity=100)

    assert by_id(vault_of(84), "vault-space") is None
    rec = by_id(vault_of(85), "vault-space")
    assert rec.evidence[0] == "85 of 100 slots used"


def test_postmaster_rule():
    items = [gear(n, KINETIC, 1, location="postmaster", transferable=False) for n in range(17)]
    rec = by_id(StubProfile(items), f"postmaster-{HUNTER}")
    assert rec.evidence == ["17 of 21 Postmaster slots used"]
    assert by_id(StubProfile(items[:16]), f"postmaster-{HUNTER}") is None


def test_duplicates_need_three_copies_and_are_flagged_low_confidence():
    def copies(count: int) -> StubProfile:
        return StubProfile([gear(n, KINETIC, 100 + n, location="vault", item_hash=777)
                            for n in range(count)])

    assert by_id(copies(2), "vault-duplicates") is None
    rec = by_id(copies(3), "vault-duplicates")
    assert rec.evidence == ["Item 0: 3 copies, power 100-102"]
    assert rec.confidence < 0.7  # perks are not compared, and the note says so
    assert any("Perks and rolls are not compared" in note for note in rec.safety_notes)


# --- cross-cutting guarantees ---

def test_empty_account_yields_no_recommendations():
    assert recs(StubProfile()) == []


def test_recommendations_are_sorted_by_confidence_and_respect_the_limit():
    profile = StubProfile(
        full_loadout(100) + [gear(50 + n, KINETIC, 100 + n, location="vault", item_hash=777)
                             for n in range(1, 4)],
        quests=[quest("Done", "complete", 100), quest("Almost", "in_progress", 90)])
    found = recs(profile)
    assert [x.confidence for x in found] == sorted((x.confidence for x in found), reverse=True)
    assert len(found) >= 3
    assert len(RuleBasedRecommendationEngine(profile, now=NOW).get_recommendations(2)) == 2


def test_every_recommendation_is_advisory_evidenced_and_non_destructive(live_ctx: ToolContext):
    found = live_ctx.recommendation_engine.get_recommendations(25)
    assert {x.category for x in found} == {"power_progression", "objective_priorities",
                                           "vault_hygiene"}
    for rec in found:
        assert rec.evidence and rec.why and rec.safety_notes
        assert rec.confidence >= MIN_CONFIDENCE
        assert any("Advisory only" in note for note in rec.safety_notes)
    text = json.dumps([x.model_dump() for x in found]).lower()
    assert not [term for term in BANNED_TERMS if term in text]


def test_live_power_recommendation_matches_the_fixture_inventory(live_ctx: ToolContext):
    rec = next(x for x in live_ctx.recommendation_engine.get_recommendations(25)
               if x.id == f"power-{WARLOCK}")
    joined = " | ".join(rec.evidence)
    assert "Gjallarhorn (2012, in the vault) instead of the equipped Falling Guillotine" in joined
    assert "Fatebringer (2009, in the vault) instead of the equipped Fatebringer (2003): +6" \
        in joined
    assert "Moonfang-X7 Crown (2011, in the vault)" in joined
    # Taking Gjallarhorn means giving up Sunshot's exotic slot: reported, not hidden.
    assert "BrayTech RWP Mk. II (2007, already carried) instead of the equipped Sunshot" \
        in joined
    assert "2007.5 -> best available 2009.9" in rec.evidence[-1]


def test_recommendations_tool_never_calls_a_write_endpoint(live_ctx: ToolContext,
                                                           bungie: FakeBungie):
    result = r.recommendations_get(live_ctx, detail="full")
    assert result["data"]
    assert any("advisory" in w.lower() for w in result["warnings"])
    assert not [req for req in bungie.requests if req.method == "POST"]


def test_expiry_window_uses_the_injected_clock():
    profile = StubProfile(quests=[
        quest("Soon", "in_progress", 20, kind="bounty", expires_at="2026-12-01T20:00:00Z")])
    week_earlier = datetime(2026, 11, 24, tzinfo=UTC)
    assert by_id(profile, "objectives-expiring", now=week_earlier) is None
