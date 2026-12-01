"""Live: the full read surface on your own account, through the server's real wiring.

Skipped unless a Bungie sign-in is present (``vaultpilot-authorize`` locally, or a
refresh token in CI). Nothing here changes the account.
"""

from __future__ import annotations

import json
from collections import Counter

from support import (
    CLASSES,
    GEAR_SLOTS,
    QUEST_STATUSES,
    assert_character_loadout,
    assert_envelope,
    assert_triumphs,
    assert_weekly_priorities,
    unresolved,
)
from vaultpilot import doctor
from vaultpilot.auth.token_store import FileTokenStore
from vaultpilot.config import Settings
from vaultpilot.services.recommendation_engine import BANNED_TERMS, MIN_CONFIDENCE
from vaultpilot.tools import registry as r
from vaultpilot.tools.registry import ToolContext


def character_ids(ctx: ToolContext) -> list[str]:
    return [c["character_id"] for c in r.get_account_summary(ctx)["data"]["characters"]]


def test_sign_in_is_verified_with_bungie(signed_in: ToolContext, settings: Settings):
    status = assert_envelope(r.auth_status(signed_in))["data"]
    assert status["state"] == "authenticated" and status["verified_with_bungie"] is True
    assert status["account_display_name"] and status["platform"] != "unknown"
    token = FileTokenStore(settings.token_path).load()
    assert token is not None
    dumped = json.dumps(status)
    assert token.access_token not in dumped
    assert not token.refresh_token or token.refresh_token not in dumped


def test_doctor_passes(signed_in: ToolContext, settings: Settings, capsys):
    report = doctor.Report()
    doctor.run_checks(settings, signed_in, report)
    out = capsys.readouterr().out
    assert not report.failed, out


def test_account_summary(signed_in: ToolContext):
    data = assert_envelope(r.get_account_summary(signed_in, detail="full"))["data"]
    assert 1 <= len(data["characters"]) <= 3
    assert all(c["class_type"] in CLASSES and c["light_level"] > 0 for c in data["characters"])
    vault = data["storage"]["vault"]
    assert 0 <= vault["used"] <= vault["capacity"] and vault["capacity"] >= 500
    for usage in data["storage"]["postmaster"].values():
        assert 0 <= usage["used"] <= usage["capacity"]


def test_everything_owned_resolves_and_is_consistent(signed_in: ToolContext):
    """The whole inventory, shaped: names resolve and the game's own limits hold."""
    snapshot = signed_in.profile_service.get_items()
    profile = signed_in.profile_service.get_profile()
    assert snapshot.items

    unknown = unresolved(snapshot.items)
    assert len(unknown) <= max(3, len(snapshot.items) // 100), unknown[:10]  # classified items
    instance_ids = [i.item_instance_id for i in snapshot.items if i.item_instance_id]
    assert len(instance_ids) == len(set(instance_ids))  # nothing is counted twice

    for character in profile.characters:
        assert_character_loadout(character.character_id, character.class_type, snapshot)
        carried = Counter(i.bucket_hash for i in snapshot.items
                          if i.character_id == character.character_id
                          and i.location == "character" and not i.equipped)
        for slot in GEAR_SLOTS:
            assert carried[slot] <= 9, (character.class_type, slot, carried[slot])
    for item in snapshot.items:
        if item.item_type in ("weapon", "armor") and item.item_instance_id:
            assert item.bucket_hash in GEAR_SLOTS, item.name
            assert item.power, item.name
        if item.location == "vault":
            assert item.character_id is None and not item.equipped


def test_vault_listing_pages_through_every_item_once(signed_in: ToolContext):
    seen: list[str] = []
    cursor, used = None, None
    for _ in range(40):
        data = assert_envelope(r.get_vault(signed_in, limit=100, cursor=cursor))["data"]
        used = data["used"]
        seen += [row["item_instance_id"] or row["name"] for row in data["items"]]
        cursor = data["cursor"]
        if cursor is None:
            break
    assert cursor is None, "vault listing did not finish paging"
    assert len(seen) == used == data["total"]
    assert sum(data["by_type"].values()) == used == sum(data["by_bucket"].values())


def test_character_inventory_and_search_agree(signed_in: ToolContext):
    for character_id in character_ids(signed_in):
        data = assert_envelope(r.get_character_inventory(signed_in, character_id,
                                                         limit=100))["data"]
        assert data["counts"]["equipped"] >= len(GEAR_SLOTS)
        equipped = [row for row in data["items"] if row.get("equipped")]
        assert equipped and data["items"][0].get("equipped")  # equipped gear listed first
        # Anything shown on a character is findable by name, with its location.
        target = equipped[0]
        hits = r.search_items(signed_in, target["name"], character_id=character_id,
                              limit=100)["data"]["items"]
        assert target["item_instance_id"] in [h["item_instance_id"] for h in hits]


def test_currencies(signed_in: ToolContext):
    wallet = assert_envelope(r.get_currencies(signed_in))["data"]
    assert wallet and all(row["name"] and row["quantity"] >= 0 for row in wallet)
    assert not [row["name"] for row in wallet if row["name"].startswith("Unknown item")]
    assert "Glimmer" in [row["name"] for row in wallet]
    full = assert_envelope(r.get_currencies(signed_in, detail="full"))["data"]
    assert len(full) >= len(wallet) and {row["kind"] for row in full} <= {"currency",
                                                                          "material"}


def test_quests(signed_in: ToolContext):
    data = assert_envelope(r.get_quests(signed_in, detail="full", limit=100))["data"]
    assert data["total"] == sum(data["by_status"].values())
    known = set(character_ids(signed_in))
    for quest in data["items"]:
        assert quest["name"] and not quest["name"].startswith("Unknown item"), quest["id"]
        assert quest["status"] in QUEST_STATUSES
        assert 0 <= quest["percent_complete"] <= 100
        assert quest["character_id"] in known
        # 100% and "complete" always go together.
        assert (quest["status"] == "complete") == (quest["percent_complete"] == 100)
        for objective in quest.get("objectives", []):
            assert objective["description"]


def test_weekly_priorities_and_triumphs(signed_in: ToolContext):
    known = set(character_ids(signed_in))
    weekly = assert_envelope(r.get_weekly_priorities(signed_in, include_completed=True,
                                                     limit=100))["data"]
    assert_weekly_priorities(weekly, known)
    triumphs = assert_envelope(r.get_triumphs(signed_in, status="all", detail="full",
                                              limit=100))["data"]
    assert_triumphs(triumphs)


def test_recommendations_are_evidenced_and_advisory(signed_in: ToolContext):
    recs = assert_envelope(r.recommendations_get(signed_in, detail="full"))["data"]
    for rec in recs:
        assert rec["evidence"] and rec["why"] and rec["safety_notes"]
        assert rec["confidence"] >= MIN_CONFIDENCE
    # The engine's own wording is non-destructive (item names are the game's, not ours).
    text = json.dumps([[rec["title"], rec["why"], rec["safety_notes"]] for rec in recs]).lower()
    assert not [term for term in BANNED_TERMS if term in text]
