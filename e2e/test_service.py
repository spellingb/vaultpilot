"""Live: Bungie's API with a real API key (no sign-in, no particular player)."""

from __future__ import annotations

import pytest

from vaultpilot.bungie import manifest as mf
from vaultpilot.bungie.client import BungieClient
from vaultpilot.bungie.manifest import Manifest
from vaultpilot.bungie.profile import PROFILES, ProfileApi
from vaultpilot.envelope import AuthError, NotFoundError, VaultPilotError


def test_api_key_is_accepted(api: BungieClient):
    milestones = api.get("/Destiny2/Milestones/", auth=False)
    assert isinstance(milestones, dict) and milestones
    for key, milestone in milestones.items():
        assert str(milestone["milestoneHash"]) == key


def test_this_weeks_public_milestones_resolve_in_the_definitions(api: BungieClient,
                                                                 definitions: Manifest):
    """The live rotation and the downloaded definitions must describe the same game."""
    milestones = api.get("/Destiny2/Milestones/", auth=False)
    hashes = [m["milestoneHash"] for m in milestones.values()]
    known = definitions.get_many(mf.MILESTONE, hashes)
    assert len(known) == len(hashes), sorted(set(hashes) - set(known))

    activities = {a["activityHash"] for m in milestones.values() for a in m.get("activities", [])}
    resolved = definitions.get_many(mf.ACTIVITY, activities)
    assert len(resolved) == len(activities), sorted(activities - set(resolved))
    assert all((d.get("displayProperties") or {}).get("name") for d in resolved.values())


def test_signed_in_endpoints_refuse_a_bare_api_key(api: BungieClient):
    """What a tool reports when the user has a key but has not signed in yet."""
    with pytest.raises(AuthError) as err:
        api.get("/User/GetMembershipsForCurrentUser/", auth=False)
    assert err.value.bungie_status == "WebAuthRequired"
    assert "vaultpilot-authorize" in (err.value.hint or "")


def test_player_search_for_a_name_nobody_has_finds_nothing(api: BungieClient):
    found = api.post("/Destiny2/SearchDestinyPlayerByBungieName/-1/", auth=False, json={
        "displayName": "vaultpilot-e2e-no-such-guardian", "displayNameCode": 1})
    assert found == []


def test_unknown_account_is_reported_as_not_found(api: BungieClient):
    nobody = ProfileApi(api, public_membership={"membershipType": 3, "membershipId": "1"})
    with pytest.raises(VaultPilotError) as err:
        nobody.get_profile({PROFILES})
    assert isinstance(err.value, NotFoundError), (
        f"expected not_found, got {err.value.code} / {err.value.bungie_status}")
