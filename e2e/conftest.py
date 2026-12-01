"""Live end-to-end tests: the real VaultPilot code against the real Bungie API.

These are separate from the offline suite in ``tests/`` and never run with a
plain ``pytest``. Run them explicitly:

    pytest e2e            # everything the available credentials allow
    pytest e2e -rs        # ...and list what was skipped, and why

Configuration is the server's own (environment variables or ``.env``) plus a few
``VAULTPILOT_E2E_*`` variables. What runs depends on what is present:

===============================  ==============================================
Nothing                          Definitions: download, cache, and the
                                 assumptions the code makes about them.
``BUNGIE_API_KEY``               + Service checks with a real key.
+ ``VAULTPILOT_E2E_BUNGIE_NAME`` + Reads of that player's *public* profile
                                 (e.g. ``Guardian#1234``): account, equipped
                                 gear, milestones, triumphs.
+ a sign-in                      + The full read surface on your own account.
                                 Locally: ``vaultpilot-authorize``. In CI:
                                 ``BUNGIE_CLIENT_ID``, ``BUNGIE_CLIENT_SECRET``
                                 and ``VAULTPILOT_E2E_REFRESH_TOKEN``.
+ ``VAULTPILOT_E2E_ALLOW_WRITES=1``  + One transfer round trip
                                 (vault -> character -> vault).
===============================  ==============================================

Real accounts change, so the tests assert invariants ("every equipped item
resolves to a name", "used <= capacity") rather than exact values. A run during
Bungie maintenance is skipped, not failed.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from dotenv import dotenv_values

from vaultpilot.auth.token_store import FileTokenStore, StoredToken
from vaultpilot.bungie.client import BungieClient
from vaultpilot.bungie.manifest import Manifest
from vaultpilot.bungie.profile import CHARACTERS, PROFILES, ProfileApi, active_memberships
from vaultpilot.config import Settings, load_settings
from vaultpilot.envelope import UpstreamError
from vaultpilot.runtime import build_context
from vaultpilot.services import LiveProfileService, RuleBasedRecommendationEngine
from vaultpilot.tools.registry import ToolContext

BUNGIE_NAME_VAR = "VAULTPILOT_E2E_BUNGIE_NAME"
REFRESH_TOKEN_VAR = "VAULTPILOT_E2E_REFRESH_TOKEN"
ALLOW_WRITES_VAR = "VAULTPILOT_E2E_ALLOW_WRITES"
CACHE_DIR_VAR = "VAULTPILOT_E2E_CACHE_DIR"

HOW_TO = "see README: Live end-to-end tests"


def option(settings: Settings, name: str) -> str:
    """A ``VAULTPILOT_E2E_*`` option: from the environment, or the .env file the server reads."""
    value = os.environ.get(name)
    if value is None and settings.env_file_used is not None:
        value = dotenv_values(settings.env_file_used).get(name)
    return (value or "").strip()


def mask_in_ci_logs(config: pytest.Config, *values: Any) -> None:
    """Ask GitHub Actions to redact account identifiers from the (public) job log."""
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    capture = config.pluginmanager.getplugin("capturemanager")
    with capture.global_and_fixture_disabled():
        for value in values:
            if value:
                print(f"::add-mask::{value}")


@pytest.fixture(scope="session")
def settings() -> Settings:
    loaded = load_settings()
    if loaded.is_mock:
        pytest.skip("VAULTPILOT_MODE=mock: live tests need the real API")
    return loaded


@pytest.fixture(scope="session")
def http() -> Iterator[httpx.Client]:
    with httpx.Client(timeout=httpx.Timeout(60.0, connect=15.0), follow_redirects=True) as client:
        yield client


@pytest.fixture(scope="session")
def definitions(settings: Settings, http: httpx.Client,
                tmp_path_factory: pytest.TempPathFactory) -> Manifest:
    """Destiny's definitions, downloaded from Bungie for this run (public; no key needed)."""
    cache_dir = option(settings, CACHE_DIR_VAR) or tmp_path_factory.mktemp("definitions")
    manifest = Manifest(cache_dir, http=http, user_agent=settings.vaultpilot_user_agent)
    manifest.refresh()
    return manifest


@pytest.fixture(scope="session")
def api(settings: Settings, http: httpx.Client) -> BungieClient:
    """A client holding only the API key. Proves the key works before anything else runs."""
    if not settings.bungie_api_key:
        pytest.skip(f"BUNGIE_API_KEY is not set ({HOW_TO})")
    client = BungieClient(settings.bungie_api_key, client=http,
                          user_agent=settings.vaultpilot_user_agent)
    try:
        client.get("/Destiny2/Milestones/", auth=False)
    except UpstreamError as exc:
        if exc.bungie_status == "SystemDisabled":
            pytest.skip("Bungie's Destiny API is down for maintenance; nothing to test now")
        raise
    return client


