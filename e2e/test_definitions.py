"""Live: Destiny's definitions as Bungie serves them today (public; no API key needed).

Besides proving the download and cache work against the real service, these pin
down the facts about the definitions that VaultPilot's logic depends on — so a
game update that changes one of them shows up here, not as a wrong answer later.
"""

from __future__ import annotations

from support import ARMOR_SLOTS, GEAR_SLOTS, WEAPON_SLOTS
from vaultpilot.bungie import manifest as mf
from vaultpilot.bungie.manifest import Manifest

VAULT_BUCKET = 138197802
POSTMASTER_BUCKET = 215593132
QUESTS_BUCKET = 1345459588
CONSUMABLES_BUCKET = 1469714392
SEALS_ROOT = 616318467


def test_every_table_downloads_and_is_populated(definitions: Manifest):
    status = definitions.status()
    assert status.state == "ready" and status.version
    assert not status.last_error
    assert set(status.tables) == set(mf.TABLES)
    assert all(count > 0 for count in status.tables.values()), status.tables
    assert status.tables[mf.ITEM] > 30_000
    assert status.tables[mf.RECORD] > 3_000
    assert status.tables[mf.OBJECTIVE] > 5_000


def test_second_refresh_reuses_the_cache(definitions: Manifest):
    before = definitions.status()
    after = definitions.refresh()
    assert (after.version, after.built_at) == (before.version, before.built_at)


def test_buckets_the_code_refers_to_by_hash(definitions: Manifest):
    vault = definitions.get(mf.BUCKET, VAULT_BUCKET)
    assert vault["displayProperties"]["name"] == "General"
    assert vault["itemCount"] >= 500  # the vault's capacity comes from here
    postmaster = definitions.get(mf.BUCKET, POSTMASTER_BUCKET)
    assert postmaster["displayProperties"]["name"] == "Lost Items"
    assert postmaster["itemCount"] > 0
    assert definitions.name(mf.BUCKET, QUESTS_BUCKET) == "Quests"
    assert definitions.name(mf.BUCKET, CONSUMABLES_BUCKET) == "Consumables"
    names = [definitions.name(mf.BUCKET, slot) for slot in GEAR_SLOTS]
    assert names == ["Kinetic Weapons", "Energy Weapons", "Power Weapons", "Helmet",
                     "Gauntlets", "Chest Armor", "Leg Armor", "Class Armor"]
    for slot in GEAR_SLOTS:  # nine carried + one equipped per slot
        assert definitions.get(mf.BUCKET, slot)["itemCount"] == 10


def test_enumerations_match_the_names_the_tools_use(definitions: Manifest):
    classes = {d["classType"]: d["displayProperties"]["name"]
               for d in definitions.all(mf.CLASS).values()}
    assert classes == {0: "Titan", 1: "Hunter", 2: "Warlock"}
    elements = {d["enumValue"]: d["displayProperties"]["name"]
                for d in definitions.all(mf.DAMAGE_TYPE).values()}
    assert {elements[n] for n in (1, 2, 3, 4, 6, 7)} == {
        "Kinetic", "Arc", "Solar", "Void", "Stasis", "Strand"}
    assert definitions.name(mf.STAT, 1480404414) == "Attack"
    assert definitions.name(mf.STAT, 3897883278) == "Defense"


def test_a_well_known_item_resolves(definitions: Manifest):
    gjallarhorn = definitions.get(mf.ITEM, 1363886209)
    assert gjallarhorn["displayProperties"]["name"] == "Gjallarhorn"
    assert gjallarhorn["itemTypeAndTierDisplayName"] == "Exotic Rocket Launcher"
    assert gjallarhorn["inventory"]["bucketTypeHash"] == 953998645


def test_seals_root_lists_titles_with_completion_records(definitions: Manifest):
    root = definitions.get(mf.PRESENTATION_NODE, SEALS_ROOT)
    children = [n["presentationNodeHash"] for n in root["children"]["presentationNodes"]]
    assert len(children) >= 10
    seals = definitions.get_many(mf.PRESENTATION_NODE, children)
    assert len(seals) == len(children)
    with_title = [s for s in seals.values() if s.get("completionRecordHash")]
    assert len(with_title) >= len(children) * 0.9


def test_gear_definitions_support_the_guardrail_assumptions(definitions: Manifest):
    """What the transfer/equip guards and the power recommendation take for granted."""
    gear = [d for d in definitions.all(mf.ITEM).values() if d.get("itemType") in (2, 3)]
    assert len(gear) > 5_000

    for item in gear:
        name = item["displayProperties"]["name"]
        inventory = item["inventory"]
        is_weapon = item["itemType"] == 3
        # Every weapon and armor piece belongs to exactly one of the eight gear slots.
        assert inventory["bucketTypeHash"] in (WEAPON_SLOTS if is_weapon else ARMOR_SLOTS), name
        assert inventory.get("tierTypeName"), name
        # Armor is always class-specific (0-2), weapons never are (3 = any class).
        assert item["classType"] == 3 if is_weapon else item["classType"] in (0, 1, 2), name
        # "One exotic weapon, one exotic armor piece" is expressed as a unique label.
        label = (item.get("equippingBlock") or {}).get("uniqueLabel")
        if inventory["tierType"] == 6:
            assert label == ("exotic_weapon" if is_weapon else "exotic_armor"), name
        else:
            assert label is None, name
