"""Reading the signed-in player's Destiny profile.

Two calls matter:

- ``User.GetMembershipsForCurrentUser`` — which Destiny account (platform +
  membership id) belongs to the signed-in Bungie.net user.
- ``Destiny2.GetProfile`` — the read workhorse. Data is requested as numbered
  *components*; only the ones a tool needs are fetched.

Profile responses are cached for a short time so one assistant turn that calls
several tools does not refetch the same megabyte of JSON. Writes invalidate it.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable
from typing import Any

from ..envelope import NotFoundError
from .client import BungieClient

# GetProfile component numbers (DestinyComponentType).
PROFILES = 100
PROFILE_INVENTORIES = 102  # includes the vault
PROFILE_CURRENCIES = 103
CHARACTERS = 200
CHARACTER_INVENTORIES = 201
CHARACTER_PROGRESSIONS = 202  # includes weekly milestones
CHARACTER_EQUIPMENT = 205
ITEM_INSTANCES = 300
ITEM_OBJECTIVES = 301
RECORDS = 900

# Component sets per kind of question.
ACCOUNT_COMPONENTS = frozenset({PROFILES, CHARACTERS})
INVENTORY_COMPONENTS = frozenset({
    PROFILES, PROFILE_INVENTORIES, CHARACTERS, CHARACTER_INVENTORIES, CHARACTER_EQUIPMENT,
    ITEM_INSTANCES,
})
# Each set includes the account components, so the character list a tool also needs
# is served from the same (cached) response instead of costing a second request.
CURRENCY_COMPONENTS = ACCOUNT_COMPONENTS | {PROFILE_INVENTORIES, PROFILE_CURRENCIES}
QUEST_COMPONENTS = ACCOUNT_COMPONENTS | {
    CHARACTER_INVENTORIES, CHARACTER_PROGRESSIONS, ITEM_OBJECTIVES,
}
MILESTONE_COMPONENTS = ACCOUNT_COMPONENTS | {CHARACTER_PROGRESSIONS}
TRIUMPH_COMPONENTS = ACCOUNT_COMPONENTS | {RECORDS}

PROFILE_CACHE_SECONDS = 30.0


def pick_membership(
    response: dict[str, Any],
    preferred_id: str = "",
    last_played: Callable[[dict[str, Any]], str | None] | None = None,
) -> dict[str, Any]:
    """Choose the Destiny membership to use from GetMembershipsForCurrentUser.

    With Cross Save, every linked platform is listed but only one is live: the
    one whose ``membershipType`` equals its ``crossSaveOverride``. Bungie also
    names it in ``primaryMembershipId``. Without Cross Save a user can hold
    several independent accounts: ``BUNGIE_MEMBERSHIP_ID`` picks one explicitly,
    otherwise ``last_played`` (membership -> ISO timestamp) breaks the tie.
    """
    memberships = [m for m in response.get("destinyMemberships") or [] if m.get("membershipId")]
    if not memberships:
        raise NotFoundError(
            "This Bungie.net account has no Destiny 2 profile linked.",
            hint="Sign in to Bungie.net with the account you play Destiny 2 on.",
        )
    by_id = {str(m["membershipId"]): m for m in memberships}
    if preferred_id:
        if preferred_id in by_id:
            return by_id[preferred_id]
        raise NotFoundError(
            f"BUNGIE_MEMBERSHIP_ID={preferred_id} is not one of this account's Destiny "
            f"memberships ({', '.join(sorted(by_id))}).",
            hint="Fix or remove BUNGIE_MEMBERSHIP_ID.",
        )
    primary = str(response.get("primaryMembershipId") or "")
    if primary in by_id:
        return by_id[primary]
    candidates = active_memberships(response)
    if len(candidates) > 1 and last_played is not None:
        # Several independent accounts and no stated primary: use the one played last.
        return max(candidates, key=lambda m: last_played(m) or "")
    return candidates[0]


def active_memberships(response: dict[str, Any]) -> list[dict[str, Any]]:
    """Memberships that are live accounts (not overridden by Cross Save)."""
    memberships = [m for m in response.get("destinyMemberships") or [] if m.get("membershipId")]
    active = [m for m in memberships
              if not m.get("crossSaveOverride")
              or m.get("crossSaveOverride") == m.get("membershipType")]
    return active or memberships


class ProfileApi:
    """Membership resolution + cached ``GetProfile`` access for one player.

    Normally that player is the signed-in user. Passing ``public_membership``
    (a membership as returned by Bungie's player search) instead reads that
    account with only an API key — no sign-in — in which case Bungie returns
    just the components the player has made public. The live test suite uses
    this to exercise real payloads without OAuth.
    """

    def __init__(
        self,
        client: BungieClient,
        *,
        preferred_membership_id: str = "",
        public_membership: dict[str, Any] | None = None,
        cache_seconds: float = PROFILE_CACHE_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._preferred_id = preferred_membership_id
        self._public = public_membership
        self._signed_in = public_membership is None
        self._cache_seconds = cache_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._memberships: dict[str, Any] | None = None
        self._membership: dict[str, Any] | None = None
        self._cache: list[tuple[float, frozenset[int], dict[str, Any]]] = []

    # --- membership --------------------------------------------------------

    def memberships(self) -> dict[str, Any]:
        """The raw GetMembershipsForCurrentUser response (fetched once)."""
        if self._public is not None:
            return {"destinyMemberships": [self._public],
                    "primaryMembershipId": str(self._public.get("membershipId") or "")}
        with self._lock:
            if self._memberships is not None:
                return self._memberships
        response = self._client.get("/User/GetMembershipsForCurrentUser/") or {}
        with self._lock:
            self._memberships = response
        return response

    def membership(self) -> dict[str, Any]:
        """The Destiny membership in use (decided once per sign-in)."""
        with self._lock:
            if self._membership is not None:
                return self._membership
        chosen = pick_membership(self.memberships(), self._preferred_id, self._last_played)
        with self._lock:
            self._membership = chosen
        return chosen

    def _last_played(self, membership: dict[str, Any]) -> str | None:
        """When this membership last played, or ``None`` if it has no Destiny 2 profile."""
        try:
            response = self._client.get(
                f"/Destiny2/{int(membership['membershipType'])}/Profile/"
                f"{membership['membershipId']}/",
                params={"components": str(PROFILES)},
                auth=self._signed_in,
            ) or {}
        except NotFoundError:
            return None
        return ((response.get("profile") or {}).get("data") or {}).get("dateLastPlayed")

    def forget(self) -> None:
        """Drop everything cached (after sign-out / sign-in as someone else)."""
        with self._lock:
            self._memberships = None
            self._membership = None
            self._cache.clear()

    # --- profile -----------------------------------------------------------

    def get_profile(self, components: Iterable[int], *, fresh: bool = False) -> dict[str, Any]:
        """``GetProfile`` with the given components.

        A cached response that already contains every requested component is
        reused for ``PROFILE_CACHE_SECONDS``. ``fresh=True`` always refetches
        (used immediately before and after writes).
        """
        wanted = frozenset(int(c) for c in components)
        now = self._clock()
        if not fresh:
            with self._lock:
                self._cache = [e for e in self._cache if now - e[0] < self._cache_seconds]
                for _, have, response in reversed(self._cache):
                    if wanted <= have:
                        return response
        membership = self.membership()
        response = self._client.get(
            f"/Destiny2/{int(membership['membershipType'])}/Profile/"
            f"{membership['membershipId']}/",
            params={"components": ",".join(str(c) for c in sorted(wanted))},
            auth=self._signed_in,
        ) or {}
        with self._lock:
            self._cache = [e for e in self._cache if not e[1] <= wanted]
            self._cache.append((self._clock(), wanted, response))
        return response

    def invalidate(self) -> None:
        """Forget cached profile data (after a write changes the inventory)."""
        with self._lock:
            self._cache.clear()