@pytest.fixture(scope="session")
def bungie_name(settings: Settings) -> tuple[str, int]:
    """The player to read with only an API key, as ``(name, code)``."""
    raw = option(settings, BUNGIE_NAME_VAR)
    if not raw:
        pytest.skip(f"{BUNGIE_NAME_VAR} is not set, e.g. Guardian#1234 ({HOW_TO})")
    name, _, code = raw.rpartition("#")
    if not name or not code.isdigit():
        pytest.fail(f"{BUNGIE_NAME_VAR} must look like Name#1234", pytrace=False)
    return name, int(code)


@pytest.fixture(scope="session")
def player(api: BungieClient, bungie_name: tuple[str, int],
           pytestconfig: pytest.Config) -> dict[str, Any]:
    """That player's live Destiny membership, found through Bungie's exact-name search."""
    name, code = bungie_name
    mask_in_ci_logs(pytestconfig, f"{name}#{code}", f"{name}#{code:04d}", name)
    found = api.post("/Destiny2/SearchDestinyPlayerByBungieName/-1/",
                     json={"displayName": name, "displayNameCode": code}, auth=False) or []
    if not found:
        pytest.fail(f"Bungie found no Destiny player for {BUNGIE_NAME_VAR}", pytrace=False)
    candidates = active_memberships({"destinyMemberships": found})
    if len(candidates) > 1:
        # Several independent accounts under one name: use the one played most recently.
        def last_played(membership: dict[str, Any]) -> str:
            profile = ProfileApi(api, public_membership=membership).get_profile({PROFILES})
            return ((profile.get("profile") or {}).get("data") or {}).get("dateLastPlayed") or ""

        candidates.sort(key=last_played, reverse=True)
    chosen = candidates[0]
    mask_in_ci_logs(pytestconfig, chosen.get("membershipId"))
    return chosen


@pytest.fixture(scope="session")
def public_api(api: BungieClient, player: dict[str, Any],
               pytestconfig: pytest.Config) -> ProfileApi:
    profile_api = ProfileApi(api, public_membership=player)
    characters = (profile_api.get_profile({PROFILES, CHARACTERS}).get("characters") or {})
    mask_in_ci_logs(pytestconfig, *(characters.get("data") or {}))
    return profile_api


@pytest.fixture(scope="session")
def public_ctx(api: BungieClient, public_api: ProfileApi, definitions: Manifest) -> ToolContext:
    """The real tool stack, reading ``player`` with only an API key."""
    service = LiveProfileService(api, public_api, definitions)
    return ToolContext(
        auth_service=None,  # type: ignore[arg-type]  # no sign-in in this mode
        profile_service=service,
        recommendation_engine=RuleBasedRecommendationEngine(service),
        source="live",
        manifest=definitions,
        settings=None,
    )


@pytest.fixture(scope="session")
def signed_in(settings: Settings, api: BungieClient, pytestconfig: pytest.Config) -> ToolContext:
    """The server's real wiring, signed in as you. Skipped when there is no sign-in."""
    missing = [name for name in settings.missing_credentials if name != "BUNGIE_API_KEY"]
    if missing:
        pytest.skip(f"no sign-in configured: {', '.join(missing)} not set ({HOW_TO})")

    store = FileTokenStore(settings.token_path)
    seeded = option(settings, REFRESH_TOKEN_VAR)
    if seeded and store.load() is None:
        # CI starts from a stored refresh token; the first call trades it for an access token.
        store.save(StoredToken(access_token="expired", refresh_token=seeded,
                               access_expires_at=datetime.now(UTC) - timedelta(minutes=5)))

    ctx = build_context(settings)
    status = dict(ctx.auth_service.get_status())
    if status.get("state") == "missing_token":
        pytest.skip(f"not signed in: run vaultpilot-authorize, or set {REFRESH_TOKEN_VAR}")
    if status.get("state") != "authenticated" or not status.get("verified_with_bungie"):
        pytest.fail("a sign-in is configured but Bungie does not accept it: "
                    f"{status.get('state')} {status.get('problem', '')}", pytrace=False)
    mask_in_ci_logs(pytestconfig, status.get("account_display_name"))
    return ctx


@pytest.fixture(scope="session")
def writes_allowed(settings: Settings) -> None:
    if option(settings, ALLOW_WRITES_VAR).lower() not in ("1", "true", "yes"):
        pytest.skip(f"write tests are opt-in: set {ALLOW_WRITES_VAR}=1 ({HOW_TO})")
    if settings.vaultpilot_read_only:
        pytest.skip("VAULTPILOT_READ_ONLY is set")
