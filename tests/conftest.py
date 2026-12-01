"""Shared test fixtures: a fake Bungie.net that the real client stack talks to.

``FakeBungie`` is an ``httpx.MockTransport`` handler that answers the same URLs
as the real API, from the files in ``tests/fixtures``:

- ``fixtures/manifest/`` is a small *real* subset of Bungie's definition tables
  (index + raw table files), so the manifest pipeline is tested on true shapes.
- ``fixtures/profile.json`` is a synthetic account (fake ids) built from real
  item/record/milestone hashes, covering every component the tools read.

It mimics behaviours observed on the live API: errors arrive as a JSON envelope
with HTTP 500, missing credentials produce ``ApiKeyMissingFromRequest`` /
``WebAuthRequired``, and unknown paths return an HTML page. Transfers and equips
mutate its copy of the profile so read-after-write flows can be tested.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from vaultpilot.auth.manager import OAuthManager
from vaultpilot.auth.oauth import OAuthConfig
from vaultpilot.auth.token_store import FileTokenStore, StoredToken
from vaultpilot.bungie.client import BungieClient
from vaultpilot.bungie.manifest import Manifest
from vaultpilot.bungie.profile import ProfileApi
from vaultpilot.config import Settings
from vaultpilot.services import LiveAuthService, LiveProfileService, RuleBasedRecommendationEngine
from vaultpilot.tools.registry import ToolContext

FIXTURES = Path(__file__).parent / "fixtures"

API_KEY = "test-api-key"
ACCESS_TOKEN = "ACCESS-LIVE"
MEMBERSHIP_ID = "4611686018400000001"
WARLOCK = "2305843009300000001"
TITAN = "2305843009300000002"
NOW = datetime(2026, 12, 1, 13, 0, 0, tzinfo=UTC)

BUCKET_VAULT = 138197802

# GetProfile component number -> the response keys it populates.
COMPONENT_KEYS = {
    100: ["profile"],
    102: ["profileInventory"],
    103: ["profileCurrencies"],
    200: ["characters"],
    201: ["characterInventories"],
    202: ["characterProgressions"],
    205: ["characterEquipment"],
    900: ["profileRecords", "characterRecords"],
}


def inst(n: int) -> str:
    """Instance id of the n-th fixture item (see fixtures/profile.json)."""
    return f"69175298000000000{n:02d}"


def platform_error(code: int, status: str, message: str = "", *, http: int = 500,
                   throttle: int = 0) -> httpx.Response:
    return httpx.Response(http, json={
        "ErrorCode": code, "ThrottleSeconds": throttle, "ErrorStatus": status,
        "Message": message or status, "MessageData": {},
    })


def platform_ok(response: Any) -> httpx.Response:
    return httpx.Response(200, json={
        "Response": response, "ErrorCode": 1, "ThrottleSeconds": 0,
        "ErrorStatus": "Success", "Message": "Ok", "MessageData": {},
    })


class FakeBungie:
    """A stateful stand-in for www.bungie.net."""

    def __init__(self) -> None:
        self.profile: dict[str, Any] = json.loads((FIXTURES / "profile.json").read_text())
        self.memberships: dict[str, Any] = json.loads((FIXTURES / "memberships.json").read_text())
        self.manifest_index: dict[str, Any] = json.loads(
            (FIXTURES / "manifest" / "index.json").read_text())
        self.item_defs: dict[str, Any] = json.loads(
            (FIXTURES / "manifest" / "DestinyInventoryItemLiteDefinition.json").read_text())
        self.requests: list[httpx.Request] = []
        self.valid_tokens = {ACCESS_TOKEN}
        # One-shot overrides: path fragment -> list of responses to serve first.
        self.queued: dict[str, list[httpx.Response]] = {}
        self.manifest_table_status = 200

    # --- test helpers ---

    def queue(self, fragment: str, *responses: httpx.Response) -> None:
        self.queued.setdefault(fragment, []).extend(responses)

    def calls(self, fragment: str, method: str | None = None) -> list[httpx.Request]:
        return [r for r in self.requests
                if fragment in r.url.path and (method is None or r.method == method)]

    def bodies(self, fragment: str) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.calls(fragment, "POST")]

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    # --- request handling ---

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        for fragment, responses in self.queued.items():
            if fragment in path and responses:
                return responses.pop(0)

        if path == "/Platform/Destiny2/Manifest/":
            return httpx.Response(200, json=self.manifest_index)
        if path.startswith("/common/destiny2_content/json/"):
            return self._manifest_table(path)
        if path == "/Platform/App/OAuth/Token/":
            return self._token(request)
        if not path.startswith("/Platform/"):
            return httpx.Response(404, text="<html><title>Not found</title></html>")

        if request.headers.get("X-API-Key") != API_KEY:
            status = ("ApiInvalidOrExpiredKey" if request.headers.get("X-API-Key")
                      else "ApiKeyMissingFromRequest")
            return platform_error(2101 if "Invalid" in status else 2102, status)
        bearer = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if bearer not in self.valid_tokens:
            return platform_error(99, "WebAuthRequired", "Please sign-in to continue.")

        if path == "/Platform/User/GetMembershipsForCurrentUser/":
            return platform_ok(self.memberships)
        if path == f"/Platform/Destiny2/3/Profile/{MEMBERSHIP_ID}/":
            return platform_ok(self._profile(request))
        if path.startswith("/Platform/Destiny2/") and "/Profile/" in path:
            return platform_error(
                217, "UserCannotResolveCentralAccount",
                "We couldn't find the account you're looking for. The account may not exist, "
                "or we may be experiencing technical difficulties.")
        if path == "/Platform/Destiny2/Actions/Items/TransferItem/":
            return self._transfer(json.loads(request.content))
        if path == "/Platform/Destiny2/Actions/Items/EquipItem/":
            return self._equip(json.loads(request.content))
        return httpx.Response(404, text="<html><title>Service</title></html>")

    def _manifest_table(self, path: str) -> httpx.Response:
        table = path.rsplit("/", 1)[-1].removesuffix("-fixture.json")
        file = FIXTURES / "manifest" / f"{table}.json"
        if self.manifest_table_status != 200 or not file.is_file():
            return httpx.Response(self.manifest_table_status if file.is_file() else 404)
        return httpx.Response(200, content=file.read_bytes())

    def _token(self, request: httpx.Request) -> httpx.Response:
        if not request.headers.get("Authorization", "").startswith("Basic "):
            return httpx.Response(400, json={"error": "invalid_request",
                                             "error_description": "Cannot parse client_id"})
        return httpx.Response(200, json={
            "access_token": ACCESS_TOKEN, "token_type": "Bearer", "expires_in": 3600,
            "refresh_token": "REFRESH-NEW", "refresh_expires_in": 7776000,
            "membership_id": "12345678",
        })

    def _profile(self, request: httpx.Request) -> dict[str, Any]:
        wanted = {int(c) for c in request.url.params.get("components", "").split(",") if c}
        out: dict[str, Any] = {"responseMintedTimestamp": self.profile["responseMintedTimestamp"]}
        for number, keys in COMPONENT_KEYS.items():
            if number in wanted:
                for key in keys:
                    out[key] = copy.deepcopy(self.profile[key])
        item_components: dict[str, Any] = {}
        if 300 in wanted:
            item_components["instances"] = copy.deepcopy(
                self.profile["itemComponents"]["instances"])
        if 301 in wanted:
            item_components["objectives"] = copy.deepcopy(
                self.profile["itemComponents"]["objectives"])
            out["characterUninstancedItemComponents"] = copy.deepcopy(
                self.profile["characterUninstancedItemComponents"])
        if item_components:
            out["itemComponents"] = item_components
        return out

    # --- writes: keep the fake's inventory consistent ---

    def _items(self, key: str, character_id: str) -> list[dict[str, Any]]:
        return self.profile[key]["data"][character_id]["items"]

    def _home_bucket(self, item: dict[str, Any]) -> int:
        return self.item_defs[str(item["itemHash"])]["inventory"]["bucketTypeHash"]

    def _transfer(self, body: dict[str, Any]) -> httpx.Response:
        character_id, item_id = str(body["characterId"]), str(body["itemId"])
        vault = self.profile["profileInventory"]["data"]["items"]
        if character_id not in self.profile["characters"]["data"]:
            return platform_error(1620, "DestinyCharacterNotFound")
        if body["transferToVault"]:
            if any(i.get("itemInstanceId") == item_id
                   for i in self._items("characterEquipment", character_id)):
                return platform_error(1671, "DestinyCannotPerformActionOnEquippedItem",
                                      "Cannot perform action on equipped item.")
            source = self._items("characterInventories", character_id)
            item = next((i for i in source if i.get("itemInstanceId") == item_id), None)
            if item is None:
                return platform_error(1623, "DestinyItemNotFound", "The item was not found.")
            source.remove(item)
            vault.append({**item, "bucketHash": BUCKET_VAULT, "location": 2})
        else:
            item = next((i for i in vault if i.get("itemInstanceId") == item_id
                         and i["bucketHash"] == BUCKET_VAULT), None)
            if item is None:
                return platform_error(1623, "DestinyItemNotFound", "The item was not found.")
            destination = self._items("characterInventories", character_id)
            bucket = self._home_bucket(item)
            if sum(1 for i in destination if i["bucketHash"] == bucket) >= 9:
                return platform_error(
                    1642, "DestinyNoRoomInDestination",
                    "There are no item slots available to transfer this item.")
            vault.remove(item)
            destination.append({**item, "bucketHash": bucket, "location": 1})
        return platform_ok(0)

    def _equip(self, body: dict[str, Any]) -> httpx.Response:
        character_id, item_id = str(body["characterId"]), str(body["itemId"])
        carried = self._items("characterInventories", character_id)
        equipped = self._items("characterEquipment", character_id)
        item = next((i for i in carried if i.get("itemInstanceId") == item_id), None)
        if item is None:
            return platform_error(1623, "DestinyItemNotFound", "The item was not found.")
        previous = next((i for i in equipped if i["bucketHash"] == item["bucketHash"]), None)
        carried.remove(item)
        if previous is not None:
            equipped.remove(previous)
            carried.append({**previous, "transferStatus": 0})
        equipped.append({**item, "transferStatus": 1})
        return platform_ok(0)


class Clock:
    """What time the profile service believes it is: ``NOW`` unless a test moves it."""

    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def bungie() -> FakeBungie:
    return FakeBungie()


@pytest.fixture
def manifest(bungie: FakeBungie, tmp_path: Path) -> Manifest:
    """A manifest cache built from the fixture tables through the real pipeline."""
    m = Manifest(tmp_path / "manifest", http=bungie.client(), now=lambda: NOW)
    m.refresh()
    return m


@pytest.fixture
def token_store(tmp_path: Path) -> FileTokenStore:
    store = FileTokenStore(tmp_path / "tokens.json")
    store.save(StoredToken(
        access_token=ACCESS_TOKEN, refresh_token="REFRESH-1",
        access_expires_at=NOW + timedelta(hours=1),
        refresh_expires_at=NOW + timedelta(days=90), membership_id="12345678",
    ))
    return store


@pytest.fixture
def oauth(bungie: FakeBungie, token_store: FileTokenStore) -> OAuthManager:
    config = OAuthConfig(client_id="12345", client_secret="shh", api_key=API_KEY,
                         redirect_uri="https://localhost:7777/callback")
    return OAuthManager(config, token_store, now=lambda: NOW, client=bungie.client())


@pytest.fixture
def client(bungie: FakeBungie, oauth: OAuthManager) -> BungieClient:
    return BungieClient(API_KEY, token_provider=oauth, client=bungie.client(),
                        sleep=lambda _seconds: None)


@pytest.fixture
def settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    monkeypatch.setenv("VAULTPILOT_HOME", str(tmp_path))
    return Settings(bungie_api_key=API_KEY, bungie_client_id="12345",
                    bungie_client_secret="shh", _env_file=None)  # type: ignore[call-arg]


@pytest.fixture
def live_ctx(client: BungieClient, manifest: Manifest, oauth: OAuthManager,
             settings: Settings, clock: Clock) -> ToolContext:
    """The full live stack, wired exactly like ``runtime.build_context`` but offline.

    Every clock is pinned to ``NOW``, the moment the fixture account was "captured", so
    nothing here depends on the day the tests run.
    """
    api = ProfileApi(client)
    profile = LiveProfileService(client, api, manifest, now=clock)
    auth = LiveAuthService(settings, oauth, whoami=profile.whoami, on_change=api.forget)
    return ToolContext(
        auth_service=auth,
        profile_service=profile,
        recommendation_engine=RuleBasedRecommendationEngine(profile, now=NOW),
        source="live",
        manifest=manifest,
        settings=settings,
    )
