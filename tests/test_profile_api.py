"""Membership selection and profile caching."""

from __future__ import annotations

import pytest

from conftest import MEMBERSHIP_ID, FakeBungie, platform_error, platform_ok
from vaultpilot.bungie.client import BungieClient
from vaultpilot.bungie.profile import ACCOUNT_COMPONENTS, ProfileApi, pick_membership
from vaultpilot.envelope import NotFoundError

STEAM = {"membershipType": 3, "membershipId": "30", "crossSaveOverride": 0}
XBOX = {"membershipType": 1, "membershipId": "10", "crossSaveOverride": 0}
PSN = {"membershipType": 2, "membershipId": "20", "crossSaveOverride": 0}


def test_primary_membership_wins():
    response = {"destinyMemberships": [XBOX, STEAM], "primaryMembershipId": "30"}
    assert pick_membership(response)["membershipId"] == "30"


def test_cross_save_ignores_overridden_platforms_when_no_primary_is_named():
    xbox = {**XBOX, "crossSaveOverride": 3}  # Xbox characters replaced by the Steam account
    steam = {**STEAM, "crossSaveOverride": 3}
    assert pick_membership({"destinyMemberships": [xbox, steam]})["membershipId"] == "30"


def test_configured_membership_id_is_honoured_or_rejected_clearly():
    response = {"destinyMemberships": [XBOX, STEAM], "primaryMembershipId": "30"}
    assert pick_membership(response, preferred_id="10")["membershipId"] == "10"
    with pytest.raises(NotFoundError) as err:
        pick_membership(response, preferred_id="99")
    assert "10, 30" in str(err.value) and "BUNGIE_MEMBERSHIP_ID" in (err.value.hint or "")


def test_no_destiny_account_at_all():
    with pytest.raises(NotFoundError):
        pick_membership({"destinyMemberships": []})


def test_several_independent_accounts_use_the_most_recently_played():
    played = {"10": "2024-01-01T00:00:00Z", "20": None, "30": "2026-11-30T00:00:00Z"}
    chosen = pick_membership({"destinyMemberships": [XBOX, PSN, STEAM]},
                             last_played=lambda m: played[m["membershipId"]])
    assert chosen["membershipId"] == "30"
    # Without a way to ask, fall back to the first listed.
    assert pick_membership({"destinyMemberships": [XBOX, STEAM]})["membershipId"] == "10"


def test_api_probes_last_played_once_and_skips_platforms_without_a_profile(
        client: BungieClient, bungie: FakeBungie):
    bungie.memberships = {"destinyMemberships": [
        {**XBOX, "membershipId": "4611686018400000009"},
        {**STEAM, "membershipId": MEMBERSHIP_ID},
    ]}
    bungie.queue("/Destiny2/1/Profile/", platform_error(1601, "DestinyAccountNotFound"))
    api = ProfileApi(client)
    assert api.membership()["membershipId"] == MEMBERSHIP_ID
    probes = len(bungie.calls("/Profile/"))
    assert probes == 2
    api.membership()
    api.get_profile(ACCOUNT_COMPONENTS)
    assert len(bungie.calls("/Profile/")) == probes + 1  # the choice itself is remembered


def test_profile_cache_serves_subsets_expires_and_can_be_bypassed(client: BungieClient,
                                                                 bungie: FakeBungie):
    now = {"t": 0.0}
    api = ProfileApi(client, clock=lambda: now["t"])

    def fetches() -> int:
        return len(bungie.calls("/Profile/"))

    api.get_profile({100, 200, 102})
    api.get_profile({100, 200})  # subset of what is cached
    assert fetches() == 1
    api.get_profile({100, 900})  # 900 is not cached
    assert fetches() == 2
    api.get_profile({100, 200}, fresh=True)
    assert fetches() == 3
    now["t"] = 31.0  # past the 30 s cache window
    api.get_profile({100, 200})
    assert fetches() == 4
    api.invalidate()
    api.get_profile({100, 200})
    assert fetches() == 5


def test_profile_request_shape(client: BungieClient, bungie: FakeBungie):
    bungie.queue("/Profile/", platform_ok({"profile": {"data": {}}}))
    ProfileApi(client).get_profile({200, 100, 102})
    request = bungie.calls("/Profile/")[0]
    assert request.url.path == f"/Platform/Destiny2/3/Profile/{MEMBERSHIP_ID}/"
    assert request.url.params["components"] == "100,102,200"


def test_public_membership_reads_with_the_api_key_only(bungie: FakeBungie):
    """No sign-in at all: no token provider, no GetMembershipsForCurrentUser call."""
    keyed_only = BungieClient("test-api-key", client=bungie.client())
    bungie.queue("/Profile/", platform_ok({"profile": {"data": {}}}))
    api = ProfileApi(keyed_only, public_membership={"membershipType": 3,
                                                   "membershipId": MEMBERSHIP_ID})
    assert api.membership()["membershipId"] == MEMBERSHIP_ID
    assert api.get_profile({100, 200}) == {"profile": {"data": {}}}

    assert bungie.calls("GetMembershipsForCurrentUser") == []
    request = bungie.calls("/Profile/")[0]
    assert request.headers["X-API-Key"] == "test-api-key"
    assert "Authorization" not in request.headers
    api.get_profile({100})  # cached like any other read
    assert len(bungie.calls("/Profile/")) == 1
